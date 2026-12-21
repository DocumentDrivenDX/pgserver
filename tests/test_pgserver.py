import pytest
import pgserver
import subprocess
from typing import Optional, Union
import multiprocessing as mp
import shutil
from pathlib import Path
import pgserver.utils
import socket
from pgserver.utils import find_suitable_port, process_is_running
import psutil
import platform
import sqlalchemy as sa
import datetime
from sqlalchemy_utils import database_exists, create_database
import logging
import os
import sys
import tempfile

from .conftest import make_traversable_tempdir, traversable_tmpdir

_MP_CTX = mp.get_context("spawn")


@pytest.fixture(scope="session")
def template_pgdata() -> Path:
    # Traversable for the server user when the suite runs as root (see conftest).
    template_dir = make_traversable_tempdir(prefix='pgdata_template_')
    try:
        with pgserver.get_server(template_dir, cleanup_mode="stop") as pg:
            assert (pg.pgdata / "PG_VERSION").exists()
        for name in (".handle_pids.json", "log", "postmaster.pid"):
            (template_dir / name).unlink(missing_ok=True)
        yield template_dir
    finally:
        shutil.rmtree(template_dir, ignore_errors=True)


def _copy_pgdata(template: Path, dest: Union[Path, str]) -> Path:
    dest_path = Path(dest)
    shutil.copytree(template, dest_path, dirs_exist_ok=True)
    if platform.system() != "Windows" and os.geteuid() == 0:
        stat_info = template.stat()
        uid, gid = stat_info.st_uid, stat_info.st_gid
        os.chown(dest_path, uid, gid)
        for root, dirs, files in os.walk(dest_path):
            root_path = Path(root)
            for name in dirs:
                os.chown(root_path / name, uid, gid)
            for name in files:
                os.chown(root_path / name, uid, gid)
    return dest_path


def _check_sqlalchemy_works(srv : pgserver.PostgresServer):
    database_name = 'testdb'
    uri = srv.get_uri(database_name).replace("postgresql://", "postgresql+psycopg2://", 1)

    if not database_exists(uri):
        create_database(uri)

    engine = sa.create_engine(uri)
    try:
        with engine.connect() as conn:
            table_name = 'table_foo'
            with conn.begin():
                # if table exists already, drop it
                if engine.dialect.has_table(conn, table_name):
                    conn.execute(sa.text(f"drop table {table_name};"))
                conn.execute(sa.text(f"create table {table_name} (id int);"))
                conn.execute(sa.text(f"insert into {table_name} values (1);"))
                cur = conn.execute(sa.text(f"select * from {table_name};"))
                result = cur.fetchone()
                assert result
                assert result[0] == 1
    finally:
        engine.dispose()

def _check_postmaster_info(pgdata : Path, postmaster_info : pgserver.utils.PostmasterInfo):
    assert postmaster_info is not None
    assert postmaster_info.pgdata is not None
    assert postmaster_info.pgdata == pgdata

    assert postmaster_info.is_running()

    if postmaster_info.socket_dir is not None:
        assert postmaster_info.socket_dir.exists()
        assert postmaster_info.socket_path is not None
        assert postmaster_info.socket_path.exists()
        assert postmaster_info.socket_path.is_socket()


def _check_server(pg : pgserver.PostgresServer) -> int:
    assert pg.pgdata.exists()
    postmaster_info = pgserver.utils.PostmasterInfo.read_from_pgdata(pg.pgdata)
    assert postmaster_info is not None
    assert postmaster_info.pid is not None
    _check_postmaster_info(pg.pgdata, postmaster_info)

    ret = pg.psql("show data_directory;")
    # parse second row (first two are headers)
    ret_path = Path(ret.splitlines()[2].strip())
    assert pg.pgdata == ret_path
    _check_sqlalchemy_works(pg)
    return postmaster_info.pid

def _kill_server(pid : Union[int,psutil.Process,None]) -> None:
    if pid is None:
        return
    elif isinstance(pid, psutil.Process):
        proc = pid
    else:
        try:
            proc = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return

    if proc.is_running():
        proc.terminate() # attempt cleaner shutdown
        try:
            proc.wait(3) # wait at most a few seconds
        except psutil.TimeoutExpired:
            pass

        if proc.is_running():
            proc.kill()

