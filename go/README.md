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
verified PostgreSQL 18.7 source and the upstream licenses referenced there.
The audit searched copyright, licence, permission and provenance terms in
source files and headers, then checked build inputs, platform-specific
fallbacks and symbols in the wheel binaries. Snowball's license comes from
the revision named in the PostgreSQL source. When preparing a new PostgreSQL
minor release, re-audit `go/licenses/THIRD-PARTY.txt` against the new source
and update `THIRD_PARTY_SHA256` in `scripts/package-go-archive.py` before
tagging `pgserver-pg18-vX.Y.Z`.

## Generate and check

For every PostgreSQL 18 release (`pgserver-pg18-vX.Y.Z`), `.github/workflows/release.yml`
builds the three Go archives (`linux_amd64`, `linux_arm64`, `darwin_arm64`) and
their `.json` manifests from the three CPython 3.11 wheels it just produced,
checks all three with `scripts/test-go-archives.py --all` and `go test`, and
attaches `*.tar.zst`, `*.json`, and `SHA256SUMS` to the GitHub Release.

The [packager](../scripts/package-go-archive.py) reads the three CPython 3.11
wheel filenames and SHA-256 digests from the release's `SHA256SUMS` file rather
than hardcoding release constants in source. It verifies each wheel against
`SHA256SUMS`, checks the module's `PostgreSQL.txt` against the wheel, verifies
the SHA-256 of `go/licenses/THIRD-PARTY.txt`, and requires `THIRD-PARTY.txt`
to name the wheel's PostgreSQL version.

To reproduce or check the archives locally, put the three CPython 3.11 wheels
and `SHA256SUMS` from the release in one directory and run from the repository
root with Python, zstd, and Go:

```sh
wheel_dir="$HOME/.cache/pgserver-go/wheels"
python3 scripts/package-go-archive.py "$wheel_dir"
python3 scripts/test-go-archives.py "$wheel_dir"
(cd go && CGO_ENABLED=0 go test ./...)
```

Packaging fixes archive ordering, modes, ownership, timestamps and compression
parameters (`zstd --quiet --single-thread -19`). Use the same zstd version for
byte-for-byte reproduction.

The archive test verifies the native archive's digest, file list, contents
and library references. ELF checks use `readelf` or `llvm-readelf`. Mach-O
checks use `otool` or `llvm-otool`. Run the test as an unprivileged user. It
starts the native server on a private Unix socket, creates a database and
runs PL/pgSQL and Snowball queries using the matching wheel's `psql`, then
checks for clean shutdown. The test-only `psql` stays outside the archive.
Pass `--all` with both inspection tools installed to check the two foreign
archives without starting their servers.

## Release layout and manual Go module tagging

Keep generated archives and metadata under the ignored `go/assets/`
directory on `main`. Following Truss ADR-013 D3, committing `go/assets/` and
pushing the Go module tag (`go/v<semver>`, for example `go/v0.1.1`) stays a
manual owner step on a detached release commit based on the reviewed source
commit. Only the module tag points to that detached commit; never push it to
`main`.

After the `pgserver-pg18-vX.Y.Z` release workflow finishes and publishes the
GitHub Release, run the following exact steps from a clean checkout:

1. Check out the tagged source commit on a detached HEAD:

   ```sh
   RELEASE_TAG=pgserver-pg18-v18.7.0
   GO_TAG=go/v0.1.1
   git fetch origin --tags
   git checkout --detach "$RELEASE_TAG"
   git status --short
   ```

2. Download `SHA256SUMS`, the six Go archive files, and the three CPython 3.11
   wheels from the GitHub Release, verify all checksums, and copy the archives
   into `go/assets/`:

   ```sh
   stage="$HOME/.cache/pgserver-go/$RELEASE_TAG"
   rm -rf "$stage" go/assets
   mkdir -p "$stage" go/assets
   gh release download "$RELEASE_TAG" -R DocumentDrivenDX/pgserver -D "$stage" \
     --pattern 'SHA256SUMS' \
     --pattern '*cp311*.whl' \
     --pattern '*.tar.zst' \
     --pattern '*.json'
   grep -E ' (.*cp311.*\.whl|.*\.(tar\.zst|json))$' "$stage/SHA256SUMS" > "$stage/GO_SHA256SUMS"
   test "$(wc -l < "$stage/GO_SHA256SUMS")" -eq 9
   (cd "$stage" && sha256sum -c GO_SHA256SUMS)
   cp "$stage"/*.tar.zst "$stage"/*.json go/assets/
   ```

3. Verify the downloaded archives against the wheels and test the Go module
   (add `--all` if both `readelf`/`llvm-readelf` and `otool`/`llvm-otool` are
   installed):

   ```sh
   python3 scripts/test-go-archives.py "$stage" --assets go/assets
   (cd go && CGO_ENABLED=0 go test -v ./...)
   (cd go && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build ./...)
   (cd go && CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build ./...)
   (cd go && CGO_ENABLED=0 GOOS=darwin GOARCH=arm64 go build ./...)
   ```

4. Force-add only the six asset files, confirm the staged list, commit on the
   detached HEAD, and create the annotated Go module tag:

   ```sh
   git add -f go/assets/*.tar.zst go/assets/*.json
   git status --short
   git commit -m "Package PostgreSQL Go archives for $RELEASE_TAG"
   git tag -a "$GO_TAG" -m "Release $GO_TAG from $RELEASE_TAG"
   ```

5. Push only the Go module tag, then switch back to `main` and remove the
   untracked local assets:

   ```sh
   git push origin "$GO_TAG"
   git checkout main
   rm -rf go/assets
   ```

The Go proxy distributes a zip for the entire module version, so every user
downloads all three archives once per version, about 12.3 MB of archive data.
Each binary embeds only its target archive.
[Go modules reference](https://go.dev/ref/mod#module-zip-files)

## macOS signatures

The packager preserves the wheel's ad hoc signatures on `bin/initdb`,
`bin/postgres`, `lib/libpq.5.dylib`, `lib/postgresql/plpgsql.dylib` and
`lib/postgresql/dict_snowball.dylib`. These signatures worked for ordinary
command-line use in native testing. Developer ID signing is deferred until
a certificate is available.
