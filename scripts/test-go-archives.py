#!/usr/bin/env python3
"""Check Go archives and smoke-test PostgreSQL on the current platform."""

import argparse
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import posixpath
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time

spec = importlib.util.spec_from_file_location(
    "package_go_archive", Path(__file__).with_name("package-go-archive.py")
)
packager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packager)

LINUX_LIBS = {"libc.so.6", "libdl.so.2", "libm.so.6", "libpthread.so.0", "librt.so.1", "libz.so.1"}
MAC_LIBS = {"/usr/lib/libSystem.B.dylib", "/usr/lib/libz.1.dylib"}
INTERPRETERS = {
    "linux_amd64": "/lib64/ld-linux-x86-64.so.2",
    "linux_arm64": "/lib/ld-linux-aarch64.so.1",
}


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def extract(target, assets, tree, source, manifest):
    archive = assets / f"{target}.tar.zst"
    check(hashlib.sha256(archive.read_bytes()).hexdigest() == manifest["sha256"], "archive SHA256 mismatch")
    data = subprocess.check_output(["zstd", "-qdc", str(archive)])
    expected = packager.wheel_files(source, target)
    names = []
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for entry in tar:
            name = entry.name
            check(name in expected, f"unexpected path {name}")
            check(entry.isfile() and entry.mode == packager.mode(name), f"wrong file type or mode: {name}")
            check(entry.uid == entry.gid == entry.mtime == 0, f"unnormalized tar metadata: {name}")
            with tar.extractfile(entry) as file:
                content = file.read()
            check(content == source.read(expected[name]), f"contents differ from wheel: {name}")
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as output:
                output.write(content)
            path.chmod(entry.mode)
            names.append(name)
    check(names == sorted(expected), "archive and wheel file lists differ")
    print(f"{target}: checked {len(names)} archive paths, contents and SHA256")


def llvm_tool(name):
    """Find a LLVM tool installed outside PATH, e.g. /usr/lib/llvm-18/bin/llvm-otool."""
    candidates = []
    for bin_dir in Path("/usr/lib").glob("llvm-*/bin"):
        tool = bin_dir / name
        if tool.is_file() and os.access(tool, os.X_OK):
            match = re.search(r"\d+(?:\.\d+)*$", bin_dir.parent.name)
            version = tuple(int(part) for part in match.group(0).split(".")) if match else ()
            candidates.append((version, str(tool)))
    return max(candidates)[1] if candidates else None


def linux_refs(platform_name, path, relative):
    readelf = shutil.which("readelf") or shutil.which("llvm-readelf") or llvm_tool("llvm-readelf")
    check(readelf, "install readelf or llvm-readelf to check ELF files")
    data = subprocess.check_output([readelf, "-hldW", path], text=True)
    machine = "Advanced Micro Devices X86-64" if platform_name == "linux_amd64" else "AArch64"
    check(re.search(rf"Machine:\s+{machine}$", data, re.M), f"{relative}: unexpected ELF architecture")
    expected_interpreter = [INTERPRETERS[platform_name]] if relative.startswith("bin/") else []
    check(re.findall(r"Requesting program interpreter: (.*?)\]", data) == expected_interpreter,
          f"{relative}: unexpected program interpreter")
    paths = re.findall(r"\((?:RUNPATH|RPATH)\).*?\[(.*?)\]", data)
    check(all(p in {"$ORIGIN", "$ORIGIN/..", "$ORIGIN/../lib"} for p in paths),
          f"{relative}: unexpected loader search path")
    for ref in re.findall(r"\(NEEDED\).*?\[(.*?)\]", data):
        if ref in LINUX_LIBS:
            yield ref, True
        else:
            candidates = [
                posixpath.normpath(posixpath.join(p.replace("$ORIGIN", posixpath.dirname(relative)), ref))
                for p in paths
            ]
            check(ref == "libpq.so.5" and "lib/libpq.so.5" in candidates, f"{relative}: unresolved {ref}")
            yield "lib/libpq.so.5", False


def mac_refs(path, relative):
    otool = shutil.which("otool") or shutil.which("llvm-otool") or llvm_tool("llvm-otool")
    check(otool, "install otool or llvm-otool to check the Mach-O files")
    header = subprocess.check_output([otool, "-hv", path], text=True)
    check(re.search(r"MH_MAGIC_64\s+ARM64\s", header), f"{relative}: unexpected Mach-O architecture")
    data = subprocess.check_output([otool, "-l", path], text=True)
    check(re.search(r"cmd LC_CODE_SIGNATURE\s", data), f"{relative}: absent Mach-O signature")
    check(not re.search(r"cmd LC_RPATH\s", data), f"{relative}: unexpected LC_RPATH")
    for command, ref in re.findall(
        r"cmd (LC_\w+)\s+cmdsize \d+\s+name (.*?) \(offset \d+\)", data
    ):
        if command == "LC_LOAD_DYLINKER":
            check(ref == "/usr/lib/dyld", f"{relative}: unexpected dynamic linker {ref}")
        elif command != "LC_ID_DYLIB":
            if ref in MAC_LIBS:
                yield ref, True
            else:
                prefix = "@loader_path/"
                check(ref.startswith(prefix), f"{relative}: unresolved {ref}")
                target = posixpath.normpath(posixpath.join(posixpath.dirname(relative), ref.removeprefix(prefix)))
                check(target == "lib/libpq.5.dylib", f"{relative}: unresolved {ref}")
                yield target, False


