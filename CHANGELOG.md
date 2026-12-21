# Changelog

## Unreleased
- Run `PostgresServer.psql()` with `ON_ERROR_STOP=1`, so a failed SQL statement raises
  `subprocess.CalledProcessError` instead of returning successfully with the error only on stderr.
- Raise the `pg_ctl start` subprocess timeout from 10 s to 120 s, so a slow start no longer
  raises before `pg_ctl -w`'s own ~60 s startup wait completes.
- Pin exact data-directory matching for leftover-server cleanup in regression tests: a server
  on a prefix-similar directory (e.g. `/tmp/pg-example-old`) is never killed as a leftover of
  `/tmp/pg-example`.
- Record the cleanup behavior changed in PR #8: calls to `get_server()` that were never closed
  used to keep their server running until process exit; the server now stops when the last
  handle closes.
- Keep shared PostgreSQL servers usable until the last handle closes, and discard
  stale handle PIDs left by killed processes during cleanup.
- Pending PyPI / GitHub Release tags for `pgserver-pg17` (`17.12.0`) and `pgserver-pg16` (`16.16.0`).
- Align `release_tag` metadata with `pgserver-pgNN-vX.Y.Z`, validate it in the release workflow,
  fail closed if a README version row is missing in `scripts/update-postgres.py`, and close
  `HTTPError` responses cleanly in `pending_majors`.
- Refresh README, CHANGELOG, and NOTICE files, and optimize `tests/test_pgserver.py` (session
  template `pgdata`, SQLAlchemy engine/connection disposal, and `spawn` multiprocessing).
- Fix `src/pgserver/_commands.py` to use `removesuffix('.exe')` so `ecpg`, `pg_restore`, and
  `pg_upgrade` are exported without truncation.

## 18.7.0
- Published `pgserver-pg18` `18.7.0` (PostgreSQL 18.7, pgvector 0.8.6) to PyPI and GitHub Releases
  (`pgserver-pg18-v18.7.0`) for Linux x86_64/aarch64 and macOS arm64, CPython 3.11-3.14, with
  build provenance attestations.
- Automated reduced PostgreSQL 18 embedded Go archive builds in the release workflow
  (`github.com/DocumentDrivenDX/pgserver/go`, tag `go/v0.1.1` for PostgreSQL 18.7).
- PRs run Linux-only CI; macOS wheels are built only by the release workflow.

## 18.6.1 / 17.11.1 / 16.15.1
- GitHub Release wheels for PostgreSQL 18.6, 17.11 and 16.15 with pgvector 0.8.6
  (Linux x86_64/aarch64, macOS arm64, CPython 3.10-3.13). Tags `pg18.6-pgv0.8.6-r2`,
  `pg17.11-pgv0.8.6-r1`, `pg16.15-pgv0.8.6-r1`.
- Added reduced PostgreSQL 18.6 embedded Go archives (`github.com/DocumentDrivenDX/pgserver/go`,
  tag `go/v0.1.0`).
