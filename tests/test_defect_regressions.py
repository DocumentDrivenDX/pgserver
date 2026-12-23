import contextlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import types
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import psutil
import pytest

import pgserver
import pgserver.postgres_server as postgres_server_mod
from pgserver.utils import DiskList, PostmasterInfo, registered_pid_is_live

from .conftest import make_traversable_tempdir


def test_psql_raises_on_sql_error(tmp_path):
    with pgserver.get_server(tmp_path / 'pgdata', cleanup_mode='delete') as server:
        assert '42' in server.psql('SELECT 42;')
        with pytest.raises(subprocess.CalledProcessError):
            server.psql('SELECT * FROM definitely_missing_table;')
        assert '42' in server.psql('SELECT 42;')


def test_psql_ignores_startup_file_with_on_error_stop_off(tmp_path, monkeypatch):
    rcfile = tmp_path / 'psqlrc'
    rcfile.write_text('\\set ON_ERROR_STOP off\n')
    monkeypatch.setenv('PSQLRC', str(rcfile))
    with pgserver.get_server(tmp_path / 'pgdata', cleanup_mode='delete') as server:
        with pytest.raises(subprocess.CalledProcessError):
            server.psql('SELECT * FROM definitely_missing_table;')


class _FakeProc:
    """Leftover postgres process whose signal delivery is asynchronous: is_running()
    stays true after kill() until wait() reaps it; never_exits models a process
    that ignores every signal."""
    def __init__(self, pid : int, cmdline : list, never_exits : bool = False):
        self.pid = pid
        self.info = {'name': 'postgres', 'cmdline': cmdline}
        self.terminated = False
        self.killed = False
        self.never_exits = never_exits
        self._alive = True

    def as_dict(self, attrs=None):
        return {'name': self.info['name'], 'pid': self.pid, 'cmdline': self.info['cmdline']}

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout):
        if self.never_exits:
            raise psutil.TimeoutExpired('postgres', timeout)
        if self.killed:
            self._alive = False

    def is_running(self):
        return self._alive


def test_pg_ctl_start_timeout_exceeds_pg_ctl_wait(tmp_path, monkeypatch):
    pgdata = tmp_path / 'pgdata'
    pgdata.mkdir()
    log = pgdata / 'log'
    log.write_text('')

    calls = {}

    def fake_pg_ctl(args, **kwargs):
        calls.update(kwargs)
        raise subprocess.TimeoutExpired('pg_ctl', kwargs.get('timeout'))

    class Dummy:
        pass

    dummy = Dummy()
    dummy.pgdata = pgdata
    dummy.log = log
    dummy.system_user = None
    dummy._postmaster_info = None
    dummy.runtime_path = tmp_path / 'runtime'

    monkeypatch.setattr(postgres_server_mod, 'pg_ctl', fake_pg_ctl)
    monkeypatch.setattr(postgres_server_mod, 'find_suitable_socket_dir',
                        lambda pgdata, runtime_path: pgdata)
    monkeypatch.setattr(postgres_server_mod, 'PostmasterInfo',
                        types.SimpleNamespace(read_from_pgdata=lambda pgdata: None))

    with pytest.raises(subprocess.TimeoutExpired):
        postgres_server_mod.PostgresServer.ensure_postgres_running(dummy)

    assert 'timeout' in calls, "pg_ctl start must carry an explicit timeout"
    timeout = calls['timeout']
    assert timeout is None or timeout >= 60, \
        f"timeout {timeout} fires before pg_ctl -w's own ~60s wait"


def test_start_error_report_survives_unreadable_log(tmp_path, monkeypatch):
    pgdata = tmp_path / 'pgdata'
    pgdata.mkdir()
    log = pgdata / 'log'
    log.symlink_to(tmp_path / 'nowhere')

    def fake_pg_ctl(args, **kwargs):
        raise subprocess.CalledProcessError(1, 'pg_ctl')

    class Dummy:
        pass

    dummy = Dummy()
    dummy.pgdata = pgdata
    dummy.log = log
    dummy.system_user = None
    dummy._postmaster_info = None
    dummy.runtime_path = tmp_path / 'runtime'

    monkeypatch.setattr(postgres_server_mod, 'pg_ctl', fake_pg_ctl)
    monkeypatch.setattr(postgres_server_mod, 'find_suitable_socket_dir',
                        lambda pgdata, runtime_path: pgdata)
    monkeypatch.setattr(postgres_server_mod, 'PostmasterInfo',
                        types.SimpleNamespace(read_from_pgdata=lambda pgdata: None))

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        postgres_server_mod.PostgresServer.ensure_postgres_running(dummy)
    assert not isinstance(excinfo.value, FileNotFoundError)


