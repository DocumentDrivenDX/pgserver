"""Regression tests for eleven PostgresServer defects (see CHANGELOG):

1. psql() must raise on a failing SQL statement instead of succeeding silently, even when
   a user startup file (psqlrc) turns ON_ERROR_STOP off.
2. The pg_ctl start subprocess timeout must not fire before pg_ctl -w's own
   ~60 second startup wait, so a slow start does not raise early.
3. Leftover-server cleanup must match the exact data directory, never a
    different directory whose name merely starts with the same string
    (e.g. /tmp/pg-example vs /tmp/pg-example-old).
4. Root startup must never widen the permissions of ancestor directories: when the
    server's system user cannot reach the data directory, startup refuses with an
    error naming the directory that blocks access instead of chmod'ing parents.
5. The long-path fallback socket directory and the trust-authenticated server socket
    must be private to their owner (no group/other access).
6. Root startup with an unreachable runtime socket directory must fall back to a fresh
    private directory under the system temp directory instead of refusing or widening
    any parent directory.
7. The unix-socket connection URI must carry the server's port, so clients reach this
    server's socket (.s.PGSQL.<port>) even when the server does not run on the default port.
8. Delete cleanup must not remove PGDATA while postgres processes are still alive after a
    failed stop; it keeps the directory and warns instead.
9. On macOS a missing root-startup system user must raise a clear error telling the
   operator to create it, instead of failing with FileNotFoundError from `useradd`.
10. The pgvector make target must point at the extension module where pgvector actually
    installs it (lib/postgresql/vector with the platform suffix), so an up-to-date build
    is not rebuilt on every make.
11. A failed server start must report the original pg_ctl error even when the server log
    cannot be read (missing, unreadable, or not UTF-8); the log text becomes a note instead
    of raising a second exception over the startup failure.
"""
import contextlib
import os
import platform
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import types
from pathlib import Path
from urllib.parse import quote

import psutil
import pytest

import pgserver
import pgserver.postgres_server as postgres_server_mod
from pgserver.utils import PostmasterInfo

from .conftest import make_traversable_tempdir


def test_psql_raises_on_sql_error(tmp_path):
    """A failed statement must raise, not return normally with output only on stderr."""
    with pgserver.get_server(tmp_path / 'pgdata', cleanup_mode='delete') as server:
        assert '42' in server.psql('SELECT 42;')
        with pytest.raises(subprocess.CalledProcessError):
            server.psql('SELECT * FROM definitely_missing_table;')
        # The server stays usable after a failed statement.
        assert '42' in server.psql('SELECT 42;')


def test_psql_ignores_startup_file_with_on_error_stop_off(tmp_path, monkeypatch):
    """A user startup file that disables ON_ERROR_STOP must not make psql() swallow errors."""
    rcfile = tmp_path / 'psqlrc'
    rcfile.write_text('\\set ON_ERROR_STOP off\n')
    # psql reads the startup file named by PSQLRC unless run with -X.
    monkeypatch.setenv('PSQLRC', str(rcfile))
    with pgserver.get_server(tmp_path / 'pgdata', cleanup_mode='delete') as server:
        with pytest.raises(subprocess.CalledProcessError):
            server.psql('SELECT * FROM definitely_missing_table;')


class _FakeProc:
    """Stand-in for a psutil.Process exposing only what ensure_pgdata_inited uses."""

    def __init__(self, pid : int, cmdline : list):
        self.pid = pid
        self.info = {'name': 'postgres', 'cmdline': cmdline}
        self.terminated = False

    def as_dict(self, attrs=None):
        return {'name': self.info['name'], 'pid': self.pid, 'cmdline': self.info['cmdline']}

    def terminate(self):
        self.terminated = True

    def wait(self, timeout):
        pass

    def is_running(self):
        return not self.terminated


