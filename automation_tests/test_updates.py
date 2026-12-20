import copy
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('update_postgres', ROOT / 'scripts/update-postgres.py')
updater = importlib.util.module_from_spec(spec)
spec.loader.exec_module(updater)


class ReleaseUpdates(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((ROOT / 'build-versions.json').read_text())
        self.latest = {major: entry['version'] for major, entry in self.config['postgres'].items()}

    def test_current_releases_do_not_download_or_change_pins(self):
        result, changed = updater.update_config(self.config, self.latest, lambda v: self.fail('Unexpected source download'))
        self.assertEqual(result, self.config)
        self.assertEqual(changed, [])

    def test_new_minor_gets_new_identity_and_official_checksum(self):
        major = '17'
        minor = int(self.latest[major].split('.')[1]) + 1
        self.latest[major] = f'{major}.{minor}'
        result, changed = updater.update_config(self.config, self.latest, lambda v: 'a' * 64)
        self.assertEqual(changed, ['17'])
        self.assertEqual(result['postgres']['17']['sha256'], 'a' * 64)
        self.assertEqual(result['postgres']['17']['package_version'], f'17.{minor}.0')
        self.assertEqual(result['postgres']['17']['release_tag'], f"pgserver-pg17-v17.{minor}.0")
        self.assertEqual(result['postgres']['18'], self.config['postgres']['18'])
        self.assertNotEqual(result['postgres']['17'], self.config['postgres']['17'])

    def test_prereleases_and_untracked_majors_are_ignored(self):
        feed = '<rss><channel>' + ''.join(f'<item><title>{version}</title></item>' for version in [*self.latest.values(), '18.99beta1', '19.0', '17.999rc1']) + '</channel></rss>'
        self.assertEqual(updater.stable_versions(feed, self.latest), self.latest)

    def test_missing_major_and_downgrade_fail_closed(self):
        with self.assertRaises(ValueError):
            updater.stable_versions('<rss><channel/></rss>', self.latest)
        self.latest['16'] = '16.0'
        with self.assertRaises(ValueError):
            updater.update_config(self.config, self.latest, lambda v: 'a' * 64)

    def test_failed_verification_does_not_change_original_config(self):
        original = copy.deepcopy(self.config)
        self.latest = {major: f'{major}.{int(version.split(".")[1]) + 1}' for major, version in self.latest.items()}
        def checksum(version):
            if version.startswith('17.'):
                raise ValueError('Source checksum mismatch')
            return 'a' * 64
        with self.assertRaises(ValueError):
            updater.update_config(self.config, self.latest, checksum)
        self.assertEqual(self.config, original)


class SourceIntegrity(unittest.TestCase):
    def test_source_hash_mismatch_is_rejected(self):
        import io
        with patch.object(updater, 'fetch', side_effect=[io.BytesIO(b'a' * 64 + b'  postgresql-17.99.tar.gz'), io.BytesIO(b'corrupt source')]):
            with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                updater.source_checksum('17.99')

    def test_valid_official_archive_is_accepted(self):
        import hashlib
        import io
        data = b'verified source fixture'
        digest = hashlib.sha256(data).hexdigest()
        with patch.object(updater, 'fetch', side_effect=[io.BytesIO((digest + '  postgresql-17.99.tar.gz').encode()), io.BytesIO(data)]):
            self.assertEqual(updater.source_checksum('17.99'), digest)

class PinPersistence(unittest.TestCase):
    def test_default_pg18_files_and_readme_follow_updated_pins(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ['build-versions.json', 'pgbuild/Makefile', 'pyproject.toml', 'README.md']:
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, target)
            (root / 'src/pgserver').mkdir(parents=True)
            config = json.loads((root / 'build-versions.json').read_text())
            minor = int(config['postgres']['18']['version'].split('.')[1]) + 1
            entry = config['postgres']['18']
            entry.update(version=f'18.{minor}', package_version=f'18.{minor}.0', sha256='b' * 64, release_tag=f'pgserver-pg18-v18.{minor}.0')
            updater.save_config(root, config)
            self.assertIn(f'POSTGRES_VERSION ?= 18.{minor}', (root / 'pgbuild/Makefile').read_text())
            self.assertIn('POSTGRES_SHA256 ?= ' + 'b' * 64, (root / 'pgbuild/Makefile').read_text())
            self.assertIn(f'version = "18.{minor}.0"', (root / 'pyproject.toml').read_text())
            info = json.loads((root / 'src/pgserver/_build_info.json').read_text())
            self.assertEqual(info['version'], f'18.{minor}')
            self.assertEqual(info['release_tag'], f'pgserver-pg18-v18.{minor}.0')
            self.assertIn(f'| 18.{minor} |', (root / 'README.md').read_text())

    def test_save_config_fails_closed_when_readme_row_missing(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ['build-versions.json', 'pgbuild/Makefile', 'pyproject.toml', 'README.md']:
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, target)
            (root / 'src/pgserver').mkdir(parents=True)
            original_versions = (root / 'build-versions.json').read_text()
            config = json.loads(original_versions)
            readme = root / 'README.md'
            lines = [line for line in readme.read_text().splitlines() if not line.startswith('| 17.')]
            readme.write_text('\n'.join(lines) + '\n')
            minor = int(config['postgres']['17']['version'].split('.')[1]) + 1
            entry = config['postgres']['17']
            entry.update(version=f'17.{minor}', package_version=f'17.{minor}.0', sha256='c' * 64, release_tag=f'pgserver-pg17-v17.{minor}.0')
            with self.assertRaisesRegex(ValueError, 'README'):
                updater.save_config(root, config)
            self.assertEqual((root / 'build-versions.json').read_text(), original_versions)

    def test_repo_default_files_match_build_versions(self):
        config = json.loads((ROOT / 'build-versions.json').read_text())
        vector = config['pgvector']
        pg18 = config['postgres']['18']
        makefile = (ROOT / 'pgbuild/Makefile').read_text()
        pyproject = (ROOT / 'pyproject.toml').read_text()
        build_info = json.loads((ROOT / 'src/pgserver/_build_info.json').read_text())
        readme = (ROOT / 'README.md').read_text()

        for major, entry in config['postgres'].items():
            self.assertEqual(entry['release_tag'], f"{entry['distribution']}-v{entry['package_version']}")
            self.assertTrue(entry['package_version'].startswith(entry['version'] + '.'))
            expected_row = f"| {entry['version']} | `{entry['distribution']}` | `{entry['package_version']}` | {vector['version']} |"
            self.assertIn(expected_row, readme, f'README row mismatch for PostgreSQL {major}')

        self.assertIn(f"POSTGRES_VERSION ?= {pg18['version']}", makefile)
        self.assertIn(f"POSTGRES_SHA256 ?= {pg18['sha256']}", makefile)
        self.assertIn(f"PGVECTOR_TAG ?= v{vector['version']}", makefile)
        self.assertIn(f"PGVECTOR_SHA256 ?= {vector['sha256']}", makefile)
        self.assertIn(f'name = "{pg18["distribution"]}"', pyproject)
        self.assertIn(f'version = "{pg18["package_version"]}"', pyproject)
        self.assertEqual(build_info, dict(pg18, pgvector_version=vector['version'], postgres_major='18'))


class PendingReleases(unittest.TestCase):
    def test_versions_missing_from_pypi_are_pending(self):
        import io
        import urllib.error
        import warnings

        errors = []

        class TrackingHTTPError(urllib.error.HTTPError):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.was_closed = False

            def close(self):
                self.was_closed = True
                super().close()

        def fake_fetch(url):
            if '/pgserver-pg17/' in url:
                return io.BytesIO(b'{}')
            error = TrackingHTTPError(url, 404, 'Not Found', {}, None)
            errors.append(error)
            raise error

        with warnings.catch_warnings():
            warnings.simplefilter('error', ResourceWarning)
            with patch.object(updater, 'fetch', side_effect=fake_fetch):
                self.assertEqual(updater.pending_majors(self.config()), ['16', '18'])
        self.assertEqual(len(errors), 2)
        self.assertTrue(all(error.was_closed for error in errors))

    def test_other_http_errors_are_not_treated_as_missing(self):
        import urllib.error
        import warnings

        closed = []

        class TrackingHTTPError(urllib.error.HTTPError):
            def close(self):
                closed.append(self.code)
                super().close()

        with warnings.catch_warnings():
            warnings.simplefilter('error', ResourceWarning)
            with patch.object(updater, 'fetch', side_effect=TrackingHTTPError('u', 503, 'down', {}, None)):
                with self.assertRaises(urllib.error.HTTPError):
                    updater.pending_majors(self.config())
        self.assertEqual(closed, [503])

    def config(self):
        return json.loads((ROOT / 'build-versions.json').read_text())


if __name__ == '__main__':
    unittest.main()