def check_references(platform_name, tree):
    external = set()
    for relative in sorted(packager.native_files(platform_name)):
        path = tree / relative
        refs = list(mac_refs(path, relative) if platform_name == "darwin_arm64" else linux_refs(
            platform_name, path, relative
        ))
        for ref, system in refs:
            if system:
                external.add(ref)
            else:
                check((tree / ref).is_file(), f"{relative}: missing {ref}")
        if relative == "bin/initdb":
            expected = "lib/libpq.5.dylib" if platform_name == "darwin_arm64" else "lib/libpq.so.5"
            check((expected, False) in refs, "initdb must reference the bundled libpq")
    print(f"{platform_name}: external library references: {', '.join(sorted(external))}")


def smoke(tree, state, source, version):
    check(os.getuid() != 0, "PostgreSQL must run as a non-root user")
    state.mkdir(mode=0o700)
    psql = tree / "bin/psql"
    psql.write_bytes(source.read(packager.PREFIX + "bin/psql"))
    psql.chmod(0o755)
    env = {"HOME": str(state), "PATH": "/usr/bin:/bin", "TZ": "UTC", "LC_ALL": "C"}
    data = state / "data"
    subprocess.run([
        tree / "bin/initdb", "-D", data, "--locale=C", "--encoding=UTF8",
        "--auth=trust", "--username=postgres",
    ], env=env, check=True, stdout=subprocess.DEVNULL, timeout=60)

    def query(database, sql):
        return subprocess.check_output([
            psql, "-XAtqw", "-v", "ON_ERROR_STOP=1", "-h", state, "-p", "5432",
            "-U", "postgres", "-d", database, "-c", sql,
        ], env=env, text=True, timeout=10).splitlines()

    pidfile = data / "postmaster.pid"
    log_path = state / "server.log"
    with log_path.open("wb") as log, subprocess.Popen([
        tree / "bin/postgres", "-D", data, "-h", "", "-k", state, "-p", "5432",
        "-c", "unix_socket_permissions=0700", "-c", "timezone=UTC",
    ], env=env, stdout=log, stderr=log, start_new_session=True) as server:
        try:
            for _ in range(150):
                if server.poll() is not None:
                    raise RuntimeError(log_path.read_text())
                if pidfile.exists() and pidfile.read_text().rstrip().endswith("\nready"):
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError(f"server did not become ready\n{log_path.read_text()}")
            check(query("postgres", "SHOW server_version") == [version], "wrong server version")
            query("postgres", "CREATE DATABASE smoke")
            rows = query("smoke", """
                CREATE EXTENSION IF NOT EXISTS plpgsql;
                CREATE FUNCTION sample() RETURNS int LANGUAGE plpgsql AS
                $$ BEGIN RETURN 42; END $$;
                SELECT sample();
                SELECT to_tsvector('english', 'running');
            """)
            check(rows == ["42", "'run':1"], f"unexpected query results: {rows}")
        finally:
            if server.poll() is None:
                server.send_signal(signal.SIGINT)
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(server.pid, signal.SIGKILL)
                    raise
        check(server.returncode == 0 and not pidfile.exists(), "PostgreSQL did not shut down cleanly")
    print("initdb, private socket, PL/pgSQL, Snowball and clean shutdown passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheels", type=Path, help="directory containing the release wheels")
    parser.add_argument("--checksums", type=Path, help="release SHA256SUMS file (default: <wheels>/SHA256SUMS)")
    parser.add_argument("--all", action="store_true", help="also check the foreign archives without running them")
    parser.add_argument("--assets", type=Path, default=packager.MODULE / "assets")
    parser.add_argument("--work-dir", type=Path, default=Path.home() / ".cache/pgserver-go")
    parser.add_argument(
        "--python-tag",
        default=packager.DEFAULT_PYTHON_TAG,
        help="CPython wheel tag to select (default: cp311)",
    )
    args = parser.parse_args()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
    host = f"{platform.system().lower()}_{arch}"
    check(host in packager.TARGETS, f"unsupported test platform: {host}")
    checksums = args.checksums or (args.wheels / "SHA256SUMS")
    wheels_map = packager.load_wheels(checksums, python_tag=args.python_tag)
    if args.all:
        missing = set(packager.TARGETS) - wheels_map.keys()
        check(not missing, f"{checksums}: missing {args.python_tag} wheels for {sorted(missing)}")
        targets = list(packager.TARGETS)
    else:
        check(host in wheels_map, f"{checksums}: missing {args.python_tag} wheel for {host}")
        targets = [host]
    args.work_dir.mkdir(parents=True, exist_ok=True)
    versions = set()
    with tempfile.TemporaryDirectory(prefix="test-", dir=args.work_dir.resolve()) as work:
        root = Path(work)
        for target in targets:
            tree = root / target
            manifest = json.loads((args.assets / f"{target}.json").read_text())
            name, expected_sha = wheels_map[target]
            wheel = args.wheels / name
            with packager.verified_wheel(wheel, name, expected_sha) as source:
                version = json.loads(source.read("pgserver/_build_info.json"))["version"]
                check(manifest["version"] == version, f"{target}: version does not match wheel")
                versions.add(version)
                extract(target, args.assets, tree, source, manifest)
                check_references(target, tree)
                if target == host:
                    smoke(tree, root / "state", source, version)
                else:
                    print(f"{target}: PostgreSQL was not run")
    check(len(versions) == 1, f"archives report inconsistent PostgreSQL versions: {sorted(versions)}")