def test_leftover_cleanup_matches_exact_pgdata_only(tmp_path, monkeypatch):
    pgdata = tmp_path / 'pg-example'
    pgdata.mkdir()
    prefix_sibling = tmp_path / 'pg-example-old'

    sibling_proc = _FakeProc(4242, ['/usr/local/pgsql/bin/postgres', '-D', str(prefix_sibling)])
    exact_proc = _FakeProc(4343, ['/usr/local/pgsql/bin/postgres', '-D', str(pgdata)])

    initdb_calls = []

    def fake_initdb(args, pgdata=None, user=None):
        initdb_calls.append(pgdata)

    monkeypatch.setattr(os, 'geteuid', lambda: 501)
    monkeypatch.setattr(postgres_server_mod, 'psutil',
                        types.SimpleNamespace(process_iter=lambda attrs=None: iter([sibling_proc, exact_proc])))
    monkeypatch.setattr(postgres_server_mod, 'initdb', fake_initdb)

    class Dummy:
        pass

    dummy = Dummy()
    dummy.pgdata = pgdata
    dummy.system_user = None
    dummy.postgres_user = 'postgres'

    postgres_server_mod.PostgresServer.ensure_pgdata_inited(dummy)

    assert not sibling_proc.terminated, \
        "a server on a different directory with a prefix-similar name must not be killed"
    assert exact_proc.terminated, "a leftover server on the exact pgdata must be killed"
    assert initdb_calls == [pgdata], "initialization proceeds after the leftover sweep"


def _sweep_leftover(pgdata, proc, monkeypatch, initdb_calls):
    def fake_initdb(args, pgdata=None, user=None):
        initdb_calls.append(pgdata)

    monkeypatch.setattr(os, 'geteuid', lambda: 501)
    monkeypatch.setattr(postgres_server_mod, 'psutil',
                        types.SimpleNamespace(process_iter=lambda attrs=None: iter([proc]),
                                             TimeoutExpired=psutil.TimeoutExpired))
    monkeypatch.setattr(postgres_server_mod, 'initdb', fake_initdb)

    class Dummy:
        pass

    dummy = Dummy()
    dummy.pgdata = pgdata
    dummy.system_user = None
    dummy.postgres_user = 'postgres'

    postgres_server_mod.PostgresServer.ensure_pgdata_inited(dummy)


def test_leftover_sweep_waits_after_kill_before_initdb(tmp_path, monkeypatch):
    """SIGKILL is asynchronous: an unreaped leftover reports running until waited on,
    so the sweep must wait after kill instead of asserting it is gone."""
    pgdata = tmp_path / 'pgdata'
    pgdata.mkdir()
    leftover = _FakeProc(4444, ['/usr/local/pgsql/bin/postgres', '-D', str(pgdata)])
    initdb_calls = []

    _sweep_leftover(pgdata, leftover, monkeypatch, initdb_calls)

    assert leftover.killed, "the leftover must be killed"
    assert not leftover.is_running(), "the sweep must reap the leftover with wait after kill"
    assert initdb_calls == [pgdata], "initialization proceeds once the leftover is reaped"


def test_leftover_sweep_raises_when_leftover_never_exits(tmp_path, monkeypatch):
    """A leftover that survives kill must surface as RuntimeError naming its pid,
    never as a bare AssertionError from an unwaited liveness check."""
    pgdata = tmp_path / 'pgdata'
    pgdata.mkdir()
    leftover = _FakeProc(4545, ['/usr/local/pgsql/bin/postgres', '-D', str(pgdata)],
                         never_exits=True)
    initdb_calls = []

    with pytest.raises(RuntimeError) as excinfo:
        _sweep_leftover(pgdata, leftover, monkeypatch, initdb_calls)

    message = str(excinfo.value)
    assert '4545' in message and 'did not exit' in message, \
        f"the error must name the surviving pid, got: {message}"
    assert initdb_calls == [], "initialization must not run while a leftover survives"

