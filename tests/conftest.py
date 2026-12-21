"""Shared fixtures for the product test suite.

When the suite runs as root (for example inside the cibuildwheel docker containers),
PostgreSQL runs as the unprivileged ``pgserver`` system user, and pgserver refuses to
start rather than widen the permissions of ancestor directories: every ancestor of
PGDATA and of the socket directory must already be traversable by that user. pytest's
own temporary tree and plain ``tempfile`` directories are owner-only (0700), so tests
place server data in directories created through the helpers below, which - only when
running as root - are made traversable (execute, but not listable or readable) for
everyone. Only these test-created directories are ever modified; their parents are
never touched.
"""
import os
import platform
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest


def _runs_as_root() -> bool:
    return platform.system() != 'Windows' and hasattr(os, 'geteuid') and os.geteuid() == 0


def make_traversable_tempdir(*, prefix : str = 'pgserver_test_', parent=None) -> Path:
    """ Create a fresh temporary directory that the PostgreSQL server user can traverse
        into when the suite runs as root. Under root the directory itself gets mode 0711
        (execute for everyone, no listing or reading); no parent directory is modified.
        Returns the path; the caller is responsible for removing it.
    """
    if parent is None and platform.system() != 'Windows':
        parent = '/tmp' # a fixed, world-traversable location regardless of $TMPDIR
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    if _runs_as_root():
        os.chmod(directory, 0o711)
    return directory


@contextmanager
def traversable_tmpdir(*, prefix : str = 'pgserver_test_', parent=None):
    """ Drop-in replacement for ``tempfile.TemporaryDirectory`` yielding a path string
        whose directory is traversable for the PostgreSQL server user when running as
        root (see :func:`make_traversable_tempdir`).
    """
    directory = make_traversable_tempdir(prefix=prefix, parent=parent)
    try:
        yield str(directory)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def server_tmpdir():
    """ A fresh temporary directory suitable for PGDATA and socket data when the suite
        runs as root; removed after the test.
    """
    directory = make_traversable_tempdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def tmp_path():
    """ Override pytest's built-in ``tmp_path`` so tests that place server data directly
        under it work when the suite runs as root: pytest's own temporary tree is
        owner-only (0700), which the PostgreSQL server user cannot traverse, and pgserver
        refuses to start instead of widening those parents. Only the directory created
        here is adjusted, and only when running as root.
    """
    directory = make_traversable_tempdir(prefix='pytest_tmp_')
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)