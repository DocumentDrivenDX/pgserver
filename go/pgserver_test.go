package pgserver

import (
	"crypto/sha256"
	"fmt"
	"strings"
	"testing"
)

func TestEmbeddedArchive(t *testing.T) {
	data := Archive()
	if digest := fmt.Sprintf("%x", sha256.Sum256(data)); digest != SHA256() {
		t.Fatalf("archive SHA-256 is %s, manifest says %s", digest, SHA256())
	}
	if !strings.HasPrefix(Version(), "18.") {
		t.Fatalf("unexpected PostgreSQL version %q", Version())
	}
}
