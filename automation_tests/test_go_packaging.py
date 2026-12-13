import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("package_go_archive", ROOT / "scripts/package-go-archive.py")
packager = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packager)


def _make_wheel(path, platform, version="18.7", pg_license=None):
    if pg_license is None:
        pg_license = (ROOT / "go/licenses/PostgreSQL.txt").read_bytes()
    with ZipFile(path, "w") as zf:
        zf.writestr("pgserver/_build_info.json", json.dumps({"version": version}))
        zf.writestr("pgserver/licenses/PostgreSQL.txt", pg_license)
        for rel in sorted(packager.required_files(platform)):
            zf.writestr(packager.PREFIX + rel, f"fixture:{platform}:{rel}".encode("utf-8"))
    return hashlib.sha256(path.read_bytes()).hexdigest()


class GoArchiveChecksums(unittest.TestCase):
    def test_load_wheels_selects_three_cp311_targets_from_release_sums(self):
        lines = [
            f"{'1' * 64}  pgserver_pg18-18.7.0-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            f"{'2' * 64}  pgserver_pg18-18.7.0-cp311-cp311-manylinux_2_17_aarch64.manylinux2014_aarch64.whl",
            f"{'3' * 64}  pgserver_pg18-18.7.0-cp311-cp311-macosx_14_0_arm64.whl",
            f"{'4' * 64}  pgserver_pg18-18.7.0-cp312-cp312-macosx_14_0_arm64.whl",
            f"{'5' * 64}  linux_amd64.tar.zst",
        ]
        with tempfile.TemporaryDirectory() as folder:
            sums = Path(folder) / "SHA256SUMS"
            sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
            wheels = packager.load_wheels(sums)
            self.assertEqual(set(wheels), set(packager.TARGETS))
            self.assertEqual(wheels["linux_amd64"][1], "1" * 64)
            self.assertEqual(wheels["linux_arm64"][1], "2" * 64)
            self.assertEqual(wheels["darwin_arm64"][1], "3" * 64)

    def test_rejects_malformed_duplicate_or_mixed_version_checksums(self):
        with tempfile.TemporaryDirectory() as folder:
            sums = Path(folder) / "SHA256SUMS"
            sums.write_text("not-a-hash  file.whl\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                packager.load_wheels(sums)

            sums.write_text(
                f"{'1' * 64}  pgserver_pg18-18.7.0-cp311-cp311-macosx_14_0_arm64.whl\n"
                f"{'2' * 64}  pgserver_pg18-18.7.0-cp311-cp311-macosx_15_0_arm64.whl\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                packager.load_wheels(sums)

            sums.write_text(
                f"{'1' * 64}  pgserver_pg18-18.7.0-cp311-cp311-macosx_14_0_arm64.whl\n"
                f"{'2' * 64}  pgserver_pg18-18.6.1-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                packager.load_wheels(sums)

    def test_rejects_missing_target_or_corrupt_wheel_or_unaudited_version(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "out"
            name = "pgserver_pg18-18.7.0-cp311-cp311-macosx_14_0_arm64.whl"
            digest = _make_wheel(root / name, "darwin_arm64", version="18.7")
            sums = root / "SHA256SUMS"
            sums.write_text(f"{digest}  {name}\n", encoding="utf-8")

            # Directory packaging requires all three targets.
            with self.assertRaisesRegex(ValueError, "missing cp311 wheels"):
                packager.package(root, output=out)

            # Corrupt wheel digest is rejected.
            bad_sums = root / "BAD_SUMS"
            bad_sums.write_text(f"{'a' * 64}  {name}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not match its SHA256SUMS digest"):
                packager.package(root / name, checksums=bad_sums, output=out)

            # Unaudited PostgreSQL minor version is rejected.
            name_188 = "pgserver_pg18-18.8.0-cp311-cp311-macosx_14_0_arm64.whl"
            digest_188 = _make_wheel(root / name_188, "darwin_arm64", version="18.8")
            sums_188 = root / "SUMS_188"
            sums_188.write_text(f"{digest_188}  {name_188}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "not been audited for PostgreSQL 18.8"):
                packager.package(root / name_188, checksums=sums_188, output=out)

    def test_rejects_non_numeric_wheel_versions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "out"
            name = "pgserver_pg18-18.7.0-cp311-cp311-macosx_14_0_arm64.whl"
            # "PostgreSQL 18.7 files " appears verbatim in THIRD-PARTY.txt, so a
            # substring check alone would accept this malformed version.
            digest = _make_wheel(root / name, "darwin_arm64", version="18.7 files")
            sums = root / "SHA256SUMS"
            sums.write_text(f"{digest}  {name}\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "invalid PostgreSQL version"):
                packager.package(root / name, checksums=sums, output=out)

    def test_packages_all_three_targets_from_directory_and_checksums(self):
        names = {
            "linux_amd64": "pgserver_pg18-18.7.0-cp311-cp311-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            "linux_arm64": "pgserver_pg18-18.7.0-cp311-cp311-manylinux_2_17_aarch64.manylinux2014_aarch64.whl",
            "darwin_arm64": "pgserver_pg18-18.7.0-cp311-cp311-macosx_14_0_arm64.whl",
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "out"
            sum_lines = []
            for target, name in names.items():
                digest = _make_wheel(root / name, target, version="18.7")
                sum_lines.append(f"{digest}  {name}")
            (root / "SHA256SUMS").write_text("\n".join(sum_lines) + "\n", encoding="utf-8")

            packager.package(root, output=out)

            for target in packager.TARGETS:
                archive = out / f"{target}.tar.zst"
                manifest = json.loads((out / f"{target}.json").read_text(encoding="utf-8"))
                self.assertTrue(archive.is_file())
                self.assertEqual(manifest["version"], "18.7")
                self.assertEqual(manifest["sha256"], hashlib.sha256(archive.read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
