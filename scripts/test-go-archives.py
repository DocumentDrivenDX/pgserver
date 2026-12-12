#!/usr/bin/env python3
"""Check each Go archive and boot the Linux amd64 archive in a minimal sandbox."""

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
import socket
import struct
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


def extract(platform_name, assets, tree, manifest):
    archive = assets / f"{platform_name}.tar.zst"
    check(hashlib.sha256(archive.read_bytes()).hexdigest() == manifest["sha256"], "archive SHA256 mismatch")
    data = subprocess.check_output(["zstd", "-qdc", str(archive)])
    required = packager.required_files(platform_name)
    names = []
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for entry in tar:
            name = entry.name
            check(name in required or packager.EXTRA_SHARE.fullmatch(name), f"unexpected path {name}")
            check(entry.isfile() and entry.mode == packager.mode(name), f"wrong file type or mode: {name}")
            check(entry.uid == entry.gid == entry.mtime == 0, f"unnormalized tar metadata: {name}")
            target = tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(entry) as source, target.open("xb") as dest:
                shutil.copyfileobj(source, dest)
            target.chmod(entry.mode)
            names.append(name)
    check(names == sorted(set(names)) == manifest["files"], "archive and manifest file lists differ")
    check(required <= set(names), "required files missing")
    print(f"{platform_name}: checked {len(names)} archive paths and SHA256")


def linux_refs(platform_name, path, relative):
    data = subprocess.check_output(["readelf", "-hldW", path], text=True)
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
    otool = shutil.which("otool") or shutil.which("llvm-otool")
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
    return external


def query(address, database, sql):
    """Use the PostgreSQL simple-query protocol with the sandbox's trust auth."""
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(10)
        conn.connect(str(address))
        startup = b"\x00\x03\x00\x00user\x00postgres\x00database\x00" + database.encode() + b"\x00\x00"
        conn.sendall(struct.pack("!I", len(startup) + 4) + startup)
        rows = []
        with conn.makefile("rb") as stream:
            for ready in range(2):
                while True:
                    kind = stream.read(1)
                    check(kind, "server closed the connection")
                    length, = struct.unpack("!I", stream.read(4))
                    data = stream.read(length - 4)
                    if kind == b"E":
                        raise RuntimeError(data.replace(b"\x00", b" ").decode())
                    if kind == b"R":
                        check(data == b"\x00" * 4, "unexpected authentication method")
                    if kind == b"D":
                        check(data[:2] == b"\x00\x01", "expected a single SQL result column")
                        rows.append(data[6:].decode())
                    if kind == b"Z":
                        break
                if ready == 0:
                    command = sql.encode() + b"\x00"
                    conn.sendall(b"Q" + struct.pack("!I", len(command) + 4) + command)
        return rows


def sandbox(tree, state, libs):
    interpreter = INTERPRETERS["linux_amd64"]
    shell_deps = subprocess.check_output(["ldd", "/bin/sh"], text=True)
    library_paths = dict(re.findall(r"^\s*(\S+) => (/\S+)", shell_deps, re.M))
    cache = subprocess.check_output(["ldconfig", "-p"], text=True)
    for lib in libs:
        match = re.search(rf"^\s*{re.escape(lib)} \([^\n]*x86-64[^\n]*\) => (/\S+)", cache, re.M)
        check(match, f"required host library missing: {lib}")
        library_paths[lib] = match[1]

    passwd = state / "passwd"
    passwd.write_text(f"pgtest:x:{os.getuid()}:{os.getgid()}:pgtest:/state:/bin/sh\n")
    command = [
        "bwrap", "--die-with-parent", "--unshare-net", "--clearenv",
        "--dev", "/dev", "--proc", "/proc", "--dir", "/tmp", "--dir", "/runtime",
        "--ro-bind", str(tree), "/archive", "--bind", str(state), "/state",
        "--ro-bind", "/bin/sh", "/bin/sh", "--ro-bind", interpreter, interpreter,
        "--ro-bind", str(passwd), "/etc/passwd", "--chdir", "/state",
    ]
    for lib, path in sorted(library_paths.items()):
        command += ["--ro-bind", path, "/runtime/" + lib]
    for key, value in {
        "PATH": "/bin", "HOME": "/state", "LC_ALL": "C", "TZ": "UTC",
        "LD_LIBRARY_PATH": "/runtime", "LD_DEBUG": "libs,files", "LD_DEBUG_OUTPUT": "/state/loader",
    }.items():
        command += ["--setenv", key, value]
    return command + ["--"]


