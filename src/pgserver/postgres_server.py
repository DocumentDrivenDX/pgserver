from pathlib import Path
from typing import Optional, Union
import shutil
import shlex
import atexit
import subprocess
import os
import logging
import platform
import psutil
import threading
import time

from ._commands import POSTGRES_BIN_PATH, initdb, pg_ctl
from .utils import find_suitable_port, find_suitable_socket_dir, DiskList, PostmasterInfo, entry_pid, process_is_running, registered_pid_is_live, remove_private_socket_dir

if platform.system() != 'Windows':
    from .utils import (ensure_user_exists, ensure_folder_permissions, ensure_user_can_traverse,
                        user_can_traverse, make_private_socket_dir)

_logger = logging.getLogger('pgserver')


def _log_text(log : Path) -> str:
    try:
        return log.read_text(errors="replace")
    except OSError as e:
        return f"<log unreadable: {e}>"

if platform.system() != 'Windows':
    def resolve_root_socket_dir(socket_dir : Path, username : str) -> Path:
        import pwd

        pw_entry = pwd.getpwnam(username)
        os.chown(socket_dir, pw_entry.pw_uid, pw_entry.pw_gid)
        if not user_can_traverse(socket_dir, username):
            _logger.info(f"Socket directory {socket_dir} is unreachable for user '{username}'; "
                         f"using a fresh private directory under /tmp.")
            return make_private_socket_dir(username)
        return socket_dir


_MODE_RANK = {None: 0, 'stop': 1, 'delete': 2}


def _stored_cleanup_mode(pgdata : Path) -> Optional[str]:
    try:
        value = (pgdata / '.cleanup_mode').read_text().strip()
    except OSError:
        return 'absent'
    return value if value in ('stop', 'delete') else None