def test_get_port():
    address = '127.0.0.1'
    port = find_suitable_port(address)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    try:
        sock.bind((address, port))
    except OSError as err:
        if 'Address already in use' in str(err):
            raise RuntimeError(f"Port {port} is already in use.")
        raise err
    finally:
        sock.close()

def test_get_server():
    with traversable_tmpdir() as tmpdir:
        pid = None
        try:
            # check case when initializing the pgdata dir
            with pgserver.get_server(tmpdir) as pg:
                pid = _check_server(pg)

            assert not process_is_running(pid)
            assert pg.pgdata.exists()

            # check case when pgdata dir is already initialized
            with pgserver.get_server(tmpdir) as pg:
                pid = _check_server(pg)

            assert not process_is_running(pid)
            assert pg.pgdata.exists()
        finally:
            _kill_server(pid)

def test_reentrant(template_pgdata):
    with traversable_tmpdir() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)
        pid = None
        try:
            with pgserver.get_server(tmpdir) as pg:
                pid = _check_server(pg)
                with pgserver.get_server(tmpdir) as pg2:
                    assert pg2.get_pid() == pid
                    with pg2:
                        _check_server(pg2)
                    _check_server(pg2)

                _check_server(pg)

            assert not process_is_running(pid)
            assert pg.pgdata.exists()
        finally:
            _kill_server(pid)

def test_cleanup_shared_handles(template_pgdata):
    with traversable_tmpdir() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)
        first = pgserver.get_server(tmpdir, cleanup_mode='delete')
        pid = first.get_pid()
        try:
            with pgserver.get_server(tmpdir, cleanup_mode='stop') as second:
                assert second.get_pid() == pid
                first.cleanup()
                first.cleanup()
                assert _check_server(second) == pid

            assert not process_is_running(pid)
            assert not first.pgdata.exists()
        finally:
            first.cleanup()
            _kill_server(pid)

def _start_server_in_separate_process(pgdata, queue_in : Optional[mp.Queue], queue_out : mp.Queue, cleanup_mode : Optional[str]):
    with pgserver.get_server(pgdata, cleanup_mode=cleanup_mode) as pg:
        pid = _check_server(pg)
        queue_out.put(pid)

        if queue_in is not None:
            _ = queue_in.get() # wait for signal
            return

def test_unix_domain_socket(template_pgdata):
    if platform.system() == 'Windows':
        pytest.skip("This test is for unix domain sockets, which are not available on Windows.")

    long_prefix = '_'.join(['long'] + ['1234567890']*12)
    assert len(long_prefix) > 120
    prefixes = ['short', long_prefix]

    for prefix in prefixes:
        with traversable_tmpdir(prefix=prefix) as tmpdir:
            _copy_pgdata(template_pgdata, tmpdir)
            pid = None
            try:
                with pgserver.get_server(tmpdir) as pg:
                    pid = _check_server(pg)

                assert not process_is_running(pid)
                assert pg.pgdata.exists()
                if len(prefix) > 120:
                    assert str(tmpdir) not in pg.get_uri()
                else:
                    assert str(tmpdir) in pg.get_uri()
            finally:
                _kill_server(pid)

def test_pg_ctl(template_pgdata):
    if platform.system() != 'Windows' and os.geteuid() == 0:
        # on Linux root, this test would fail.
        # we'd need to create a user etc to run the command, which is not worth it
        # pgserver does this internally, but not worth it for this test
        pytest.skip("This test is not run as root on Linux.")

    with traversable_tmpdir() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)
        pid = None
        try:
            with pgserver.get_server(tmpdir) as pg:
                pid = pg.get_pid()
                output = pgserver.pg_ctl(['status'], str(pg.pgdata))
                assert 'server is running' in output.splitlines()[0]

        finally:
            _kill_server(pid)