def smoke(tree, state, libs, version):
    check(platform.system() == "Linux" and platform.machine() == "x86_64", "live test requires Linux amd64")
    check(os.getuid() != 0, "PostgreSQL must run as a non-root user")
    state.mkdir(mode=0o700)
    command = sandbox(tree, state, libs)
    subprocess.run(command + [
        "/archive/bin/initdb", "-D", "/state/data", "--locale=C", "--encoding=UTF8",
        "--auth=trust", "--username=postgres",
    ], check=True, stdout=subprocess.DEVNULL, timeout=60)

    with (state / "server.log").open("w+") as log, subprocess.Popen(command + [
        "/archive/bin/postgres", "-D", "/state/data", "-h", "", "-k", "/state",
        "-c", "unix_socket_permissions=0700", "-c", "timezone=UTC",
    ], stdout=log, stderr=log) as server:
        pidfile = state / "data/postmaster.pid"
        address = state / ".s.PGSQL.5432"
        pid = None
        try:
            for _ in range(100):
                if server.poll() is not None:
                    log.seek(0)
                    raise RuntimeError(log.read())
                if pidfile.exists():
                    lines = pidfile.read_text().splitlines()
                    if lines:
                        pid = int(lines[0])
                    if lines and lines[-1].strip() == "ready":
                        break
                time.sleep(0.1)
            else:
                raise RuntimeError("server did not become ready")
            check(query(address, "postgres", "SHOW server_version") == [version], "wrong server version")
            query(address, "postgres", "CREATE DATABASE smoke")
            rows = query(address, "smoke", """
                CREATE EXTENSION IF NOT EXISTS plpgsql;
                CREATE FUNCTION sample() RETURNS int LANGUAGE plpgsql AS
                $$ BEGIN RETURN 42; END $$;
                SELECT sample();
                SELECT to_tsvector('english', 'running');
            """)
            check(rows == ["42", "'run':1"], f"unexpected query results: {rows}")
        finally:
            if server.poll() is None:
                if pid is None and pidfile.exists():
                    pid = int(pidfile.read_text().splitlines()[0])
                if pid is None:
                    server.terminate()
                else:
                    os.kill(pid, signal.SIGINT)
                try:
                    server.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    if pid is not None:
                        os.kill(pid, signal.SIGKILL)
                    server.kill()
                    raise
        check(server.returncode == 0 and not pidfile.exists(), "PostgreSQL did not shut down cleanly")

    loaded = set()
    for trace in state.glob("loader.*"):
        loaded.update(posixpath.normpath(ref) for ref in re.findall(r"calling init:\s*(/\S+)", trace.read_text()))
    loaded.add(INTERPRETERS["linux_amd64"])
    check({"/archive/lib/libpq.so.5", "/archive/lib/postgresql/plpgsql.so",
           "/archive/lib/postgresql/dict_snowball.so"} <= loaded, f"loader trace is missing bundled libraries: {sorted(loaded)}")
    external = sorted(ref for ref in loaded if not ref.startswith("/archive/"))
    print(f"linux_amd64: libraries loaded outside the archive: {', '.join(external)}")
    print("linux_amd64: initdb, private socket, PL/pgSQL, Snowball and clean shutdown passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, default=packager.MODULE / "assets")
    parser.add_argument("--work-dir", type=Path, default=Path.home() / ".cache/pgserver-go")
    args = parser.parse_args()
    manifests = {
        target: json.loads((args.assets / f"{target}.json").read_text())
        for target in packager.WHEEL_PLATFORMS
    }
    identities = {(m["version"], m["wheel_release"]) for m in manifests.values()}
    check(len(identities) == 1, "archives came from different wheel releases")
    args.work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="test-", dir=args.work_dir) as work:
        root = Path(work)
        for target, manifest in manifests.items():
            tree = root / target
            extract(target, args.assets, tree, manifest)
            external = check_references(target, tree)
            if target == "linux_amd64":
                smoke(tree, root / "state", external, manifest["version"])
            else:
                print(f"{target}: PostgreSQL was not run")
