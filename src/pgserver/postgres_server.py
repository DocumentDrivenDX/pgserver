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
from .utils import find_suitable_port, find_suitable_socket_dir, DiskList, PostmasterInfo, process_is_running, remove_private_socket_dir

if platform.system() != 'Windows':
    from .utils import (ensure_user_exists, ensure_folder_permissions, ensure_user_can_traverse,
                        user_can_traverse, make_private_socket_dir)

_logger = logging.getLogger('pgserver')


def _log_text(log : Path) -> str:
    """Return the server log contents, or a note describing why it is unreadable."""
    try:
        return log.read_text(errors="replace")
    except OSError as e:
        return f"<log unreadable: {e}>"

if platform.system() != 'Windows':
    def resolve_root_socket_dir(socket_dir : Path, username : str) -> Path:
        """ Make the fallback socket directory usable for a server started as root:
            hand it to `username` and verify that user can reach it. When an ancestor
            directory blocks the user (e.g. the 0700 /run/user/0 runtime parent), return
            a fresh private directory under /tmp instead of
            refusing or widening anything. Requires root.
        """
        import pwd

        pw_entry = pwd.getpwnam(username)
        os.chown(socket_dir, pw_entry.pw_uid, pw_entry.pw_gid)
        if not user_can_traverse(socket_dir, username):
            _logger.info(f"Socket directory {socket_dir} is unreachable for user '{username}'; "
                         f"using a fresh private directory under /tmp.")
            return make_private_socket_dir(username)
        return socket_dir


