package main

import (
	"errors"
	"os"
	"os/user"
	"path/filepath"
	"strconv"
	"syscall"
	"testing"
)

// owner returns the permission bits, uid and gid of path.
func owner(t *testing.T, path string) (os.FileMode, int, int) {
	t.Helper()
	fi, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat %s: %v", path, err)
	}
	st := fi.Sys().(*syscall.Stat_t)
	return fi.Mode().Perm(), int(st.Uid), int(st.Gid)
}

func writeWithMode(t *testing.T, path, content string, mode os.FileMode) {
	t.Helper()
	if err := os.WriteFile(path, []byte(content), mode); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, mode); err != nil { // exact mode, whatever the umask
		t.Fatal(err)
	}
}

func readFile(t *testing.T, path string) string {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func TestWriteEnvFileKeepsModeAndOwner(t *testing.T) {
	path := filepath.Join(t.TempDir(), "joi-api")
	writeWithMode(t, path, "A=1\n", 0640)
	_, uid0, gid0 := owner(t, path)

	if err := writeEnvFile(path, []EnvLine{{Key: "A", Value: "2"}}); err != nil {
		t.Fatal(err)
	}
	mode, uid, gid := owner(t, path)
	if mode != 0640 || uid != uid0 || gid != gid0 {
		t.Errorf("got mode %o uid %d gid %d, want 640 %d %d", mode, uid, gid, uid0, gid0)
	}
	if got := readFile(t, path); got != "A=2\n" {
		t.Errorf("content %q, want %q", got, "A=2\n")
	}
}

func TestWriteEnvFileKeepsTighterMode(t *testing.T) {
	path := filepath.Join(t.TempDir(), "joi-api")
	writeWithMode(t, path, "A=1\n", 0600)
	if err := writeEnvFile(path, []EnvLine{{Key: "A", Value: "2"}}); err != nil {
		t.Fatal(err)
	}
	if mode, _, _ := owner(t, path); mode != 0600 {
		t.Errorf("mode %o, want 600 kept", mode)
	}
}

func TestWritePolicyJSONKeepsMode(t *testing.T) {
	path := filepath.Join(t.TempDir(), "mesh-policy.json")
	writeWithMode(t, path, "{}\n", 0600)
	if err := writePolicyJSON(path, map[string]any{"version": float64(1)}); err != nil {
		t.Fatal(err)
	}
	if mode, _, _ := owner(t, path); mode != 0600 {
		t.Errorf("mode %o, want 600 kept", mode)
	}
	if got := readFile(t, path); got != "{\n  \"version\": 1\n}\n" {
		t.Errorf("content %q", got)
	}
}

func TestNewFileGetsGivenModeAndGroup(t *testing.T) {
	g, err := user.LookupGroupId(strconv.Itoa(os.Getgid()))
	if err != nil {
		t.Skipf("own group not resolvable: %v", err)
	}
	path := filepath.Join(t.TempDir(), "joi-api")
	if err := writeFileKeepPerms(path, []byte("A=1\n"), 0640, "", g.Name); err != nil {
		t.Fatal(err)
	}
	mode, uid, gid := owner(t, path)
	if mode != 0640 || uid != os.Getuid() || gid != os.Getgid() {
		t.Errorf("got mode %o uid %d gid %d, want 640 %d %d", mode, uid, gid, os.Getuid(), os.Getgid())
	}
}

func TestNewFileUnknownGroupFailsAndWritesNothing(t *testing.T) {
	path := filepath.Join(t.TempDir(), "joi-api")
	err := writeFileKeepPerms(path, []byte("A=1\n"), 0640, "", "no-such-group-for-joi-tests")
	if err == nil {
		t.Fatal("want an error for an unknown group")
	}
	for _, p := range []string{path, path + ".tmp"} {
		if _, err := os.Stat(p); !errors.Is(err, os.ErrNotExist) {
			t.Errorf("%s exists after a failed write (%v)", filepath.Base(p), err)
		}
	}
}

func TestStaleWorldReadableTmpIsNotReused(t *testing.T) {
	path := filepath.Join(t.TempDir(), "joi-api")
	writeWithMode(t, path, "A=1\n", 0640)
	writeWithMode(t, path+".tmp", "LEFT OVER\n", 0644) // from a crash of the old writer
	if err := writeEnvFile(path, []EnvLine{{Key: "A", Value: "2"}}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path + ".tmp"); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("tmp file left behind (%v)", err)
	}
	if mode, _, _ := owner(t, path); mode != 0640 {
		t.Errorf("mode %o, want 640", mode)
	}
	if got := readFile(t, path); got != "A=2\n" {
		t.Errorf("content %q", got)
	}
}
