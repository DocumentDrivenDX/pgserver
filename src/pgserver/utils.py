from urllib.parse import quote
from pathlib import Path
import typing
from typing import Optional, List, Dict
import subprocess
import json
import logging
import hashlib
import os
import socket
import platform
import stat
import psutil
import datetime
import shutil

_logger = logging.getLogger('pgserver')

class PostmasterInfo:
    """Parsed contents of the PGDATA/postmaster.pid file."""

    def __init__(self, lines : List[str]):
        _lines = ['pid', 'pgdata', 'start_time', 'port', 'socket_dir', 'hostname', 'shared_memory_info', 'status']
        assert len(lines) == len(_lines), f"_lines: {_lines=} lines: {lines=}"
        clean_lines = [ line.strip() for line in lines ]

        raw : Dict[str,str] = dict(zip(_lines, clean_lines))

        self.pid = int(raw['pid'])
        self.pgdata = Path(raw['pgdata'])
        self.start_time = datetime.datetime.fromtimestamp(int(raw['start_time']))

        if raw['socket_dir']:
            self.socket_dir = Path(raw['socket_dir'])
        else:
            self.socket_dir = None

        if raw['hostname']:
            self.hostname = raw['hostname']
        else:
            self.hostname = None

        if raw['port']:
            self.port = int(raw['port'])
        else:
            self.port = None

        self.shmem_info = raw['shared_memory_info']
        self.status = raw['status']

        self.process = None
        self._init_process_meta()

    def _init_process_meta(self) -> None:
        self.identity = 'unknown'
        try:
            process = psutil.Process(self.pid)
        except psutil.NoSuchProcess:
            self.identity = 'dead'
            return
        except psutil.AccessDenied:
            return

        try:
            name = process.name().lower().removesuffix('.exe')
            if name != 'postgres':
                self.identity = 'foreign'
                return
            try:
                datadir = process.cwd()
            except psutil.AccessDenied:
                cmdline = process.cmdline()
                datadir = cmdline[cmdline.index('-D') + 1]
                if not os.path.isabs(datadir):
                    return
        except (OSError, ValueError, IndexError, NotImplementedError, psutil.Error):
            return

        if os.path.realpath(datadir) == os.path.realpath(str(self.pgdata)):
            self.identity = 'running'
            self.process = process
        else:
            self.identity = 'foreign'

    def is_running(self) -> bool:
        return self.process is not None and self.process.is_running()

    @classmethod
    def read_from_pgdata(cls, pgdata : Path) -> Optional['PostmasterInfo']:
        postmaster_file = pgdata / 'postmaster.pid'
        if not postmaster_file.exists():
            return None

        lines = postmaster_file.read_text().splitlines()
        return cls(lines)

    def get_uri(self, user : str = 'postgres', database : Optional[str] = None) -> str:
        if database is None:
            database = user

        encoded_database = quote(database, safe='')

        if self.socket_dir is not None:
            host = f"?host={quote(str(self.socket_dir), safe='/')}"
            if self.port is not None:
                host += f"&port={self.port}"
            return f"postgresql://{user}:@/{encoded_database}{host}"
        elif self.port is not None:
            assert self.hostname is not None
            return f"postgresql://{user}:@{self.hostname}:{self.port}/{encoded_database}"
        else:
            raise RuntimeError("postmaster.pid does not contain port or socket information")

    @property
    def shmget_id(self) -> Optional[int]:
        if platform.system() == 'Windows':
            return None

        if not self.shmem_info:
            return None
        raw_id = self.shmem_info.split()[-1]
        return int(raw_id)

    @property
    def socket_path(self) -> Optional[Path]:
        if self.socket_dir is not None:
            return self.socket_dir / f'.s.PGSQL.{self.port}'
        return None

    def __repr__(self) -> str:
        return f"PostmasterInfo(pid={self.pid}, pgdata={self.pgdata}, start_time={self.start_time}, hostname={self.hostname} port={self.port}, socket_dir={self.socket_dir} status={self.status}, process={self.process})"

    def __str__(self) -> str:
        return self.__repr__()

def process_is_running(pid : int) -> bool:
    assert pid is not None
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True

def entry_pid(entry) -> int:
    return entry[0] if isinstance(entry, list) else entry

CREATE_TIME_TOLERANCE_SECONDS = 60.0

def _create_time_matches(stored, current) -> bool:
    try:
        return abs(float(current) - float(stored)) <= CREATE_TIME_TOLERANCE_SECONDS
    except (TypeError, ValueError):
        return False

def registered_pid_is_live(entry) -> bool:
    if not isinstance(entry, list) or len(entry) < 2:
        return False
    try:
        current = psutil.Process(int(entry[0])).create_time()
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True
    except (OSError, TypeError, ValueError, OverflowError):
        return False
    return _create_time_matches(entry[1], current)

