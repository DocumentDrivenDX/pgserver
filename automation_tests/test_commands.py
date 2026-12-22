import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
COMMANDS_PATH = ROOT / "src/pgserver/_commands.py"


def _load_commands(exe_names):
    spec = importlib.util.spec_from_file_location("pgserver_commands_under_test", COMMANDS_PATH)
    mod = importlib.util.module_from_spec(spec)
    entries = [Path("/fake/bin") / name for name in exe_names]
    sys.modules[spec.name] = mod
    try:
        with patch.object(Path, "iterdir", return_value=iter(entries)):
            spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)
    return mod


class CommandExports(unittest.TestCase):
    def test_unix_binary_names_are_not_truncated(self):
        expected = {"ecpg", "pg_restore", "pg_upgrade", "initdb", "pg_ctl", "pg_dump", "psql"}
        mod = _load_commands(sorted(expected))
        self.assertEqual(set(mod.__all__), expected)
        for name in expected:
            self.assertTrue(callable(getattr(mod, name)), f"{name} should be callable")
        for truncated in ("cpg", "pg_restor", "pg_upgrad"):
            self.assertFalse(hasattr(mod, truncated), f"unexpected truncated export {truncated}")

    def test_windows_exe_suffix_stripped_without_mangling_names(self):
        expected = {"ecpg", "pg_restore", "pg_upgrade", "initdb", "pg_ctl", "pg_dump"}
        mod = _load_commands(sorted(f"{name}.exe" for name in expected))
        self.assertEqual(set(mod.__all__), expected)
        for name in ("initdb", "pg_ctl"):
            with self.assertRaises(AssertionError):
                getattr(mod, name)([])
        mock_result = MagicMock(args=[str(mod.POSTGRES_BIN_PATH / "pg_restore.exe"), "--version"])
        with patch.object(mod.subprocess, "run", return_value=mock_result) as mock_run:
            output = mod.pg_restore(["--version"])
        self.assertEqual(output, "")
        mock_run.assert_called_once()
        self.assertEqual(
            mock_run.call_args.args[0],
            [str(mod.POSTGRES_BIN_PATH / "pg_restore.exe"), "--version"],
        )

    def test_pg_dump_builds_argv_without_data_dir_flag(self):
        mod = _load_commands(["pg_dump"])
        with self.assertRaises(AssertionError):
            mod.pg_dump([], Path("/fake/pgdata"))
        mock_result = MagicMock(args=[str(mod.POSTGRES_BIN_PATH / "pg_dump"), "--version"])
        with patch.object(mod.subprocess, "run", return_value=mock_result) as mock_run:
            output = mod.pg_dump(["--version"])
        self.assertEqual(output, "")
        mock_run.assert_called_once()
        self.assertEqual(
            mock_run.call_args.args[0],
            [str(mod.POSTGRES_BIN_PATH / "pg_dump"), "--version"],
        )


if __name__ == "__main__":
    unittest.main()