@pytest.mark.parametrize('name, datadir, expected', [
    ('postgres', 'pgdata', 'running'),
    ('postgres', 'pgdata-old', 'foreign'),
    ('postgres', None, 'unknown'),
    ('python', 'pgdata', 'foreign'),
])
def test_postmaster_identity_with_unreadable_cwd(tmp_path, monkeypatch, name, datadir, expected):
    def cwd():
        raise psutil.AccessDenied()

    cmdline = ['postgres'] + (['-D', str(tmp_path / datadir)] if datadir else [])
    process = types.SimpleNamespace(name=lambda: name, cwd=cwd, cmdline=lambda: cmdline)
    monkeypatch.setattr(psutil, 'Process', lambda pid: process)

    lines = ['4242', str(tmp_path / 'pgdata'), '0', '5432', str(tmp_path), '', '', 'ready']
    assert PostmasterInfo(lines).identity == expected



def _nobody_username():
    try:
        import pwd
    except ImportError:
        return None
    try:
        pwd.getpwnam('nobody')
        return 'nobody'
    except KeyError:
        return None


@pytest.mark.skipif(platform.system() == 'Windows', reason='POSIX permissions only')
def test_root_startup_refuses_unreachable_pgdata_without_chmod_ancestors(monkeypatch):
    nobody = _nobody_username()
    if nobody is None:
        pytest.skip("This test assumes a 'nobody' system user exists.")

    base = Path(tempfile.mkdtemp(prefix='pgserver_regression_', dir='/tmp'))
    try:
        os.chmod(base, 0o711)
        private_root = base / 'private_root'
        private_root.mkdir()
        os.chmod(private_root, 0o700)
        pgdata = private_root / 'pgdata'
        pgdata.mkdir()
        (pgdata / 'PG_VERSION').write_text('18\n')

        chmod_calls = []

        def _record_chmod(self: Path, mode: int, **kwargs):
            chmod_calls.append((self, mode))

        chown_calls = []
        monkeypatch.setattr(Path, 'chmod', _record_chmod)
        monkeypatch.setattr(os, 'chown', lambda *args, **kwargs: chown_calls.append(args))
        monkeypatch.setattr(os, 'geteuid', lambda: 0)

        import pgserver.utils as utils_mod
        def _fake_test_x(argv, **kwargs):
            reachable = bool(Path(argv[-1]).stat().st_mode & stat.S_IXOTH)
            return types.SimpleNamespace(returncode=0 if reachable else 1)
        monkeypatch.setattr(utils_mod, 'subprocess', types.SimpleNamespace(run=_fake_test_x))

        dummy = types.SimpleNamespace(pgdata=pgdata, system_user=nobody,
                                      postgres_user='postgres')
        with pytest.raises(PermissionError) as excinfo:
            postgres_server_mod.PostgresServer.ensure_pgdata_inited(dummy)

        message = str(excinfo.value)
        assert str(private_root) in message, \
            f"the refusal must name the directory that blocks access, got: {message}"
        assert chmod_calls == [], \
            f"refusing must not chmod any directory, got: {chmod_calls}"
        assert chown_calls == [], "refusal happens before any ownership change"

        from pgserver.utils import ensure_user_can_traverse
        os.chmod(private_root, 0o711)
        ensure_user_can_traverse(pgdata, nobody)
        assert oct(private_root.stat().st_mode & 0o777) == '0o711', \
            "a passing check must leave the directory untouched"
        assert chmod_calls == [], "the traversal check must not chmod anything"
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.mark.skipif(platform.system() == 'Windows',
                    reason='Long-path unix domain sockets are a POSIX concern.')
