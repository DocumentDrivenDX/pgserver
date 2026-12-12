package pgserver

import (
	"crypto/sha256"
	"fmt"
	"slices"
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
	files := Files()
	if !slices.IsSorted(files) || !slices.Contains(files, "bin/initdb") || !slices.Contains(files, "bin/postgres") {
		t.Fatal("incomplete or unsorted archive manifest")
	}
	files[0] = "changed"
	if Files()[0] == files[0] {
		t.Fatal("Files exposed mutable embedded metadata")
	}
}