def test_stale_postmaster(template_pgdata):
    """  To simulate a stale postmaster.pid file, we create a postmaster.pid file by starting a server,
        back the file up, then restore the backup to the original location after killing the server.
        ( our method to kill the server is graceful to avoid running out of shmem, but this seems to also
            remove the postmaster.pid file, so we need to go to these lengths to simulate a stale postmaster.pid file )
    """
    if platform.system() != 'Windows' and os.geteuid() == 0:
        # on Linux as root, this test fails bc of permissions for the postmaster.pid file
        # we simply skip it in this case, as in practice, the permissions issue would not occur
        pytest.skip("This test is not run as root on Linux.")

    with traversable_tmpdir() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)
        pid = None
        pid2 = None

        try:
            with pgserver.get_server(tmpdir, cleanup_mode='stop') as pg:
                pid = _check_server(pg)
                pgdata = pg.pgdata
                postmaster_pid = pgdata / 'postmaster.pid'

                ## make a backup of the postmaster.pid file
                shutil.copy2(str(postmaster_pid), str(postmaster_pid) + '.bak')

            # restore the backup to gurantee a stale postmaster.pid file
            shutil.copy2(str(postmaster_pid) + '.bak', str(postmaster_pid))
            with pgserver.get_server(tmpdir) as pg:
                pid2 = _check_server(pg)
        finally:
            _kill_server(pid)
            _kill_server(pid2)


def test_reused_postmaster_pid_not_attached_or_signalled(template_pgdata):
    """ A postmaster.pid file left behind by a crashed server may hold a pid the OS has
        reused for an unrelated process. pgserver must verify the process identity before
        attaching or signalling: it should remove the stale pid file, start a fresh server,
        and leave the unrelated process (here a test-owned child) alone.
    """
    if platform.system() != 'Windows' and os.geteuid() == 0:
        pytest.skip("This test is not run as root on Linux.")

    with tempfile.TemporaryDirectory() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)
        # An unrelated live process owned by this test stands in for a reused pid.
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])
        try:
            pgdata = Path(tmpdir).resolve()
            fake_lines = [
                str(child.pid),          # pid: the test-owned child, not a postmaster
                str(pgdata),             # pgdata
                '',                      # port
                str(pgdata),             # socket_dir
                '',                      # hostname
                '',                      # shared memory info
                'ready',                 # status
            ]
            fake_lines.insert(2, '0')    # start_time: identity check ignores it entirely
            (pgdata / 'postmaster.pid').write_text('\n'.join(fake_lines))

            with pgserver.get_server(tmpdir, cleanup_mode='stop') as pg:
                pid = _check_server(pg)
                assert pid != child.pid
                # starting the server must not signal the unrelated child
                assert child.poll() is None

            # stopping the server must not signal the unrelated child either
            assert child.poll() is None
            assert process_is_running(child.pid)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait()


def test_running_server_survives_skewed_start_time(template_pgdata):
    """ A genuine running server must stay attached even when postmaster.pid records a start
        time far from the process creation time (e.g. after a clock step): identity comes from
        the process name and working directory, not times, so the file must be kept and used.
    """
    if platform.system() != 'Windows' and os.geteuid() == 0:
        pytest.skip("This test is not run as root on Linux.")

    with tempfile.TemporaryDirectory() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)
        with pgserver.get_server(tmpdir, cleanup_mode='stop') as pg:
            pid = _check_server(pg)
            postmaster_pid = pg.pgdata / 'postmaster.pid'
            lines = postmaster_pid.read_text().splitlines()
            lines[2] = str(int(lines[2]) + 3600) # start time an hour off: pretend a big clock step
            postmaster_pid.write_text('\n'.join(lines))

            # acquire a second handle that must re-read the skewed pid file and attach
            registry = pgserver.postgres_server.PostgresServer._handles
            registry.clear()
            try:
                with pgserver.get_server(tmpdir, cleanup_mode=None) as pg2:
                    assert pg2.get_pid() == pid # attached to the same live server, not restarted
                    assert psutil.Process(pid).is_running()
                    assert int(postmaster_pid.read_text().splitlines()[0]) == pid # file neither deleted nor rewritten
            finally:
                registry[(pg.pgdata, os.getpid())] = [pg]