if platform.system() != 'Windows':
    def ensure_user_exists(username : str) -> Optional['pwd.struct_passwd']:
        import pwd

        try:
            entry = pwd.getpwnam(username)
        except KeyError:
            entry = None

        if entry is None:
            if platform.system() == 'Darwin':
                raise RuntimeError(
                    f"Cannot run PostgreSQL as system user '{username}': the user "
                    f"'{username}' does not exist and macOS has no 'useradd' command, "
                    f"so pgserver cannot create it automatically. Please create the "
                    f"system user '{username}' (for example with an administration "
                    f"tool) and try again.")
            subprocess.run(["useradd", "-s", "/bin/bash", username], check=True, capture_output=True, text=True)
            entry = pwd.getpwnam(username)

        return entry

    def user_can_traverse(directory : Path, username : str) -> bool:
        try:
            completed = subprocess.run(['test', '-x', str(directory)],
                                       user=username, capture_output=True)
        except (KeyError, PermissionError, OSError, ValueError):
            return False
        return completed.returncode == 0

    def ensure_user_can_traverse(path : Path, username : str) -> None:
        prefix = path.parent
        while True:
            if not user_can_traverse(prefix, username):
                raise PermissionError(
                    f"Cannot run PostgreSQL as system user '{username}': user '{username}' "
                    f"cannot reach '{path}' because ancestor directory '{prefix}' does not "
                    f"allow it traversal (execute) permission. pgserver never widens the "
                    f"permissions of ancestor directories; please adjust '{prefix}', or run "
                    f"from a location the user can already reach.")
            if prefix == prefix.parent:
                break
            prefix = prefix.parent

    def make_private_socket_dir(username : str) -> Path:
        import os
        import tempfile

        path = Path(tempfile.mkdtemp(prefix='pgserver_socket_', dir='/tmp'))
        entry = ensure_user_exists(username)
        os.chown(path, entry.pw_uid, entry.pw_gid)
        path.chmod(0o700)
        return path

    def ensure_folder_permissions(path: Path, flag : int):
        g_rx_o_rx = stat.S_IRGRP |  stat.S_IROTH | stat.S_IXGRP | stat.S_IXOTH

        def _helper(path: Path):
            if path.is_dir():
                path.chmod(path.stat().st_mode | g_rx_o_rx )
                for child in path.iterdir():
                    _helper(child)
            else:
                path.chmod(path.stat().st_mode | flag)

        _helper(path)

def remove_private_socket_dir(socket_dir : Optional[Path]) -> None:
    if socket_dir is not None and socket_dir.name.startswith('pgserver_socket_'):
        try:
            socket_dir.rmdir()
        except OSError as err:
            _logger.warning(f"Could not remove socket directory {socket_dir}: {err}")

class DiskList:
    def __init__(self, path : Path):
        self.path = path

    def get_and_add(self, value : int) -> List[typing.Union[int, list]]:
        old_values = self.get()
        values = old_values.copy()
        replaced = False
        for index, entry in enumerate(values):
            if entry_pid(entry) != value:
                continue
            current = psutil.Process(value).create_time()
            if not (isinstance(entry, list) and len(entry) >= 2 and _create_time_matches(entry[1], current)):
                values[index] = [value, current]
                replaced = True
            break
        else:
            values.append([value, psutil.Process(value).create_time()])
            replaced = True
        if replaced:
            self.put(values)
        return old_values

    def get_and_remove(self, value : int) -> List[typing.Union[int, list]]:
        old_values = self.get()
        values = [entry for entry in old_values if entry_pid(entry) != value]
        if len(values) != len(old_values):
            self.put(values)
        return old_values

    def get(self) -> List[typing.Union[int, list]]:
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text())

    def put(self, values : List[typing.Union[int, list]]) -> None:
        self.path.write_text(json.dumps(values))


def socket_name_length_ok(socket_name : Path):
    if socket_name.exists():
        return socket_name.is_socket()

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(socket_name))
        return True
    except OSError as err:
        if 'AF_UNIX path too long' in str(err):
            return False
        raise err
    finally:
        sock.close()
        socket_name.unlink(missing_ok=True)

def find_suitable_socket_dir(pgdata, runtime_path) -> Path:
    string_identifier = f'{pgdata}-{pgdata.stat().st_ino}'
    path_hash = hashlib.sha256(string_identifier.encode()).hexdigest()[:10]

    candidate_socket_dir = [
        pgdata,
        runtime_path / path_hash,
    ]

    ok_path = None
    for path in candidate_socket_dir:
        path.mkdir(parents=True, exist_ok=True)
        if path != pgdata:
            path.chmod(0o700)
        if socket_name_length_ok(path / '.s.PGSQL.5432'):
            ok_path = path
            _logger.info(f"Using socket path: {path}")
            break
        else:
            _logger.info(f"Socket path too long: {path}. Will try a different directory for socket.")

    if ok_path is None:
        raise RuntimeError("Could not find a suitable socket path")

    return ok_path

def find_suitable_port(address : Optional[str] = None) -> int:
    if address is None:
        address = '127.0.0.1'
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind((address, 0))
    port = sock.getsockname()[1]
    sock.close()
    return port