def test_pg_ctl_start_timeout_exceeds_pg_ctl_wait(tmp_path, monkeypatch):
    """The outer subprocess timeout must be at least pg_ctl -w's own ~60s wait."""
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
    # Keep the socket-directory choice out of this test (temp paths can exceed the
    # platform's unix socket name limit).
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
    """A failed start must raise the original CalledProcessError even when the
    server log cannot be read (here: a dangling symlink)."""
    pgdata = tmp_path / 'pgdata'
    pgdata.mkdir()
    log = pgdata / 'log'
    log.symlink_to(tmp_path / 'nowhere')  # dangling: reading raises FileNotFoundError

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
    """Only a process whose data directory argument equals pgdata exactly is killed."""
    pgdata = tmp_path / 'pg-example'
    pgdata.mkdir()
    prefix_sibling = tmp_path / 'pg-example-old'  # shares the leading path string

    sibling_proc = _FakeProc(4242, ['/usr/local/pgsql/bin/postgres', '-D', str(prefix_sibling)])
    exact_proc = _FakeProc(4343, ['/usr/local/pgsql/bin/postgres', '-D', str(pgdata)])

    initdb_calls = []

    def fake_initdb(args, pgdata=None, user=None):
        initdb_calls.append(pgdata)

    # Pretend we are not root so the platform-specific branch is skipped,
    # regardless of who runs the test suite.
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

@pytest.mark.parametrize('name, datadir, expected', [
    ('postgres', 'pgdata', 'running'),
    ('postgres', 'pgdata-old', 'foreign'),
    ('postgres', None, 'unknown'),
    ('python', 'pgdata', 'foreign'),
])
def test_postmaster_identity_with_unreadable_cwd(tmp_path, monkeypatch, name, datadir, expected):
    """When cwd is unreadable (another user's process), the -D argument identifies the server."""
    def cwd():
        raise psutil.AccessDenied()

    cmdline = ['postgres'] + (['-D', str(tmp_path / datadir)] if datadir else [])
    process = types.SimpleNamespace(name=lambda: name, cwd=cwd, cmdline=lambda: cmdline)
    monkeypatch.setattr(psutil, 'Process', lambda pid: process)

    lines = ['4242', str(tmp_path / 'pgdata'), '0', '5432', str(tmp_path), '', '', 'ready']
    assert PostmasterInfo(lines).identity == expected



def _nobody_username():
    """ Returns 'nobody' if such a system user exists on this machine, else None. """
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
    """Root startup must never widen ancestor directories.

    When the server's system user cannot reach pgdata, startup must refuse with an
    error naming the directory that blocks access. It must not chmod any parent
    directory, which used to turn owner-only locations (e.g. a 0700 home) into
    group/other-readable ones.
    """
    nobody = _nobody_username()
    if nobody is None:
        pytest.skip("This test assumes a 'nobody' system user exists.")

    # Base under /tmp so every ancestor above `private_root` is traversable by anyone;
    # `private_root` stands in for an owner-only location such as a 0700 home directory.
    base = Path(tempfile.mkdtemp(prefix='pgserver_regression_', dir='/tmp'))
    try:
        os.chmod(base, 0o711)  # traversable, but not listable
        private_root = base / 'private_root'
        private_root.mkdir()
        os.chmod(private_root, 0o700)  # owner-only: blocks everyone else
        pgdata = private_root / 'pgdata'
        pgdata.mkdir()
        (pgdata / 'PG_VERSION').write_text('18\n')  # already initialized: no initdb sweep

        chmod_calls = []

        def _record_chmod(self: Path, mode: int, **kwargs):
            chmod_calls.append((self, mode))  # record instead of applying

        chown_calls = []
        monkeypatch.setattr(Path, 'chmod', _record_chmod)
        monkeypatch.setattr(os, 'chown', lambda *args, **kwargs: chown_calls.append(args))
        monkeypatch.setattr(os, 'geteuid', lambda: 0)  # pretend to run as root

        # Simulate the cross-user check a real root run performs: user_can_traverse runs
        # `test -x` as the target user, whose answer follows the directory's other-execute
        # bit - the bit that decides reachability for another user.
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

        # Control: once the ancestor is traversable, the check passes and still
        # changes nothing.
        from pgserver.utils import ensure_user_can_traverse
        os.chmod(private_root, 0o711)
        ensure_user_can_traverse(pgdata, nobody)  # must not raise
        assert oct(private_root.stat().st_mode & 0o777) == '0o711', \
            "a passing check must leave the directory untouched"
        assert chmod_calls == [], "the traversal check must not chmod anything"
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.mark.skipif(platform.system() == 'Windows',
                    reason='Long-path unix domain sockets are a POSIX concern.')