def test_reused_pid_owned_by_postgres_elsewhere_is_rejected(template_pgdata):
    """ A live postgres process serving a *different* data directory must not be trusted just
        because its executable name matches: pgserver must reject the reused pid, drop the stale
        file, start its own server, and leave the unrelated server untouched.
    """
    if platform.system() != 'Windows' and os.geteuid() == 0:
        pytest.skip("This test is not run as root on Linux.")

    with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
        _copy_pgdata(template_pgdata, d1)
        _copy_pgdata(template_pgdata, d2)
        foreign_pid = None
        try:
            with pgserver.get_server(d2, cleanup_mode='stop') as other:
                foreign_pid = _check_server(other)
                pgdata1 = Path(d1).resolve()
                fake_lines = [
                    str(foreign_pid),      # pid: a real postgres, but with a different pgdata
                    str(pgdata1),          # pgdata: this cluster's directory
                    '0',                   # start_time
                    '',                    # port
                    str(pgdata1),          # socket_dir
                    '',                    # hostname
                    '',                    # shared memory info
                    'ready',               # status
                ]
                (pgdata1 / 'postmaster.pid').write_text('\n'.join(fake_lines))

                with pgserver.get_server(d1, cleanup_mode='stop') as pg:
                    pid = _check_server(pg)
                    assert pid != foreign_pid # started our own server, did not attach
                    assert process_is_running(foreign_pid)

                # the unrelated server survived starting, stopping, and cleanup
                assert process_is_running(foreign_pid)
        finally:
            _kill_server(foreign_pid)


def test_cleanup_delete(template_pgdata):
    with traversable_tmpdir() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)
        pid = None
        try:
            with pgserver.get_server(tmpdir, cleanup_mode='delete') as pg:
                pid = _check_server(pg)

            assert not process_is_running(pid)
            assert not pg.pgdata.exists()
        finally:
            _kill_server(pid)

def test_cleanup_none(template_pgdata):
    with traversable_tmpdir() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)
        pid = None
        try:
            with pgserver.get_server(tmpdir, cleanup_mode=None) as pg:
                pid = _check_server(pg)

            assert process_is_running(pid)
            assert pg.pgdata.exists()
        finally:
            _kill_server(pid)

@pytest.fixture
def tmp_postgres(template_pgdata):
    tmp_pg_data = make_traversable_tempdir(prefix='tmp_postgres_')
    _copy_pgdata(template_pgdata, tmp_pg_data)
    try:
        with pgserver.get_server(tmp_pg_data, cleanup_mode='delete') as pg:
            yield pg
    finally:
        shutil.rmtree(tmp_pg_data, ignore_errors=True)

def test_pgvector(tmp_postgres):
    ret = tmp_postgres.psql("CREATE EXTENSION vector;")
    assert ret.strip() == "CREATE EXTENSION"

def test_start_failure_log(template_pgdata, caplog):
    """ Test server log contents are shown in python log when failures
    """
    with traversable_tmpdir() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)

        ## now delete some files to make it fail
        for f in Path(tmpdir).glob('**/postgresql.conf'):
            f.unlink()

        with pytest.raises(subprocess.CalledProcessError):
            with pgserver.get_server(tmpdir) as _:
                pass

        assert 'postgres: could not access the server configuration file' in caplog.text


def test_no_conflict(template_pgdata):
    """ test we can start pgservers on two different datadirs with no conflict (eg port conflict)
    """
    pid1 = None
    pid2 = None
    try:
        with traversable_tmpdir() as tmpdir1, traversable_tmpdir() as tmpdir2:
            _copy_pgdata(template_pgdata, tmpdir1)
            _copy_pgdata(template_pgdata, tmpdir2)
            with pgserver.get_server(tmpdir1) as pg1, pgserver.get_server(tmpdir2) as pg2:
                pid1 = _check_server(pg1)
                pid2 = _check_server(pg2)
    finally:
        _kill_server(pid1)
        _kill_server(pid2)