class PostgresServer:
    import platformdirs
    import fasteners

    _handles: dict[tuple[Path, int], list['PostgresServer']] = {}
    _thread_lock = threading.Lock()

    runtime_path : Path = platformdirs.user_runtime_path('python_PostgresServer')
    lock_path = platformdirs.user_runtime_path('python_PostgresServer') / '.lockfile'
    _lock  = fasteners.InterProcessLock(lock_path)

    def __init__(self, pgdata : Path, *, cleanup_mode : Optional[str] = 'stop'):
        """Use get_server() to acquire a handle."""
        self.pgdata = pgdata.expanduser().resolve()
        self.log = self.pgdata / 'log'

        self.system_user = None

        if platform.system() != 'Windows' and os.geteuid() == 0:
            self.system_user = 'pgserver'
            ensure_user_exists(self.system_user)

        self.postgres_user = "postgres"
        list_path = self.pgdata / '.handle_pids.json'
        self.global_process_id_list = DiskList(list_path)
        self.cleanup_mode = cleanup_mode
        self._postmaster_info : Optional[PostmasterInfo] = None
        self._count = 0
        self._closed = False
        self._owner_pid = os.getpid()
        self._handle_key = (self.pgdata, self._owner_pid)
        assert cleanup_mode in [None, 'stop', 'delete']

        with self._thread_lock, self._lock:
            handles = self._handles.get(self._handle_key)
            if handles:
                self._postmaster_info = handles[0]._postmaster_info
                self._record_cleanup_mode()
                handles.append(self)
            else:
                self.pgdata.mkdir(exist_ok=True)
                self.ensure_pgdata_inited()
                self.ensure_postgres_running()
                self._record_cleanup_mode()
                self.global_process_id_list.get_and_add(self._owner_pid)
                self._handles[self._handle_key] = [self]
            atexit.register(self._cleanup)

    def get_postmaster_info(self) -> PostmasterInfo:
        assert self._postmaster_info is not None
        return self._postmaster_info

    def get_pid(self) -> Optional[int]:
        """Returns the pid of the postgresql server process, or None if it is not running."""
        return self.get_postmaster_info().pid

    def get_uri(self, database : Optional[str] = None) -> str:
        return self.get_postmaster_info().get_uri(database=database)

    def ensure_pgdata_inited(self) -> None:
        if platform.system() != 'Windows' and os.geteuid() == 0:
            import pwd
            import stat
            assert self.system_user is not None
            ensure_user_can_traverse(self.pgdata, self.system_user)
            ensure_user_can_traverse(POSTGRES_BIN_PATH, self.system_user)

            read_perm = stat.S_IRGRP | stat.S_IROTH
            execute_perm = stat.S_IXGRP | stat.S_IXOTH
            ensure_folder_permissions(POSTGRES_BIN_PATH, execute_perm | read_perm)
            ensure_folder_permissions(POSTGRES_BIN_PATH.parent / 'lib', read_perm)


            os.chown(self.pgdata, pwd.getpwnam(self.system_user).pw_uid,
                        pwd.getpwnam(self.system_user).pw_gid)

        if not (self.pgdata / 'PG_VERSION').exists():
            _logger.info(f'no PG_VERSION file found within {self.pgdata}. Initializing pgdata')
            for proc in psutil.process_iter(attrs=['name', 'cmdline']):
                if proc.info['name'] == 'postgres':
                    if proc.info['cmdline'] is not None and str(self.pgdata) in proc.info['cmdline']:
                        _logger.info(f"Found a running postgres server with same pgdata: {proc.as_dict(attrs=['name', 'pid', 'cmdline'])=}.\
                                            Assuming it is a leftover from a previous run on a different version of the same pgdata path, killing it.")
                        proc.terminate()
                        try:
                            proc.wait(2)
                        except psutil.TimeoutExpired:
                            pass
                        if proc.is_running():
                            proc.kill()
                            try:
                                proc.wait(10)
                            except psutil.TimeoutExpired:
                                raise RuntimeError(f'leftover postgres pid {proc.pid} did not exit')

            initdb(['--auth=trust', '--auth-local=trust', '--encoding=utf8', '-U', self.postgres_user], pgdata=self.pgdata,
                    user=self.system_user)
        else:
            _logger.info('PG_VERSION file found, skipping initdb')

    def ensure_postgres_running(self) -> None:
        postmaster_info = PostmasterInfo.read_from_pgdata(self.pgdata)
        if postmaster_info is not None and postmaster_info.identity == 'running':
            _logger.info(f"a postgres server is already running: {postmaster_info=} {postmaster_info.process=}")
            self._postmaster_info = postmaster_info
        else:
            if postmaster_info is None:
                _logger.info(f"no postmaster.pid file found in {self.pgdata}")
            elif postmaster_info.identity == 'unknown':
                _logger.warning(f"found a postmaster.pid file whose process identity is unknown: {postmaster_info=}. Keeping the file.")
            else:
                _logger.warning(f"postmaster.pid is stale ({postmaster_info=}). Removing it.")
                (self.pgdata / 'postmaster.pid').unlink(missing_ok=True)

            if platform.system() != 'Windows':
                socket_dir = find_suitable_socket_dir(self.pgdata, self.runtime_path)

                if self.system_user is not None and socket_dir != self.pgdata:
                    socket_dir = resolve_root_socket_dir(socket_dir, self.system_user)

                pg_ctl_args = ['-w',
                        '-o', '-h ""',
                        '-o',  '-k ' + shlex.quote(str(socket_dir)),
                        '-o', '-c unix_socket_permissions=0700',
                        '-l', str(self.log),
                        'start'
                ]
            else:
                socket_dir = None
                host = "127.0.0.1"
                port = find_suitable_port(host)
                pg_ctl_args = ['-w',
                        '-o', f'-h "{host}"',
                        '-o', f'-p {port}',
                        '-l', str(self.log),
                        'start'
                ]

            try:
                _logger.info(f"running pg_ctl... {pg_ctl_args=}")
                pg_ctl(pg_ctl_args,pgdata=self.pgdata, user=self.system_user, timeout=120)
            except subprocess.CalledProcessError as err:
                remove_private_socket_dir(socket_dir)
                _logger.error(f"Failed to start server.\nShowing contents of postgres server log ({self.log.absolute()}) below:\n{_log_text(self.log)}")
                raise err
            except subprocess.TimeoutExpired as err:
                remove_private_socket_dir(socket_dir)
                _logger.error(f"Timeout starting server.\nShowing contents of postgres server log ({self.log.absolute()}) below:\n{_log_text(self.log)}")
                raise err

            deadline = time.monotonic() + 120
            while True:
                _logger.info(f'waiting for postmaster info to show a running process')
                pinfo =  PostmasterInfo.read_from_pgdata(self.pgdata)
                _logger.info(f'running... checking if ready {pinfo=}')
                if pinfo is not None and pinfo.is_running() and pinfo.status == 'ready':
                    self._postmaster_info = pinfo
                    break
                if time.monotonic() > deadline:
                    raise RuntimeError(f'Server did not report ready within 120 s after pg_ctl returned; '
                                       f'last check: {pinfo=}; log: {self.log}')

                _logger.info(f'not ready yet... waiting a bit more...')
                time.sleep(1.)

        _logger.info(f"Now asserting server is running {self._postmaster_info=}")
        assert self._postmaster_info is not None
        assert self._postmaster_info.is_running()
        assert self._postmaster_info.status == 'ready'

    def _record_cleanup_mode(self) -> None:
        stored = _stored_cleanup_mode(self.pgdata)
        if stored != 'absent' and _MODE_RANK[self.cleanup_mode] >= _MODE_RANK[stored]:
            return
        path = self.pgdata / '.cleanup_mode'
        tmp = path.with_name(f'.cleanup_mode.{self._owner_pid}.tmp')
        tmp.write_text(str(self.cleanup_mode))
        os.replace(tmp, path)

    def _cleanup(self) -> None:
        if self._closed or self._owner_pid != os.getpid():
            return
        with self._thread_lock, self._lock:
            if self._closed:
                return
            handles = self._handles[self._handle_key]
            if len(handles) > 1:
                handles.remove(self)
                self._closed = True
                return

            registered_handles = self.global_process_id_list.get()
            live_handles = [entry for entry in registered_handles
                    if entry_pid(entry) != self._owner_pid and registered_pid_is_live(entry)]
            if registered_handles:
                self.global_process_id_list.put(live_handles)
            del self._handles[self._handle_key]
            self._closed = True
            _logger.info(f"exiting {os.getpid()} remaining {live_handles=}")
            if live_handles or self._owner_pid not in [entry_pid(entry) for entry in registered_handles]:
                return

            _logger.info(f"cleaning last handle for server: {self.pgdata}")
            mode = self.cleanup_mode
            stored = _stored_cleanup_mode(self.pgdata)
            if stored != 'absent' and _MODE_RANK[stored] < _MODE_RANK[mode]:
                mode = stored
            if mode is None:
                return

            assert mode in ['stop', 'delete']
            deleting = mode == 'delete'
            stuck : list[psutil.Process] = []
            if self._postmaster_info is not None:
                process = self._postmaster_info.process
                if process.is_running():
                    procs = None
                    if deleting:
                        try:
                            procs = [process, *process.children(recursive=True)]
                        except psutil.NoSuchProcess:
                            procs = [process]

                    try:
                        pg_ctl(['-w', 'stop'], pgdata=self.pgdata, user=self.system_user)
                        stopped = True
                    except subprocess.CalledProcessError:
                        stopped = False
                        pass

                    if not stopped:
                        _logger.warning(f"Failed to stop server, killing it instead.")
                        process.terminate()
                        try:
                            process.wait(2)
                        except psutil.TimeoutExpired:
                            pass
                        if process.is_running():
                            try:
                                process.kill()
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass

                    if deleting:
                        _, alive = psutil.wait_procs(procs, timeout=5)
                        for proc in alive:
                            try:
                                proc.kill()
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass
                        _, alive = psutil.wait_procs(alive, timeout=3)
                        for proc in alive:
                            try:
                                if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                                    stuck.append(proc)
                            except psutil.NoSuchProcess:
                                pass
                            except psutil.AccessDenied:
                                stuck.append(proc)
                    else:
                        deadline = time.monotonic() + 10
                        while process_is_running(process.pid):
                            if time.monotonic() > deadline:
                                raise RuntimeError(f'postmaster pid {process.pid} did not exit within 10 s '
                                                   f'after stopping {self.pgdata}; log: {self.log}')
                            time.sleep(0.01)

                remove_private_socket_dir(self._postmaster_info.socket_dir)

            if mode == 'stop':
                return

            assert mode == 'delete'
            if stuck:
                _logger.warning(f"PostgreSQL processes {sorted(p.pid for p in stuck)} did not exit; "
                                f"keeping {self.pgdata} instead of deleting it under a running process.")
                return
            shutil.rmtree(str(self.pgdata))

    def psql(self, command : str) -> str:
        """Runs a psql command passed via stdin; any failing statement raises subprocess.CalledProcessError."""
        executable = POSTGRES_BIN_PATH / 'psql'
        stdout = subprocess.check_output([str(executable), '-X', '--set', 'ON_ERROR_STOP=1', self.get_uri()],
                                         input=command.encode())
        return stdout.decode("utf-8")

    def __enter__(self):
        self._count += 1
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._count -= 1
        if self._count <= 0:
            self.cleanup()

    def cleanup(self) -> None:
        """Releases this handle; the last handle applies the cleanup mode."""
        self._cleanup()
        atexit.unregister(self._cleanup)


def get_server(pgdata : Union[Path,str] , cleanup_mode : Optional[str] = 'stop' ) -> PostgresServer:
    """Returns a handle to the PostgreSQL server for pgdata, creating it if needed.

    A data directory kept by any handle is kept: the most conservative cleanup_mode of all handles
    opened on it, in this process or another (None, then 'stop', then 'delete'), applies, so
    'delete' never removes data another handle asked to keep.
    """
    if isinstance(pgdata, str):
        pgdata = Path(pgdata)
    pgdata = pgdata.expanduser().resolve()

    if not pgdata.parent.exists():
        raise FileNotFoundError(f"Parent directory of pgdata does not exist: {pgdata.parent}")

    return PostgresServer(pgdata, cleanup_mode=cleanup_mode)