def test_long_path_socket_directory_and_socket_are_private():
    long_name = '_'.join(['long'] + ['1234567890'] * 12)
    assert len(long_name) > 120

    runtime_path = Path(tempfile.mkdtemp(prefix='pgserver_runtime_', dir='/tmp'))
    pgdata = Path(tempfile.mkdtemp(prefix=long_name, dir='/tmp'))
    try:
        socket_dir = pgserver.utils.find_suitable_socket_dir(pgdata, runtime_path)
        assert socket_dir != pgdata, "a long pgdata path should fall back to runtime_path"
        mode = socket_dir.stat().st_mode
        assert not mode & 0o077, \
            f"fallback socket directory must be private to its owner, got {oct(mode)}"
    finally:
        shutil.rmtree(pgdata, ignore_errors=True)
        shutil.rmtree(runtime_path, ignore_errors=True)

    pid = None
    socket_dir = None
    tmpdir = make_traversable_tempdir(prefix='_'.join(['longsocket'] + ['1234567890'] * 12))
    try:
        with pgserver.get_server(tmpdir, cleanup_mode='stop') as pg:
            pid = pg.get_pid()
            info = pgserver.utils.PostmasterInfo.read_from_pgdata(pg.pgdata)
            assert info is not None and info.socket_dir is not None
            assert str(tmpdir) not in str(info.socket_dir), \
                "expected the runtime fallback directory for a long pgdata path"
            socket_dir = info.socket_dir
            dmode = socket_dir.stat().st_mode
            assert not dmode & 0o077, \
                f"socket directory must be private to its owner, got {oct(dmode)}"
            socket_file = info.socket_path
            assert socket_file is not None and socket_file.is_socket()
            smode = socket_file.stat().st_mode
            assert not smode & 0o077, \
                f"server socket must be private to its owner, got {oct(smode)}"
    finally:
        if pid is not None:
            try:
                proc = psutil.Process(pid)
            except psutil.NoSuchProcess:
                proc = None
            if proc is not None and proc.is_running():
                proc.terminate()
                try:
                    proc.wait(3)
                except psutil.TimeoutExpired:
                    pass
                if proc.is_running():
                    proc.kill()
        shutil.rmtree(tmpdir, ignore_errors=True)
        if socket_dir is not None:
            shutil.rmtree(socket_dir, ignore_errors=True)


@pytest.mark.skipif(platform.system() == 'Windows',
                    reason='Root startup behaviour is POSIX-only.')
def test_root_long_path_socket_falls_back_to_private_temp_dir(tmp_path, monkeypatch):
    import pwd

    runtime_parent = tmp_path / 'runtime_parent'
    runtime_parent.mkdir()
    os.chmod(runtime_parent, 0o700)
    candidate = runtime_parent / 'abcdef1234'
    candidate.mkdir()
    os.chmod(candidate, 0o700)

    real_ids = (os.getuid(), os.getgid())
    stub_entry = types.SimpleNamespace(pw_uid=real_ids[0], pw_gid=real_ids[1])
    monkeypatch.setattr(pwd, 'getpwnam', lambda name: stub_entry)

    chown_calls = []
    monkeypatch.setattr(os, 'chown', lambda *args, **kwargs: chown_calls.append(args))

    monkeypatch.setattr(postgres_server_mod, 'user_can_traverse',
                        lambda directory, username: not str(directory).startswith(str(runtime_parent)))

    import pgserver.utils as utils_mod
    monkeypatch.setattr(utils_mod, 'ensure_user_exists', lambda name: stub_entry)

    result = postgres_server_mod.resolve_root_socket_dir(candidate, 'pgserver')
    try:
        assert result.parent == Path('/tmp'), \
            f"fallback must live under /tmp, got {result}"
        assert result.name.startswith('pgserver_socket_')
        assert oct(result.stat().st_mode & 0o777) == '0o700', \
            "fallback socket directory must be private to its owner"
        assert any(call[0] == candidate for call in chown_calls), \
            "the candidate directory is handed to the server user"
        assert oct(runtime_parent.stat().st_mode & 0o777) == '0o700', \
            "a blocking parent must never be widened"
        assert oct(candidate.stat().st_mode & 0o777) == '0o700', \
            "the candidate directory itself is left as chosen"

        reachable = tmp_path / 'reachable_socket_dir'
        reachable.mkdir()
        assert postgres_server_mod.resolve_root_socket_dir(reachable, 'pgserver') == reachable
    finally:
        shutil.rmtree(result, ignore_errors=True)


