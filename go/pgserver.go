// Package pgserver provides a reduced PostgreSQL installation as an embedded zstd tar archive.
package pgserver

import "encoding/json"

type archiveManifest struct {
	Version string
	SHA256  string
}

var manifest = func() archiveManifest {
	var m archiveManifest
	if err := json.Unmarshal([]byte(embeddedManifest), &m); err != nil {
		panic("pgserver: invalid embedded manifest: " + err.Error())
	}
	return m
}()

// Archive returns a copy of the compressed archive for the build target.
func Archive() []byte { return []byte(embeddedArchive) }

// SHA256 returns the lowercase hexadecimal SHA-256 of the compressed archive.
func SHA256() string { return manifest.SHA256 }

// Version returns the PostgreSQL server version, such as "18.6".
func Version() string { return manifest.Version }