def test_long_path_socket_directory_and_socket_are_private():
    """The long-path socket setup must be private to the server's user.

    With trust authentication, any local user who can reach the socket directory
    can connect as superuser, so neither the fallback socket directory nor the
    socket file itself may carry group/other permission bits.
    """
    long_name = '_'.join(['long'] + ['1234567890'] * 12)
    assert len(long_name) > 120

    # Unit level: the fallback directory returned by find_suitable_socket_dir is
    # private, regardless of umask or a pre-existing wider mode.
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

    # End to end: a real server started on a long path keeps both the socket
    # directory and the socket file free of group/other bits. The base directory is
    # traversable for the server user when the suite runs as root (see conftest);
    # the long prefix keeps the socket path beyond the platform's AF_UNIX limit.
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
    """Root startup with an unreachable runtime directory must fall back, not refuse.

    When the runtime-based socket directory sits under an ancestor the server's user
    cannot traverse (e.g. the 0700 /run/user/0), startup hands the candidate directory
    to the server user and, finding it unreachable, moves the socket into a fresh
    directory under the system temp directory: owned by that user, mode 0700, created
    without modifying any parent directory.
    """
    import pwd

    # A candidate socket directory under an owner-only stand-in for such a runtime parent.
    runtime_parent = tmp_path / 'runtime_parent'
    runtime_parent.mkdir()
    os.chmod(runtime_parent, 0o700)  # test-created directory: safe to tighten
    candidate = runtime_parent / 'abcdef1234'
    candidate.mkdir()
    os.chmod(candidate, 0o700)

    real_ids = (os.getuid(), os.getgid())
    stub_entry = types.SimpleNamespace(pw_uid=real_ids[0], pw_gid=real_ids[1])
    monkeypatch.setattr(pwd, 'getpwnam', lambda name: stub_entry)

    chown_calls = []
    monkeypatch.setattr(os, 'chown', lambda *args, **kwargs: chown_calls.append(args))

    # Simulate the reachability answer of the real cross-user check: the candidate is
    # unreachable only while the owner-only parent stands in the way.
    monkeypatch.setattr(postgres_server_mod, 'user_can_traverse',
                        lambda directory, username: not str(directory).startswith(str(runtime_parent)))

    # The real fallback maker runs; only its account lookup is stubbed (no useradd here).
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

        # Control: a reachable candidate is kept as-is, with no new directory made.
        reachable = tmp_path / 'reachable_socket_dir'
        reachable.mkdir()
        assert postgres_server_mod.resolve_root_socket_dir(reachable, 'pgserver') == reachable
    finally:
        shutil.rmtree(result, ignore_errors=True)


@pytest.mark.skipif(platform.system() == 'Windows', reason='Unix sockets are POSIX-only.')
def test_private_socket_dir_removed_after_stop_and_failed_start(tmp_path, monkeypatch):
    """A private temp socket directory must not outlive its server or a failed start."""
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
    """The socket URI must name the server's port; the TCP URI already does."""
    lines = ['99999999', str(tmp_path / 'pgdata'), '0', '5433', str(tmp_path / 'sock'), '', '', 'ready']
    info = PostmasterInfo(lines)
    uri = info.get_uri(database='testdb')
    assert uri == f"postgresql://postgres:@/testdb?host={quote(str(tmp_path / 'sock'), safe='/')}&port=5433"

    tcp_lines = ['99999999', str(tmp_path / 'pgdata'), '0', '5433', '', 'localhost', '', 'ready']
    tcp_info = PostmasterInfo(tcp_lines)
    assert tcp_info.get_uri(database='testdb') == 'postgresql://postgres:@localhost:5433/testdb'


