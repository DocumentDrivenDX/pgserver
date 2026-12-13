#!/usr/bin/env python3
"""Build deterministic reduced PostgreSQL tar.zst archives from release wheels."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import subprocess
import tarfile
from zipfile import ZipFile

PREFIX = "pgserver/pginstall/"
MODULE = Path(__file__).resolve().parents[1] / "go"
TARGETS = ("linux_amd64", "linux_arm64", "darwin_arm64")
DEFAULT_PYTHON_TAG = "cp311"
WHEEL_NAME = re.compile(
    r"^pgserver_pg18-(?P<package_version>\d+\.\d+\.\d+)-(?P<py>cp3\d+)-(?P=py)-(?P<platform>[^/]+)\.whl$"
)
PLATFORM_TAGS = (
    ("linux_amd64", re.compile(r"^manylinux[^/]*_x86_64$")),
    ("linux_arm64", re.compile(r"^manylinux[^/]*_aarch64$")),
    ("darwin_arm64", re.compile(r"^macosx_\d+_\d+_arm64$")),
)
CHECKSUM_LINE = re.compile(r"^([0-9a-fA-F]{64}) [ *]([^/\r\n]+)$")
THIRD_PARTY_SHA256 = "015b38b45e9385caedd1c7c2370e983d524ea6dcf9ef9776bbf6c4e1ac7bf40e"
SHARE = {
    "extension/plpgsql--1.0.sql",
    "extension/plpgsql.control",
    "information_schema.sql",
    "pg_hba.conf.sample",
    "pg_ident.conf.sample",
    "postgres.bki",
    "postgresql.conf.sample",
    "snowball_create.sql",
    "sql_features.txt",
    "system_constraints.sql",
    "system_functions.sql",
    "system_views.sql",
    "timezonesets/Default",
}
EXTRA_SHARE = re.compile(r"share/postgresql/(?:timezone/[\w+-]+(?:/[\w+-]+)*|tsearch_data/[a-z]+\.stop)")


def target_for_platform(platform_tag):
    for target, pattern in PLATFORM_TAGS:
        if pattern.fullmatch(platform_tag):
            return target
    return None


def parse_checksums(checksums):
    entries = {}
    for line_no, raw in enumerate(checksums.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        match = CHECKSUM_LINE.fullmatch(raw)
        if not match:
            raise ValueError(f"{checksums}:{line_no}: invalid SHA256SUMS line")
        digest, name = match.group(1).lower(), match.group(2)
        if name in entries:
            raise ValueError(f"{checksums}: duplicate entry for {name}")
        entries[name] = digest
    if not entries:
        raise ValueError(f"{checksums}: empty checksums file")
    return entries


def load_wheels(checksums, python_tag=DEFAULT_PYTHON_TAG):
    entries = parse_checksums(checksums)
    wheels = {}
    versions = set()
    for name, digest in entries.items():
        match = WHEEL_NAME.fullmatch(name)
        if not match or match.group("py") != python_tag:
            continue
        target = target_for_platform(match.group("platform"))
        if target is None:
            continue
        if target in wheels:
            raise ValueError(f"{checksums}: multiple {python_tag} wheels for {target}")
        wheels[target] = (name, digest)
        versions.add(match.group("package_version"))
    if len(versions) > 1:
        raise ValueError(f"{checksums}: mixed package versions {sorted(versions)}")
    return wheels


def native_files(platform):
    mac = platform == "darwin_arm64"
    suffix = ".dylib" if mac else ".so"
    return {
        "bin/initdb",
        "bin/postgres",
        "lib/libpq.5.dylib" if mac else "lib/libpq.so.5",
        "lib/postgresql/dict_snowball" + suffix,
        "lib/postgresql/plpgsql" + suffix,
    }


def required_files(platform):
    return native_files(platform) | {
        "share/postgresql/" + name for name in SHARE | {"timezone/UTC", "tsearch_data/english.stop"}
    }


def mode(name):
    return 0o755 if name.startswith("bin/") else 0o644


def verified_wheel(wheel, expected_name, expected_sha256):
    if wheel.name != expected_name:
        raise ValueError(f"expected wheel {expected_name}, got {wheel.name}")
    data = wheel.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError(f"{wheel.name} does not match its SHA256SUMS digest")
    return ZipFile(io.BytesIO(data))


def wheel_files(source, platform):
    required = required_files(platform)
    files = {}
    for entry in source.infolist():
        if entry.is_dir() or not entry.filename.startswith(PREFIX):
            continue
        name = entry.filename.removeprefix(PREFIX)
        if name not in required and not EXTRA_SHARE.fullmatch(name):
            continue
        kind = stat.S_IFMT(entry.external_attr >> 16)
        if kind not in (0, stat.S_IFREG) or name in files:
            raise ValueError(f"not a unique regular wheel file: {name}")
        files[name] = entry
    if required - files.keys():
        raise ValueError(f"wheel is missing {sorted(required - files.keys())}")
    return files


def check_licenses(source, version):
    licenses = MODULE / "licenses"
    if source.read("pgserver/licenses/PostgreSQL.txt") != (licenses / "PostgreSQL.txt").read_bytes():
        raise ValueError("wheel licence changed: PostgreSQL.txt")
    third_party = (licenses / "THIRD-PARTY.txt").read_bytes()
    if hashlib.sha256(third_party).hexdigest() != THIRD_PARTY_SHA256:
        raise ValueError("third-party notices do not match the audited PostgreSQL source")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
        raise ValueError(f"invalid PostgreSQL version: {version!r}")
    if f"PostgreSQL {version} " not in third_party.decode("utf-8"):
        raise ValueError(f"third-party notices have not been audited for PostgreSQL {version}")


def package_wheel(wheel, platform, expected_name, expected_sha256, output):
    tar_bytes = io.BytesIO()
    with verified_wheel(wheel, expected_name, expected_sha256) as source, tarfile.open(
        fileobj=tar_bytes, mode="w", format=tarfile.USTAR_FORMAT
    ) as archive:
        version = json.loads(source.read("pgserver/_build_info.json"))["version"]
        check_licenses(source, version)
        files = wheel_files(source, platform)
        for name, entry in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = entry.file_size
            info.mode = mode(name)
            with source.open(entry) as data:
                archive.addfile(info, data)

    compressed = subprocess.run(
        ["zstd", "--quiet", "--single-thread", "-19", "-c"],
        input=tar_bytes.getvalue(), stdout=subprocess.PIPE, check=True,
    ).stdout
    manifest = {
        "version": version,
        "sha256": hashlib.sha256(compressed).hexdigest(),
    }
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{platform}.tar.zst").write_bytes(compressed)
    (output / f"{platform}.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"{platform}: {len(compressed):,} bytes, {len(files)} files, SHA256 {manifest['sha256']}")
    return version, manifest


def package(source, checksums=None, output=MODULE / "assets", python_tag=DEFAULT_PYTHON_TAG):
    if source.is_dir():
        checksums_path = checksums or (source / "SHA256SUMS")
        wheels = load_wheels(checksums_path, python_tag=python_tag)
        missing = set(TARGETS) - wheels.keys()
        if missing:
            raise ValueError(f"{checksums_path}: missing {python_tag} wheels for {sorted(missing)}")
        versions = set()
        for target in TARGETS:
            name, digest = wheels[target]
            version, _ = package_wheel(source / name, target, name, digest, output)
            versions.add(version)
        if len(versions) != 1:
            raise ValueError(f"wheels report inconsistent PostgreSQL versions: {sorted(versions)}")
        return

    checksums_path = checksums or (source.parent / "SHA256SUMS")
    wheels = load_wheels(checksums_path, python_tag=python_tag)
    match = next(((target, name, digest) for target, (name, digest) in wheels.items() if name == source.name), None)
    if match is None:
        raise ValueError(f"{source.name} is not listed in {checksums_path} for {python_tag}")
    target, name, digest = match
    package_wheel(source, target, name, digest, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="directory of release wheels or a single wheel file")
    parser.add_argument("--checksums", type=Path, help="release SHA256SUMS file (default: <wheel dir>/SHA256SUMS)")
    parser.add_argument("--output", type=Path, default=MODULE / "assets")
    parser.add_argument("--python-tag", default=DEFAULT_PYTHON_TAG, help="CPython wheel tag to select (default: cp311)")
    args = parser.parse_args()
    try:
        package(args.source, args.checksums, args.output, args.python_tag)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