class PostgresServer:
    """ Provides a common interface for interacting with a server.
    """
    import platformdirs
    import fasteners

    _handles: dict[tuple[Path, int], list['PostgresServer']] = {}
    _thread_lock = threading.Lock()

    # NB home does not always support locking, eg NFS or LUSTRE (eg some clusters)
    # so, use user_runtime_path instead, which seems to be in a local filesystem
    runtime_path : Path = platformdirs.user_runtime_path('python_PostgresServer')
    lock_path = platformdirs.user_runtime_path('python_PostgresServer') / '.lockfile'
    _lock  = fasteners.InterProcessLock(lock_path)

    def __init__(self, pgdata : Path, *, cleanup_mode : Optional[str] = 'stop'):
        """ Initializes the postgresql server instance.
            Use get_server() to acquire a handle.
        """
        self.pgdata = pgdata.expanduser().resolve()
        self.log = self.pgdata / 'log'

        # postgres user name, NB not the same as system user name
        self.system_user = None

        # note os.geteuid() is not available on windows, so must go after
        if platform.system() != 'Windows' and os.geteuid() == 0:
            # running as root
            # need a different system user to run as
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

        with self._thread_lock, self._lock:
            handles = self._handles.get(self._handle_key)
            if handles:
                self.cleanup_mode = handles[0].cleanup_mode
                self._postmaster_info = handles[0]._postmaster_info
                handles.append(self)
            else:
                assert cleanup_mode in [None, 'stop', 'delete']
                self.pgdata.mkdir(exist_ok=True)
                self.ensure_pgdata_inited()
                self.ensure_postgres_running()
                self.global_process_id_list.get_and_add(self._owner_pid)
                self._handles[self._handle_key] = [self]
            atexit.register(self._cleanup)

    def get_postmaster_info(self) -> PostmasterInfo:
        assert self._postmaster_info is not None
        return self._postmaster_info

    def get_pid(self) -> Optional[int]:
        """ Returns the pid of the postgresql server process.
            (First line of postmaster.pid file).
            If the server is not running, returns None.
        """
        return self.get_postmaster_info().pid

    def get_uri(self, database : Optional[str] = None) -> str:
        """ Returns a connection string for the postgresql server.
        """
        return self.get_postmaster_info().get_uri(database=database)

    def ensure_pgdata_inited(self) -> None:
        """ Initializes the pgdata directory if it is not already initialized.
        """
        if platform.system() != 'Windows' and os.geteuid() == 0:
            import pwd
            import stat
            assert self.system_user is not None
            # Never widen the permissions of ancestor directories: if the server's
            # system user cannot already reach these locations, refuse with an error
            # naming the directory that blocks access.
            ensure_user_can_traverse(self.pgdata, self.system_user)
            ensure_user_can_traverse(POSTGRES_BIN_PATH, self.system_user)

            read_perm = stat.S_IRGRP | stat.S_IROTH
            execute_perm = stat.S_IXGRP | stat.S_IXOTH
            # for envs like cibuildwheel docker, where the user is has no permission otherwise
            ensure_folder_permissions(POSTGRES_BIN_PATH, execute_perm | read_perm)
            ensure_folder_permissions(POSTGRES_BIN_PATH.parent / 'lib', read_perm)


            os.chown(self.pgdata, pwd.getpwnam(self.system_user).pw_uid,
                        pwd.getpwnam(self.system_user).pw_gid)

        if not (self.pgdata / 'PG_VERSION').exists(): # making a new PGDATA
            # First ensure there are no left-over servers on a previous version of the same pgdata path,
            # which does happen on Mac/Linux if the previous pgdata was deleted without stopping the server process
            # (the old server continues running for some time, sometimes indefinitely)
            #
            # It is likely the old server could also corrupt the data beyond the socket file, so it is best to kill it.
            # This must be done before initdb to ensure no race conditions with the old server.
            #
            # Since we do not know PID information of the old server, we stop all servers with the same pgdata path.
            # way to test this: python -c 'import pixeltable as pxt; pxt.Client()'; rm -rf ~/.pixeltable/; python -c 'import pixeltable as pxt; pxt.Client()'
            _logger.info(f'no PG_VERSION file found within {self.pgdata}. Initializing pgdata')
            for proc in psutil.process_iter(attrs=['name', 'cmdline']):
                if proc.info['name'] == 'postgres':
                    if proc.info['cmdline'] is not None and str(self.pgdata) in proc.info['cmdline']:
                        _logger.info(f"Found a running postgres server with same pgdata: {proc.as_dict(attrs=['name', 'pid', 'cmdline'])=}.\
                                            Assuming it is a leftover from a previous run on a different version of the same pgdata path, killing it.")
                        proc.terminate()
                        try:
                            proc.wait(2) # wait at most a second
                        except psutil.TimeoutExpired:
                            pass
                        if proc.is_running():
                            proc.kill()
                        assert not proc.is_running()

            initdb(['--auth=trust', '--auth-local=trust', '--encoding=utf8', '-U', self.postgres_user], pgdata=self.pgdata,
                    user=self.system_user)
        else:
            _logger.info('PG_VERSION file found, skipping initdb')

    def ensure_postgres_running(self) -> None:
        """ pre condition: pgdata is initialized, being run with lock.
            post condition: self._postmaster_info is set.
        """

        postmaster_info = PostmasterInfo.read_from_pgdata(self.pgdata)
        if postmaster_info is not None and postmaster_info.identity == 'running':
            _logger.info(f"a postgres server is already running: {postmaster_info=} {postmaster_info.process=}")
            self._postmaster_info = postmaster_info
        else:
            if postmaster_info is None:
                _logger.info(f"no postmaster.pid file found in {self.pgdata}")
            elif postmaster_info.identity == 'unknown':
                # The live process behind the pid could not be identified (eg AccessDenied):
                # keep the file and let postgres itself handle the lock file.
                _logger.warning(f"found a postmaster.pid file whose process identity is unknown: {postmaster_info=}. Keeping the file.")
            else:
                # The pid is dead ('dead') or provably belongs to an unrelated process ('foreign'),
                # so removing the file cannot affect any real server of this cluster, and pg_ctl
                # start would otherwise fail with "lock file postmaster.pid already exists".
                _logger.warning(f"postmaster.pid is stale ({postmaster_info=}). Removing it.")
                (self.pgdata / 'postmaster.pid').unlink(missing_ok=True)

            if platform.system() != 'Windows':
                # use sockets to avoid any future conflict with port numbers
                socket_dir = find_suitable_socket_dir(self.pgdata, self.runtime_path)

                if self.system_user is not None and socket_dir != self.pgdata:
                    # The fallback socket directory holds the trust-authenticated server
                    # socket: hand it to the server's system user (it is created with mode
                    # 0700), and move the socket into a fresh private directory under the
                    # /tmp when an ancestor directory blocks that user,
                    # rather than widening any parent directory.
                    socket_dir = resolve_root_socket_dir(socket_dir, self.system_user)

                pg_ctl_args = ['-w',  # wait for server to start
                        '-o', '-h ""',  # no listening on any IP addresses (forwarded to postgres exec) see man postgres for -hj
                        '-o',  '-k ' + shlex.quote(str(socket_dir)), # socket option (forwarded to postgres exec) see man postgres for -k
                        '-o', '-c unix_socket_permissions=0700', # keep the trust socket private to its owner
                        '-l', str(self.log), # log location: set to pgdata dir also
                        'start' # action
                ]
            else: # Windows,
                socket_dir = None
                # socket.AF_UNIX is undefined when running on Windows, so default to a port
                host = "127.0.0.1"
                port = find_suitable_port(host)
                pg_ctl_args = ['-w',  # wait for server to start
                        '-o', f'-h "{host}"',
                        '-o', f'-p {port}',
                        '-l', str(self.log), # log location: set to pgdata dir also
                        'start' # action
                ]

            try:
                _logger.info(f"running pg_ctl... {pg_ctl_args=}")
                # NB pg_ctl -w itself waits up to ~60s for the server to start, so the
                # outer timeout must exceed that or a slow start raises prematurely.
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
                # in Windows, when there is a postmaster.pid,  init_ctl seems to return
                # but the file is not immediately updated, here we wait until the file shows
                # a new running server. see test_stale_postmaster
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

            registered_pids = self.global_process_id_list.get()
            pids = [pid for pid in registered_pids
                    if pid != self._owner_pid and process_is_running(pid)]
            if registered_pids:
                self.global_process_id_list.put(pids)
            del self._handles[self._handle_key]
            self._closed = True
            _logger.info(f"exiting {os.getpid()} remaining {pids=}")
            if pids or self._owner_pid not in registered_pids:
                return

            _logger.info(f"cleaning last handle for server: {self.pgdata}")
            if self.cleanup_mode is None: # done
                return

            assert self.cleanup_mode in ['stop', 'delete']
            deleting = self.cleanup_mode == 'delete'
            stuck : list[psutil.Process] = []
            if self._postmaster_info is not None:
                process = self._postmaster_info.process
                if process.is_running():
                    # Capture the postmaster's children now (delete mode only): once the
                    # postmaster exits, they are reparented and no longer reachable through it.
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
                        pass # somehow the server is already stopped.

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
                        # PGDATA must not be deleted underneath a live postgres process: wait
                        # for the postmaster and the captured children, force-kill any survivors,
                        # and keep the directory if anything is still running afterwards.
                        _, alive = psutil.wait_procs(procs, timeout=5)
                        for proc in alive:
                            try:
                                proc.kill()
                            except (psutil.NoSuchProcess, psutil.AccessDenied):
                                pass
                        _, alive = psutil.wait_procs(alive, timeout=3)
                        for proc in alive:
                            try:
                                # A zombie has exited (it only awaits reaping by its parent),
                                # so it cannot be writing to PGDATA. A process whose state
                                # cannot be read counts as a survivor.
                                if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                                    stuck.append(proc)
                            except psutil.NoSuchProcess:
                                pass
                            except psutil.AccessDenied:
                                stuck.append(proc)

                remove_private_socket_dir(self._postmaster_info.socket_dir)

            if self.cleanup_mode == 'stop':
                return

            assert self.cleanup_mode == 'delete'
            if stuck:
                _logger.warning(f"PostgreSQL processes {sorted(p.pid for p in stuck)} did not exit; "
                                f"keeping {self.pgdata} instead of deleting it under a running process.")
                return
            shutil.rmtree(str(self.pgdata))

    def psql(self, command : str) -> str:
        """ Runs a psql command on this server. The command is passed to psql via stdin.
            Runs with -X and ON_ERROR_STOP so that no user startup file (psqlrc) can
            re-enable error swallowing: a failed statement raises
            subprocess.CalledProcessError instead of returning with the error only on stderr.
        """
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
        """ Releases this handle. The last handle applies the cleanup mode.
        """
        self._cleanup()
        atexit.unregister(self._cleanup)


def get_server(pgdata : Union[Path,str] , cleanup_mode : Optional[str] = 'stop' ) -> PostgresServer:
    """ Returns handle to postgresql server instance for the given pgdata directory.
    Args:
        pgdata: pddata directory. If the pgdata directory does not exist, it will be created, but its
        parent must exists and be a valid directory.
        cleanup_mode: If 'stop', the server will be stopped when the last handle is closed (default)
                        If 'delete', the server will be stopped and the pgdata directory will be deleted.
                        If None, the server will not be stopped or deleted.
                        The first handle in a process sets the mode for overlapping handles.

        To create a temporary server, use mkdtemp() to create a temporary directory and pass it as pg_data,
        and set cleanup_mode to 'delete'.
    """
    if isinstance(pgdata, str):
        pgdata = Path(pgdata)
    pgdata = pgdata.expanduser().resolve()

    if not pgdata.parent.exists():
        raise FileNotFoundError(f"Parent directory of pgdata does not exist: {pgdata.parent}")

    return PostgresServer(pgdata, cleanup_mode=cleanup_mode)