@pytest.mark.skipif(platform.system() == 'Windows', reason='Unix sockets are POSIX-only.')
def test_private_socket_dir_removed_after_stop_and_failed_start(tmp_path, monkeypatch):
    made = []

    def private_dir(pgdata, runtime_path):
        made.append(Path(tempfile.mkdtemp(prefix='pgserver_socket_', dir='/tmp')))
        return made[-1]

    monkeypatch.setattr(postgres_server_mod, 'find_suitable_socket_dir', private_dir)
    with pgserver.get_server(tmp_path / 'pgdata', cleanup_mode='stop'):
        assert made[-1].exists()
    assert not made[-1].exists()

    def failing_pg_ctl(args, **kwargs):
        raise subprocess.CalledProcessError(1, 'pg_ctl')

    monkeypatch.setattr(postgres_server_mod, 'pg_ctl', failing_pg_ctl)
    with pytest.raises(subprocess.CalledProcessError):
        pgserver.get_server(tmp_path / 'pgdata')
    assert len(made) == 2 and not made[-1].exists()


def test_unix_socket_uri_includes_port(tmp_path):
    lines = ['99999999', str(tmp_path / 'pgdata'), '0', '5433', str(tmp_path / 'sock'), '', '', 'ready']
    info = PostmasterInfo(lines)
    uri = info.get_uri(database='testdb')
    assert uri == f"postgresql://postgres:@/testdb?host={quote(str(tmp_path / 'sock'), safe='/')}&port=5433"

    tcp_lines = ['99999999', str(tmp_path / 'pgdata'), '0', '5433', '', 'localhost', '', 'ready']
    tcp_info = PostmasterInfo(tcp_lines)
    assert tcp_info.get_uri(database='testdb') == 'postgresql://postgres:@localhost:5433/testdb'


def test_get_uri_percent_encodes_database_name(tmp_path):
    name = 'a b?c%41'

    lines = ['99999999', str(tmp_path / 'pgdata'), '0', '5433', str(tmp_path / 'sock'), '', '', 'ready']
    info = PostmasterInfo(lines)
    uri = info.get_uri(database=name)
    assert 'a%20b%3Fc%2541' in uri
    parsed = urlparse(uri)
    assert unquote(parsed.path.lstrip('/')) == name

    tcp_lines = ['99999999', str(tmp_path / 'pgdata'), '0', '5433', '', 'localhost', '', 'ready']
    tcp_info = PostmasterInfo(tcp_lines)
    tcp_uri = tcp_info.get_uri(database=name)
    assert 'a%20b%3Fc%2541' in tcp_uri
    assert urlparse(tcp_uri).path == '/a%20b%3Fc%2541'


