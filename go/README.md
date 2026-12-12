# PostgreSQL 18 archives for Go

`github.com/DocumentDrivenDX/pgserver/go` exposes `pgserver.Archive()`,
`pgserver.SHA256()`, `pgserver.Version()`, and `pgserver.Files()`. The
archive bytes use zstd-compressed ustar. The digest is lowercase hexadecimal
SHA-256 of the compressed bytes. File paths are sorted and relative to the
installation root. Extractors must create parent directories and preserve
the executable modes on `bin/initdb` and `bin/postgres`. Truss owns extraction
and server lifecycle.

The module supports Linux amd64 and arm64 with glibc and zlib, and macOS 14+
arm64. It has no Go dependencies or cgo. The archive includes the server,
`initdb`, libpq for `initdb`, the PL/pgSQL and Snowball libraries, PostgreSQL's
bootstrap and configuration files, and time-zone and built-in stop-word data.
It is intended for the C locale and UTF-8. Client tools, additional extensions
including pgvector, optional encoding conversion modules, translated messages,
and development files are omitted. The module carries the fork's Apache-2.0
license and notice and the wheel's PostgreSQL and pgvector notices.

## Generate and check

These measurements use the CPython 3.11 wheels from the [PostgreSQL 18.6 wheel
release](https://github.com/DocumentDrivenDX/pgserver/releases/tag/pg18.6-pgv0.8.6-r2).
The selected wheels are Python distribution version `18.6.1` and report server
version `18.6`. The release's `SHA256SUMS` file has digest
`b192171fed9c463e57605903de03c164722a440cd4eae9dacc50fafe5806841f`.

| Build target | Files | Compressed bytes |
| --- | ---: | ---: |
| Linux amd64 | 631 | 4,385,871 |
| Linux arm64 | 631 | 4,253,713 |
| macOS arm64 | 631 | 3,687,683 |
| Total | | 12,327,267 |

From the repository root, put the three release wheels and their trusted
`SHA256SUMS` in a directory under your home folder. The packager verifies each
wheel against the matching checksum, then copies selected bytes from it.
Packaging fixes archive ordering, modes, ownership, timestamps and compression
parameters. Use the same zstd version for byte-for-byte reproduction
(`1.6.0` for the measurements above).

```sh
wheel_dir="$HOME/.cache/pgserver-go/wheels"
for wheel in "$wheel_dir/"*.whl; do
  python3 scripts/package-go-archive.py "$wheel" "$wheel_dir/SHA256SUMS"
done
python3 scripts/test-go-archives.py
(cd go && CGO_ENABLED=0 go test ./...)
```

The archive check uses GNU `readelf` for ELF and `otool` or `llvm-otool` for
Mach-O. The live test requires an unprivileged Linux amd64 user with
`bubblewrap`, glibc and user namespaces. It mounts the unpacked archive and
only the host shell and explicit host libraries into an otherwise empty
sandbox. It uses a private Unix socket, creates a database, exercises
PL/pgSQL and Snowball, shuts down the server, and prints the external
libraries observed by the glibc loader. The following libraries loaded during the test.

- System loader and libraries
  `ld-linux-x86-64.so.2`, `libc.so.6`, `libdl.so.2`, `libm.so.6`,
  `libpthread.so.0`, `librt.so.1`, and `libz.so.1`.
- Shell libraries `libncursesw.so.6` and `libreadline.so.8` on the test host.

The isolated C locale works even
when `initdb` warns that the sandbox has no `locale` utility. Linux arm64
and macOS arm64 were checked for archive paths and library references and
have not run. The macOS check confirms the presence of the wheel's signature
load commands. Native signature verification and runtime testing are release
steps.

## Release layout and downloads

Keep generated archives and manifests under the ignored `go/assets/` directory.
Following Truss ADR-013 D3, force-add that directory in a detached release
commit based on the reviewed source commit. Only the owner-approved module
tag, of the form `go/v<semver>` (for example, `go/v0.1.0`), should point to
that release commit. Build assets locally before testing the source checkout.
The Go proxy distributes a zip for the entire module version, so every user
downloads all three archives once per version, about 12.3 MB of archive data.
Each binary embeds only its target archive. [Go modules reference](https://go.dev/ref/mod#module-zip-files)

## macOS signing

The wheel supplies ad hoc signatures. On a macOS release runner, verify
the wheel and extract the five selected Mach-O files preserving their
relative paths. Sign `lib/libpq.5.dylib`, `lib/postgresql/plpgsql.dylib`,
and `lib/postgresql/dict_snowball.dylib` first, then `bin/initdb` and
`bin/postgres`. Use the same Developer ID Application identity for all five,
with a secure timestamp, and enable hardened runtime for the executables
(`codesign --force --sign "$identity" --timestamp --options runtime` for
each executable). Stage the signed files in a trusted directory and pass it
to the packager with `--signed-macos-dir`. The packager verifies each signed
file with `codesign --verify --strict` and computes the digest over the
resulting archive. Test the exact packaged tree on macOS and retain that
signed input for reproduction, since signing with a fresh secure timestamp
changes the input bytes. The distributing application or installer can be
submitted to Apple's notarization service. [Apple code signing guide](https://developer.apple.com/library/archive/technotes/tn2206/_index.html)
[Apple notarization guide](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution)
