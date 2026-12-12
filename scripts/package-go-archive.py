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
WHEEL_PLATFORMS = {
    "linux_amd64": r"manylinux_2_17_x86_64(?:\.manylinux2014_x86_64)?",
    "linux_arm64": r"manylinux_2_17_aarch64(?:\.manylinux2014_aarch64)?",
    "darwin_arm64": r"macosx_14_0_arm64",
}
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


def verify_wheel(wheel, checksums):
    matches = [
        digest for digest, name in (
            line.split(maxsplit=1) for line in checksums.read_text().splitlines() if line.strip()
        ) if name.lstrip("*") == wheel.name
    ]
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    if matches != [digest]:
        raise ValueError(f"{wheel.name} does not match its release SHA256SUMS entry")
    return digest


def package(wheel, checksums, output, signed_macos_dir):
    platform = next(
        (name for name, tag in WHEEL_PLATFORMS.items() if re.fullmatch(
            r"pgserver_pg18-[^-]+-[^-]+-[^-]+-" + tag + r"\.whl", wheel.name
        )),
        None,
    )
    if platform is None:
        raise ValueError(f"unsupported PostgreSQL 18 wheel: {wheel.name}")
    if signed_macos_dir and platform != "darwin_arm64":
        raise ValueError("--signed-macos-dir applies only to a macOS wheel")
    wheel_digest = verify_wheel(wheel, checksums)
    required = required_files(platform)

    tar_bytes = io.BytesIO()
    with ZipFile(wheel) as source, tarfile.open(fileobj=tar_bytes, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        metadata = json.loads(source.read("pgserver/_build_info.json"))
        if not re.fullmatch(r"18\.\d+", metadata["version"]):
            raise ValueError("expected PostgreSQL 18 build metadata")
        for notice in ("PostgreSQL.txt", "pgvector.txt"):
            if source.read(f"pgserver/licenses/{notice}") != (MODULE / "licenses" / notice).read_bytes():
                raise ValueError(f"wheel licence changed: {notice}")
        local_files = {}
        for entry in source.infolist():
            if entry.is_dir() or not entry.filename.startswith(PREFIX):
                continue
            name = entry.filename.removeprefix(PREFIX)
            if name not in required and not EXTRA_SHARE.fullmatch(name):
                continue
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if kind not in (0, stat.S_IFREG) or name in local_files:
                raise ValueError(f"not a unique regular wheel file: {name}")
            local_files[name] = entry
        if required - local_files.keys():
            raise ValueError(f"wheel is missing {sorted(required - local_files.keys())}")

        names = sorted(local_files)
        native = native_files(platform)
        for name in names:
            data = source.read(local_files[name])
            if signed_macos_dir and name in native:
                signed = signed_macos_dir / name
                subprocess.run(["codesign", "--verify", "--strict", str(signed)], check=True)
                data = signed.read_bytes()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode(name)
            archive.addfile(info, io.BytesIO(data))

    compressed = subprocess.run(
        ["zstd", "--quiet", "--single-thread", "-19", "-c"],
        input=tar_bytes.getvalue(), stdout=subprocess.PIPE, check=True,
    ).stdout
    manifest = {
        "version": metadata["version"],
        "sha256": hashlib.sha256(compressed).hexdigest(),
        "wheel": wheel.name,
        "wheel_sha256": wheel_digest,
        "wheel_release": metadata["release_tag"],
        "files": names,
    }
    output.mkdir(parents=True, exist_ok=True)
    (output / f"{platform}.tar.zst").write_bytes(compressed)
    (output / f"{platform}.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"{platform}: {len(compressed):,} bytes, {len(names)} files, SHA256 {manifest['sha256']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("checksums", type=Path, help="trusted SHA256SUMS from the wheel release")
    parser.add_argument("--output", type=Path, default=MODULE / "assets")
    parser.add_argument("--signed-macos-dir", type=Path, help="trusted tree of the wheel's re-signed Mach-O files")
    args = parser.parse_args()
    package(args.wheel, args.checksums, args.output, args.signed_macos_dir)