def test_pgvector_make_target_skips_up_to_date_build(tmp_path):
    if platform.system() == 'Windows' or shutil.which('make') is None:
        pytest.skip('this test drives GNU make, which is not available here')
    repo_root = Path(__file__).resolve().parents[1]
    makefile_text = (repo_root / 'pgbuild' / 'Makefile').read_text()
    tag = re.search(r'^PGVECTOR_TAG\s*\?=\s*(\S+)', makefile_text, re.M).group(1)
    version = re.search(r'^POSTGRES_VERSION\s*\?=\s*(\S+)', makefile_text, re.M).group(1)

    build_dir = tmp_path / 'pgbuild'
    install_prefix = tmp_path / 'src' / 'pgserver' / 'pginstall'
    build_dir.mkdir()
    shutil.copy(repo_root / 'pgbuild' / 'Makefile', build_dir / 'Makefile')
    suffix = '.dylib' if platform.system() == 'Darwin' else '.so'
    stamps = [
        build_dir / f'postgresql-{version}.tar.gz',
        build_dir / f'pgvector-{tag}.tar.gz',
        build_dir / f'pgvector-{tag}' / 'Makefile',
        build_dir / f'postgresql-{version}' / 'configure',
        build_dir / f'postgresql-{version}' / 'config.status',
        build_dir / f'postgresql-{version}' / 'src' / 'bin' / 'initdb' / 'initdb',
        install_prefix / 'bin' / 'postgres',
        install_prefix / 'lib' / 'postgresql' / f'vector{suffix}',
    ]
    for stamp in stamps:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()

    result = subprocess.run(
        ['make', 'MAKE=echo', 'pgvector'], cwd=build_dir, capture_output=True, text=True,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert 'OPTFLAGS' not in output
    assert 'PG_CONFIG' not in output


class _StubProcess:
    def __init__(self, pid : int, *, zombie : bool = False, exits_on_kill : bool = False,
                 kill_error : Exception = None):
        self.pid = pid
        self.zombie = zombie
        self.exits_on_kill = exits_on_kill
        self.kill_error = kill_error
        self.kill_calls = 0
    def is_running(self) -> bool:
        return True
    def status(self) -> str:
        return psutil.STATUS_ZOMBIE if self.zombie else 'running'
    def terminate(self):
        pass
    def wait(self, timeout):
        raise psutil.TimeoutExpired('postgres', timeout)
    def kill(self):
        self.kill_calls += 1
        if self.kill_error is not None:
            raise self.kill_error
    def has_exited(self) -> bool:
        return self.exits_on_kill and self.kill_error is None


SCENARIOS = {
    'survivors_never_exit': dict(zombie=False, exits_on_kill=False, kill_error=None),
    'survivors_exited_after_kill': dict(zombie=False, exits_on_kill=True, kill_error=None),
    'zombie_survivor_does_not_block': dict(zombie=True, exits_on_kill=False, kill_error=None),
    'kill_access_denied': dict(zombie=False, exits_on_kill=False,
                               kill_error=psutil.AccessDenied(pid=4242, name='postgres')),
}


@pytest.mark.parametrize('scenario', sorted(SCENARIOS))
def test_delete_cleanup_pgdata_removal_tracks_live_processes(tmp_path, monkeypatch, caplog, scenario):
    expect_deleted = scenario in ('survivors_exited_after_kill', 'zombie_survivor_does_not_block')

    pgdata = tmp_path / 'pgdata'
    pgdata.mkdir()

    removed = []
    options = SCENARIOS[scenario]
    postmaster = _StubProcess(4242, **options)
    backend = _StubProcess(4343, **options)
    postmaster.children = lambda recursive=True: [backend]

    def fake_pg_ctl(args, **kwargs):
        raise subprocess.CalledProcessError(1, args)

    wait_calls = []
    def fake_wait_procs(procs, timeout=None):
        wait_calls.append([p.pid for p in procs])
        if len(wait_calls) == 1:
            return [], list(procs)
        return [], [p for p in procs if not p.has_exited()]

    monkeypatch.setattr(postgres_server_mod, 'pg_ctl', fake_pg_ctl)
    monkeypatch.setattr(postgres_server_mod.psutil, 'wait_procs', fake_wait_procs)
    monkeypatch.setattr(shutil, 'rmtree', lambda path, *args, **kwargs: removed.append(path))

    class Dummy:
        pass

    dummy = Dummy()
    dummy.pgdata = pgdata
    dummy.system_user = None
    dummy.cleanup_mode = 'delete'
    dummy._closed = False
    dummy._owner_pid = os.getpid()
    dummy._handle_key = (pgdata, os.getpid())
    dummy._thread_lock = threading.Lock()
    dummy._lock = contextlib.nullcontext()
    dummy._handles = {dummy._handle_key: [dummy]}
    dummy.global_process_id_list = types.SimpleNamespace(
        get=lambda: [os.getpid()], put=lambda pids: None)
    dummy._postmaster_info = types.SimpleNamespace(process=postmaster, socket_dir=None)

    postgres_server_mod.PostgresServer._cleanup(dummy)

    assert postmaster.kill_calls >= 1
    assert backend.kill_calls >= 1

    if expect_deleted:
        assert removed == [str(pgdata)], \
            f'deletion must proceed once no live process remains: {removed}'
        assert not any('did not exit' in record.message for record in caplog.records)
    else:
        assert not removed, \
            f'PGDATA was deleted while a postgres process was still alive: {removed}'
        assert pgdata.exists()
        assert any('did not exit' in record.message for record in caplog.records), \
            'cleanup must warn when it keeps PGDATA because processes survived'


def test_last_handle_cleans_up_when_registered_pid_create_time_is_stale(tmp_path, monkeypatch):
    if platform.system() == 'Windows':
        pytest.skip('this test owns a real child process and relies on POSIX pid semantics')

    pgdata = tmp_path / 'pgdata'
    pgdata.mkdir()

    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    pids_file = [
        [os.getpid(), psutil.Process().create_time()],
        [child.pid, 1.0],
    ]

    postmaster = _StubProcess(4242)
    postmaster.children = lambda recursive=True: []

    stopped = []
    def fake_pg_ctl(args, **kwargs):
        stopped.append(args)

    removed = []
    monkeypatch.setattr(postgres_server_mod, 'pg_ctl', fake_pg_ctl)
    monkeypatch.setattr(postgres_server_mod.psutil, 'wait_procs', lambda procs, timeout=None: ([], []))
    monkeypatch.setattr(shutil, 'rmtree', lambda path, *args, **kwargs: removed.append(path))

    class Dummy:
        pass

    dummy = Dummy()
    dummy.pgdata = pgdata
    dummy.system_user = None
    dummy.cleanup_mode = 'delete'
    dummy._closed = False
    dummy._owner_pid = os.getpid()
    dummy._handle_key = (pgdata, os.getpid())
    dummy._thread_lock = threading.Lock()
    dummy._lock = contextlib.nullcontext()
    dummy._handles = {dummy._handle_key: [dummy]}
    dummy.global_process_id_list = types.SimpleNamespace(
        get=lambda: pids_file, put=lambda pids: None)
    dummy._postmaster_info = types.SimpleNamespace(process=postmaster, socket_dir=None)

    try:
        postgres_server_mod.PostgresServer._cleanup(dummy)
    finally:
        child.kill()
        child.wait()

    assert any('stop' in args for args in stopped), \
        f'a reused pid with a stale create_time must not block stopping the server: {stopped}'
    assert removed == [str(pgdata)], \
        f'a reused pid with a stale create_time must not keep PGDATA: {removed}'


def test_missing_user_on_macos_raises_instead_of_calling_useradd(monkeypatch):
    import pwd
    import pgserver.utils as utils_mod

    def no_such_user(name):
        raise KeyError(name)

    monkeypatch.setattr(pwd, 'getpwnam', no_such_user)
    monkeypatch.setattr(utils_mod.platform, 'system', lambda: 'Darwin')

    def forbid_subprocess(*args, **kwargs):
        raise AssertionError(f"must not attempt to create users on macOS: {args}")

    monkeypatch.setattr(utils_mod.subprocess, 'run', forbid_subprocess)

    with pytest.raises(RuntimeError) as excinfo:
        utils_mod.ensure_user_exists('pgserver_absent_user_fixture')

    message = str(excinfo.value)
    assert 'pgserver_absent_user_fixture' in message
    assert 'create' in message.lower()


def test_postgres_bin_path_is_exported_from_package():
    import pgserver._commands as commands_mod

    assert hasattr(pgserver, 'POSTGRES_BIN_PATH')
    assert pgserver.POSTGRES_BIN_PATH == commands_mod.POSTGRES_BIN_PATH


def _run_handle(pgdata, mode, statement=None):
    code = (
        "import sys, pgserver\n"
        "mode = None if sys.argv[2] == 'None' else sys.argv[2]\n"
        "with pgserver.get_server(sys.argv[1], cleanup_mode=mode) as s:\n"
        "    if len(sys.argv) > 3:\n"
        "        s.psql(sys.argv[3])\n"
    )
    args = [sys.executable, '-c', code, str(pgdata), str(mode)]
    if statement:
        args.append(statement)
    subprocess.run(args, check=True)


def _force_remove(pgdata):
    if (pgdata / 'PG_VERSION').exists():
        subprocess.run([str(postgres_server_mod.POSTGRES_BIN_PATH / 'pg_ctl'), '-w', '-m', 'immediate',
                        'stop', '-D', str(pgdata)], check=False)
    shutil.rmtree(pgdata, ignore_errors=True)


def test_delete_after_none_in_another_process_keeps_data():
    pgdata = make_traversable_tempdir(prefix='cleanup_floor_') / 'pgdata'
    try:
        _run_handle(pgdata, None, 'CREATE TABLE kept (id int); INSERT INTO kept VALUES (7);')
        _run_handle(pgdata, 'delete')
        assert pgdata.exists()
        with pgserver.get_server(pgdata, cleanup_mode=None) as server:
            assert '7' in server.psql('SELECT id FROM kept;')
    finally:
        _force_remove(pgdata)


def test_delete_only_processes_still_remove_pgdata():
    pgdata = make_traversable_tempdir(prefix='cleanup_floor_') / 'pgdata'
    try:
        _run_handle(pgdata, 'delete', 'CREATE TABLE t (id int);')
        _run_handle(pgdata, 'delete')
        assert not pgdata.exists()
    finally:
        _force_remove(pgdata)


def test_malformed_cleanup_mode_file_keeps_data():
    pgdata = make_traversable_tempdir(prefix='cleanup_floor_') / 'pgdata'
    try:
        _run_handle(pgdata, 'stop', 'CREATE TABLE kept (id int);')
        (pgdata / '.cleanup_mode').write_text('garbage')
        _run_handle(pgdata, 'delete')
        assert pgdata.exists()
    finally:
        _force_remove(pgdata)


def test_registered_handle_with_shifted_create_time_counts_live():
    """psutil create_time() re-reads boot_time() each call, so a system clock step
    shifts it for a live process; a small shift must not mark the handle dead."""
    current = psutil.Process().create_time()
    assert registered_pid_is_live([os.getpid(), current - 5]) is True
    assert registered_pid_is_live([os.getpid(), current + 5]) is True
    assert registered_pid_is_live([os.getpid(), current - 61]) is False


@pytest.mark.parametrize('entry', [
    [5],
    [],
    ['a', 'b'],
    [os.getpid(), 'not-a-number'],
    [os.getpid(), None],
    {'pid': os.getpid()},
])
def test_malformed_handle_entry_counts_dead_without_raising(entry):
    assert registered_pid_is_live(entry) is False


def test_bare_int_handle_entry_counts_dead():
    assert registered_pid_is_live(os.getpid()) is False


def test_registered_handle_access_denied_counts_live(monkeypatch):
    current = psutil.Process().create_time()

    def denied(pid):
        raise psutil.AccessDenied(pid=pid)

    monkeypatch.setattr(postgres_server_mod.psutil, 'Process', denied)
    assert registered_pid_is_live([os.getpid(), current]) is True


def test_get_and_add_refreshes_stale_entry_for_current_pid(tmp_path):
    path = tmp_path / 'handle_pids.json'
    stale = psutil.Process().create_time() - 120
    path.write_text(json.dumps([[os.getpid(), stale]]))
    disk_list = DiskList(path)
    disk_list.get_and_add(os.getpid())

    entries = json.loads(path.read_text())
    assert len(entries) == 1 and isinstance(entries[0], list) and len(entries[0]) == 2
    assert entries[0][0] == os.getpid()
    assert abs(entries[0][1] - psutil.Process().create_time()) < 5, \
        f'a stale create_time for the current pid must be refreshed, got {entries}'


def test_get_and_add_refreshes_bare_int_entry_for_current_pid(tmp_path):
    path = tmp_path / 'handle_pids.json'
    path.write_text(json.dumps([os.getpid()]))
    disk_list = DiskList(path)
    disk_list.get_and_add(os.getpid())

    entries = json.loads(path.read_text())
    assert len(entries) == 1 and isinstance(entries[0], list) and len(entries[0]) == 2
    assert entries[0][0] == os.getpid()
    assert abs(entries[0][1] - psutil.Process().create_time()) < 5


def test_get_and_add_leaves_matching_entry_untouched(tmp_path):
    path = tmp_path / 'handle_pids.json'
    original = [[os.getpid(), psutil.Process().create_time()]]
    path.write_text(json.dumps(original))
    disk_list = DiskList(path)
    disk_list.get_and_add(os.getpid())

    assert json.loads(path.read_text()) == original
