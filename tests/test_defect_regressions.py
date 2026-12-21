"""Regression tests for three PostgresServer defects (see CHANGELOG):

1. psql() must raise on a failing SQL statement instead of succeeding silently, even when
   a user startup file (psqlrc) turns ON_ERROR_STOP off.
2. The pg_ctl start subprocess timeout must not fire before pg_ctl -w's own
   ~60 second startup wait, so a slow start does not raise early.
3. Leftover-server cleanup must match the exact data directory, never a
    different directory whose name merely starts with the same string
    (e.g. /tmp/pg-example vs /tmp/pg-example-old).
"""
import os
import subprocess
import types
from pathlib import Path

import psutil
import pytest

import pgserver
import pgserver.postgres_server as postgres_server_mod
from pgserver.utils import PostmasterInfo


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
