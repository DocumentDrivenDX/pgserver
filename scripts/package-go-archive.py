#!/usr/bin/env python3
"""Build a deterministic reduced PostgreSQL tar.zst from a verified wheel."""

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
# CPython 3.11 assets from GitHub release pg18.6-pgv0.8.6-r2.
WHEELS = {
    "linux_amd64": (
        "pgserver_pg18-18.6.1-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
        "e1b99a6971fa869885398fe8a77d5e718e77572aa6d85b03d5c2f207496ab56c",
    ),
    "linux_arm64": (
        "pgserver_pg18-18.6.1-cp311-cp311-manylinux_2_17_aarch64.manylinux2014_aarch64.whl",
        "471f642e1dd38ec9eded27416b8f976f078c04faf13a47bc4bb0075a4906d6d3",
    ),
    "darwin_arm64": (
        "pgserver_pg18-18.6.1-cp311-cp311-macosx_14_0_arm64.whl",
        "fd42f07982693e16478ed42a297890d142d22250116e08887146e690f0dd2649",
    ),
}
THIRD_PARTY_SHA256 = "b7d42a7f3a16967b55ab21380a6272d05112a0959bc08e985747a9e77af24858"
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


def verified_wheel(wheel, platform, checksums=None):
    name, expected = WHEELS[platform]
    if wheel.name != name:
        raise ValueError(f"expected pinned wheel {name}, got {wheel.name}")
    data = wheel.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"{wheel.name} does not match the repository's pinned SHA-256")
    if checksums is not None:
        matches = [
            digest for digest, name in (
                line.split(maxsplit=1) for line in checksums.read_text().splitlines() if line.strip()
            ) if name.lstrip("*") == wheel.name
        ]
        if matches != [expected]:
            raise ValueError(f"{wheel.name} does not match its release SHA256SUMS entry")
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


def check_licenses(source):
    licenses = MODULE / "licenses"
    if source.read("pgserver/licenses/PostgreSQL.txt") != (licenses / "PostgreSQL.txt").read_bytes():
        raise ValueError("wheel licence changed: PostgreSQL.txt")
    if hashlib.sha256((licenses / "THIRD-PARTY.txt").read_bytes()).hexdigest() != THIRD_PARTY_SHA256:
        raise ValueError("third-party notices do not match the audited PostgreSQL source")


def package(wheel, checksums, output):
    platform = next((target for target, (name, _) in WHEELS.items() if wheel.name == name), None)
    if platform is None:
        raise ValueError(f"wheel filename is not pinned: {wheel.name}")

    tar_bytes = io.BytesIO()
    with verified_wheel(wheel, platform, checksums) as source, tarfile.open(
        fileobj=tar_bytes, mode="w", format=tarfile.USTAR_FORMAT
    ) as archive:
        check_licenses(source)
        version = json.loads(source.read("pgserver/_build_info.json"))["version"]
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("checksums", type=Path, nargs="?", help="optional release SHA256SUMS cross-check")
    parser.add_argument("--output", type=Path, default=MODULE / "assets")
    args = parser.parse_args()
    try:
        package(args.wheel, args.checksums, args.output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