def test_pgvector_make_target_skips_up_to_date_build(tmp_path):
    """make pgvector must be a no-op once lib/postgresql/vector.<suffix> exists."""
    if platform.system() == 'Windows' or shutil.which('make') is None:
        pytest.skip('this test drives GNU make, which is not available here')
    repo_root = Path(__file__).resolve().parents[1]
    makefile_text = (repo_root / 'pgbuild' / 'Makefile').read_text()
    tag = re.search(r'^PGVECTOR_TAG\s*\?=\s*(\S+)', makefile_text, re.M).group(1)
    version = re.search(r'^POSTGRES_VERSION\s*\?=\s*(\S+)', makefile_text, re.M).group(1)

    # Recreate only the file layout make needs to consider everything current:
    # INSTALL_PREFIX resolves to <tmp>/src/pgserver/pginstall relative to the copied
    # Makefile in <tmp>/pgbuild, and stamps are touched in dependency order.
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
    # With MAKE=echo any executed recipe would print its pgvector build commands;
    # an up-to-date tree must run none of them.
    assert 'OPTFLAGS' not in output
    assert 'PG_CONFIG' not in output


class _StubProcess:
    """Stand-in for a postgres process whose behaviour the test scenario configures."""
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
        # A process counts as gone once it was successfully signalled and is configured
        # to exit; a zombie has already exited and only awaits reaping by its parent.
        return self.exits_on_kill and self.kill_error is None


SCENARIOS = {
    # Neither process ever exits: PGDATA must be kept.
    'survivors_never_exit': dict(zombie=False, exits_on_kill=False, kill_error=None),
    # The kill fallback works: survivors are killed, then they exit and deletion proceeds.
    'survivors_exited_after_kill': dict(zombie=False, exits_on_kill=True, kill_error=None),
    # Exited but unreaped: a zombie must not block deletion.
    'zombie_survivor_does_not_block': dict(zombie=True, exits_on_kill=False, kill_error=None),
    # Killing is refused and the process stays: PGDATA must be kept.
    'kill_access_denied': dict(zombie=False, exits_on_kill=False,
                               kill_error=psutil.AccessDenied(pid=4242, name='postgres')),
}


@pytest.mark.parametrize('scenario', sorted(SCENARIOS))
def test_delete_cleanup_pgdata_removal_tracks_live_processes(tmp_path, monkeypatch, caplog, scenario):
    """Delete cleanup removes PGDATA only when no postgres process is left alive.

    Survivors of a failed stop are force-killed, and once they exit the deletion proceeds;
    a process that exited but is not yet reaped (zombie) does not block deletion; a survivor
    whose state cannot be verified (kill refused, AccessDenied) keeps PGDATA.
    """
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
            # First wait: nothing has exited yet.
            return [], list(procs)
        # Later waits: whichever processes were successfully signalled and exit are gone.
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

    # Both the postmaster and its captured backend were signalled as survivors.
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


def test_missing_user_on_macos_raises_instead_of_calling_useradd(monkeypatch):
    """On macOS a missing server system user must give a clear instruction to
    create it, not fail with a bare FileNotFoundError from the absent `useradd`."""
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
    """UPSTREAM-README documents `pgserver.POSTGRES_BIN_PATH` as part of the caller API,
    so the attribute must be reachable from the package itself, not only from the
    private `_commands` module."""
    import pgserver._commands as commands_mod

    assert hasattr(pgserver, 'POSTGRES_BIN_PATH')
    assert pgserver.POSTGRES_BIN_PATH == commands_mod.POSTGRES_BIN_PATH
