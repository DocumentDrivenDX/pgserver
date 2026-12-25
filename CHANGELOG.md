# Changelog

## Unreleased
- Apply the most conservative cleanup mode (None, then `stop`, then `delete`) among handles in one
  process too, as between processes: the first handle's mode no longer wins.
- Return from `stop` cleanup only after the postmaster process has exited: `pg_ctl -w stop`
  reports success once `postmaster.pid` is removed, which happens shortly before the process
  exits. Cleanup now waits up to 10 s for the exit and raises `RuntimeError` on timeout.
- Treat handles registered by older releases as dead: an entry in the global handle list that
  is a bare PID (the format used before create_time was stored alongside it) no longer counts
  as a live process during cleanup, and such stale entries are refreshed when the owning
  process registers again. create_time comparisons now tolerate a 60-second drift, so a system
  clock step (NTP, VM resume) cannot make a live server look dead.
- Keep data another process asked to keep: each handle records its cleanup mode in
  `PGDATA/.cleanup_mode` (None, then `stop`, then `delete`, most conservative wins) and the
  last handle to close applies the more conservative of its own mode and the recorded one, so a
  `delete` handle exiting last no longer removes PGDATA created by a `cleanup_mode=None`
  process. A malformed file keeps the data.
- Report the original startup error when the server log cannot be read: if `pg_ctl start`
  fails or times out and PGDATA's log file is missing, unreadable, or not UTF-8, the logged
  output now includes a `<log unreadable: ...>` note instead of raising a second exception
  (`FileNotFoundError` and similar) that hid the real `CalledProcessError`/`TimeoutExpired`.
- Stop treating `pg_dump` like `initdb` and `pg_ctl`: only `initdb` and `pg_ctl` require a
  data directory and get `-D` prepended. Passing `pgdata` to `pg_dump` is now rejected with an
  assertion instead of failing inside `pg_dump`, which has no `-D` option, so calls such as
  `pgserver.pg_dump(["--version"])` work.
- Export `pgserver.POSTGRES_BIN_PATH` again: the attribute documented in UPSTREAM-README as
  part of the caller API is re-exported from the package (`src/pgserver/__init__.py`), so
  `import pgserver; pgserver.POSTGRES_BIN_PATH` works instead of raising `AttributeError`.
- Keep PGDATA when delete cleanup cannot stop the server: if `pg_ctl stop` fails and the
  postmaster or its backends are still running after the terminate/kill fallback, cleanup
  (delete mode only) now waits briefly for those processes, kills any survivors, and otherwise
  keeps the data directory with a warning instead of deleting it underneath live PostgreSQL
  processes. Processes that have exited but are not yet reaped do not count as survivors.
  Known limitation: If the postmaster has already exited (reaped or not) while its
  backends are still alive, delete cleanup can still remove PGDATA; an unreaped
  postmaster by itself does not block deletion.
- Include the server's port in the unix-socket connection URI returned by `get_uri`
  (`...?host=<socket-dir>&port=<port>`), so clients connect to this server's socket
  (.s.PGSQL.<port>) instead of the default-port socket when the server does not run on
  port 5432. TCP URIs are unchanged.
- Verify postmaster process identity before trusting `postmaster.pid`: trust only a live
  process named `postgres` whose working directory is PGDATA, or whose `-D` argument is when the
  working directory is unreadable, as when running as root (start-time lines are ignored,
  so clock steps cannot cause a healthy server to be discarded); a pid provably reused by an
  unrelated process is no longer attached to or signalled and its stale pid file is removed so
  a fresh server starts instead of failing with "lock file already exists", while a process
  whose identity cannot be read (e.g. `AccessDenied`) leaves the file alone.
- Bound the readiness wait loop after `pg_ctl start` with a 120 s timeout.
- Refuse root startup instead of widening ancestor directory permissions: when the server's
  system user cannot reach the data directory or the PostgreSQL binary directory, startup now
  fails with an error naming the directory that blocks access, rather than adding read and
  traverse bits to every parent up to the filesystem root. Root users with a private ancestor
  directory (e.g. a 0700 home or `/run/user/0`) now get an error instead of a permission change. Root
  users must therefore also install the package where the `pgserver` user can reach it (for
  example not under `/root`).
- Fall back to a private socket directory when the runtime location is unreachable as root: if
  the long-path fallback directory sits under an ancestor the server's user cannot traverse,
  the trust socket moves into a fresh directory under `/tmp` (mode `0700`,
  owned by the server's user) instead of refusing startup or widening any parent. The directory
  is created under `/tmp` and removed after the server stops or fails to start.
- Keep the long-path trust socket private to the server's user: the fallback socket directory
  is created with mode `0700` (and owned by the server's system user when running as root,
  instead of mode `0777`), and the server starts with `unix_socket_permissions=0700`, so the
  socket is no longer reachable by other local users. An already-running server keeps its
  previous socket permissions until it is restarted.
- Run `PostgresServer.psql()` with `-X` and `ON_ERROR_STOP=1`, so a failed statement raises
  instead of being swallowed (a user startup file such as psqlrc cannot turn error handling back off).
- Raise the `pg_ctl start` subprocess timeout from 10 s to 120 s, so it no longer fires before
  `pg_ctl -w`'s own startup wait (60 s by default) elapses.
- Pin exact data-directory matching for leftover-server cleanup in regression tests: a server
  on a prefix-similar directory (e.g. `/tmp/pg-example-old`) is never killed as a leftover of
  `/tmp/pg-example`.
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
- Raise a clear error when root startup needs a missing system user on macOS: macOS has no
  `useradd`, so instead of failing with a bare `FileNotFoundError`, startup now reports that
  pgserver cannot create the account automatically and asks the operator to create the `pgserver`
  user first. Non-macOS behavior is unchanged.
- Percent-encode the database name in the connection URIs returned by `get_uri`:
  names containing reserved characters such as spaces, `?`, `%` or `#` were previously placed
  into the URI unencoded, breaking it or changing its meaning; they are now quoted
  (`quote(database, safe="")`) and round-trip back to the original name through standard URL
  parsing.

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
