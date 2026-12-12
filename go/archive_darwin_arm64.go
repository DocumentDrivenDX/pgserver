package pgserver

import _ "embed"

//go:embed assets/darwin_arm64.tar.zst
var embeddedArchive string

//go:embed assets/darwin_arm64.json
var embeddedManifest string
