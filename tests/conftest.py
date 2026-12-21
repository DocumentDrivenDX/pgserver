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
    if parent is None and platform.system() != 'Windows':
        parent = '/tmp'
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    if _runs_as_root():
        os.chmod(directory, 0o711)
    return directory


@contextmanager
def traversable_tmpdir(*, prefix : str = 'pgserver_test_', parent=None):
    directory = make_traversable_tempdir(prefix=prefix, parent=parent)
    try:
        yield str(directory)
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def server_tmpdir():
    directory = make_traversable_tempdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def tmp_path():
    directory = make_traversable_tempdir(prefix='pytest_tmp_')
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)