package pgserver

import _ "embed"

//go:embed assets/linux_amd64.tar.zst
var embeddedArchive string

//go:embed assets/linux_amd64.json
var embeddedManifest string