def _reuse_deleted_datadir(prefix: str):
    """ test common scenario where we repeatedly delete the datadir and start a new server on it """
    """ NB: currently this test is not reproducing the problem """
    # one can reproduce the problem by running the following in a loop:
    # python -c 'import pixeltable as pxt; pxt.Client()'; rm -rf ~/.pixeltable/; python -c 'import pixeltable as pxt; pxt.Client()'
    # which creates a database with more contents etc
    tmpdir = make_traversable_tempdir(prefix=prefix)
    pgdata = Path(tmpdir) / 'pgdata'
    server_processes = []
    shmem_ids = []

    num_tries = 3
    try:
        for attempt in range(num_tries):
            assert not pgdata.exists()

            queue_from_child = _MP_CTX.Queue()
            child = _MP_CTX.Process(target=_start_server_in_separate_process, args=(pgdata, None, queue_from_child, None))
            child.start()
            # wait for child to start server
            curr_pid = queue_from_child.get()
            child.join()
            server_proc = psutil.Process(curr_pid)
            assert server_proc.is_running()
            if attempt > 0:
                assert curr_pid != server_processes[-1].pid
                assert not server_processes[-1].is_running()
            server_processes.append(server_proc)
            postmaster = pgserver.utils.PostmasterInfo.read_from_pgdata(pgdata)

            if postmaster.shmget_id is not None:
                shmem_ids.append(postmaster.shmget_id)

            if platform.system() == 'Windows':
                # windows will not allow deletion of the directory while the server is running
                _kill_server(server_proc)

            shutil.rmtree(pgdata)
    finally:
        if platform.system() != 'Windows':
            # if sysv_ipc is installed (eg locally), remove the shared memory segment
            # done this way because of CI/CD issues with sysv_ipc
            # this avoids having to restart the machine to clear the shared memory
            try:
                import sysv_ipc
                do_shmem_cleanup = True
            except ImportError:
                do_shmem_cleanup = False
                logging.warning("sysv_ipc not installed, skipping shared memory cleanup...")

            if do_shmem_cleanup:
                for shmid in shmem_ids:
                    try:
                        sysv_ipc.remove_shared_memory(shmid)
                    except sysv_ipc.ExistentialError as e:
                        logging.info(f"shared memory already removed: {e}")

        for proc in server_processes:
            _kill_server(proc)

    shutil.rmtree(tmpdir)

def test_reuse_deleted_datadir_short():
    """ test that new server starts normally on same datadir after datadir is deleted
    """
    _reuse_deleted_datadir('short_prefix')

def test_reuse_deleted_datadir_long():
    """ test that new server starts normally on same datadir after datadir is deleted
    """
    long_prefix = '_'.join(['long_prefix'] + ['1234567890']*12)
    assert len(long_prefix) > 120
    _reuse_deleted_datadir(long_prefix)

def test_multiprocess_shared(template_pgdata):
    """ Test that multiple processes can share the same server.

        1. get server in a child process,
        2. then, get server in the parent process
        3. then, exiting the child process
        4. checking the parent can still use the server.
    """
    pid = None
    try:
        with traversable_tmpdir() as tmpdir:
            _copy_pgdata(template_pgdata, tmpdir)
            queue_to_child = _MP_CTX.Queue()
            queue_from_child = _MP_CTX.Queue()
            child = _MP_CTX.Process(target=_start_server_in_separate_process, args=(tmpdir,queue_to_child,queue_from_child, 'stop'))
            child.start()
            # wait for child to start server
            server_pid_child = queue_from_child.get()
            pid = server_pid_child

            with pgserver.get_server(tmpdir) as pg:
                server_pid_parent = _check_server(pg)
                assert server_pid_child == server_pid_parent

                # tell child to continue
                queue_to_child.put(None)
                child.join()

                # check server still works
                _check_server(pg)

            assert not process_is_running(server_pid_parent)
    finally:
        _kill_server(pid)

def test_cleanup_after_handle_process_is_killed(template_pgdata):
    with traversable_tmpdir() as tmpdir:
        _copy_pgdata(template_pgdata, tmpdir)
        with pgserver.get_server(tmpdir) as pg:
            pid = pg.get_pid()
            queue_to_child = _MP_CTX.Queue()
            queue_from_child = _MP_CTX.Queue()
            child = _MP_CTX.Process(
                target=_start_server_in_separate_process,
                args=(tmpdir, queue_to_child, queue_from_child, 'stop'),
            )
            try:
                child.start()
                assert queue_from_child.get(timeout=30) == pid
                child.kill()
                child.join(timeout=10)
                assert not child.is_alive()
                assert _check_server(pg) == pid
                pg.cleanup()
                assert not process_is_running(pid)
                assert pg.global_process_id_list.get() == []
            finally:
                if child.is_alive():
                    child.kill()
                    child.join(timeout=10)
                queue_to_child.close()
                queue_from_child.close()
                _kill_server(pid)
