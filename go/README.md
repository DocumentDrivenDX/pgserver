# PostgreSQL 18 archives for Go

`github.com/DocumentDrivenDX/pgserver/go` exposes `pgserver.Archive()`,
`pgserver.SHA256()` and `pgserver.Version()`. The archive is a
zstd-compressed ustar, and the digest is the lowercase hexadecimal SHA-256
of the compressed bytes. Extractors must create parent directories and
preserve the executable modes on `bin/initdb` and `bin/postgres`. Truss owns
extraction and server lifecycle.

The module supports Linux amd64 and arm64 with glibc and zlib, and macOS 14+
arm64. It has no Go dependencies or cgo. The archive includes the server,
`initdb`, libpq, the PL/pgSQL and Snowball libraries, PostgreSQL's bootstrap
and configuration files, and time-zone and built-in stop-word data. It is
intended for the C locale and UTF-8. Client tools, additional extensions,
optional encoding conversion modules, translated messages and development
files are omitted.

The module carries the fork's [Apache-2.0 license](LICENSE) and [notice](NOTICE),
the [PostgreSQL license](licenses/PostgreSQL.txt), and the bundled components'
[third-party notices](licenses/THIRD-PARTY.txt). The third-party file uses the
verified PostgreSQL 18.6 source and the upstream licenses referenced there.
The audit searched copyright, licence, permission and provenance terms in
source files and headers, then checked build inputs, platform-specific
fallbacks and symbols in the wheel binaries. Snowball's license comes from
the revision named in the PostgreSQL source.

## Generate and check

Use the three CPython 3.11 wheels from the
[PostgreSQL 18.6 wheel release](https://github.com/DocumentDrivenDX/pgserver/releases/tag/pg18.6-pgv0.8.6-r2).
The wheels use distribution version `18.6.1` and report server version
`18.6`. The [packager](../scripts/package-go-archive.py) pins the three wheel
names and SHA-256 digests in source. It can also cross-check the release's
`SHA256SUMS`. It verifies the module's PostgreSQL license against the wheel
and checks the digest of the audited third-party notices file.

| Build target | Files | Compressed bytes | Archive SHA-256 |
| --- | ---: | ---: | --- |
| Linux amd64 | 631 | 4,385,871 | `c134a40c4ae9ab1fff7a41445acd37aa2ab82938dd221a27effb69ec2844db80` |
| Linux arm64 | 631 | 4,253,713 | `5f8feab9970dfa567b1b6fb1914c3b234110c8f42698ab72f62c5a75e7aa6cb9` |
| macOS arm64 | 631 | 3,687,683 | `fc16a9d470a2c64466d3e6b9d8a7d398e12387a8d7d7da2a784038c57270dcb2` |

Put the three wheels in a directory under your home folder. Run from the
repository root with Python and zstd. Packaging fixes archive ordering,
modes, ownership, timestamps and compression parameters. Use the same zstd
version for byte-for-byte reproduction (`1.6.0` for the table above).

```sh
wheel_dir="$HOME/.cache/pgserver-go/wheels"
for wheel in "$wheel_dir/"*.whl; do
  python3 scripts/package-go-archive.py "$wheel"
done
python3 scripts/test-go-archives.py "$wheel_dir"
(cd go && CGO_ENABLED=0 go test ./...)
```

The archive test verifies the native archive's digest, file list, contents
and library references. ELF checks use `readelf` or `llvm-readelf`. Mach-O
checks use `otool` or `llvm-otool`. Run the test as an unprivileged user. It
starts the native server on a private Unix socket, creates a database and
runs PL/pgSQL and Snowball queries using the matching wheel's `psql`, then
checks for clean shutdown. The test-only `psql` stays outside the archive.
Use `--all` with both inspection tools to check the two foreign archives
without starting their servers.

## Release layout and downloads

Keep generated archives and metadata under the ignored `go/assets/`
directory. Following Truss ADR-013 D3, force-add that directory in a detached
release commit based on the reviewed source commit. Only the owner-approved
module tag, of the form `go/v<semver>` (for example, `go/v0.1.0`), should
point to that release commit. Build assets locally before testing the source
checkout. The Go proxy distributes a zip for the entire module version, so
every user downloads all three archives once per version, about 12.3 MB of
archive data. Each binary embeds only its target archive.
[Go modules reference](https://go.dev/ref/mod#module-zip-files)

## macOS signatures

The packager preserves the wheel's ad hoc signatures on `bin/initdb`,
`bin/postgres`, `lib/libpq.5.dylib`, `lib/postgresql/plpgsql.dylib` and
`lib/postgresql/dict_snowball.dylib`. These signatures worked for ordinary
command-line use in native testing. Developer ID signing is deferred until
a certificate is available.
