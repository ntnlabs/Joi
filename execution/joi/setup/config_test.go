package main

import (
	"os"
	"os/user"
	"path/filepath"
	"strconv"
	"syscall"
	"testing"
	"time"
)

// The tests run as an ordinary user, so "root" in the real tool is the test user here:
// a planted symlink sits in a directory the test user owns, like joi's directories.

func owner(t *testing.T, path string) (os.FileMode, int, int) {
	t.Helper()
	fi, err := os.Lstat(path)
	if err != nil {
		t.Fatalf("lstat %s: %v", path, err)
	}
	if fi.Mode()&os.ModeSymlink != 0 {
		t.Fatalf("%s is still a symlink", path)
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

func ownGroup(t *testing.T) string {
	t.Helper()
	g, err := user.LookupGroupId(strconv.Itoa(os.Getgid()))
	if err != nil {
		t.Skipf("own group not resolvable: %v", err)
	}
	return g.Name
}

func backups(t *testing.T, path string) []string {
	t.Helper()
	m, err := filepath.Glob(path + ".bak.*")
	if err != nil {
		t.Fatal(err)
	}
	return m
}

func TestWriteGivesExactModeAndOwnerWhateverWasThere(t *testing.T) {
	path := filepath.Join(t.TempDir(), "joi-api")
	writeWithMode(t, path, "A=1\n", 0644) // left world-readable by the old writer
	if err := writeFileSafe(path, []byte("A=2\n"), 0640, "", ownGroup(t)); err != nil {
		t.Fatal(err)
	}
	mode, uid, gid := owner(t, path)
	if mode != 0640 || uid != os.Getuid() || gid != os.Getgid() {
		t.Errorf("got mode %o uid %d gid %d, want 640 %d %d", mode, uid, gid, os.Getuid(), os.Getgid())
	}
	if got := readFile(t, path); got != "A=2\n" {
		t.Errorf("content %q", got)
	}
}

func TestWriteNewFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "mesh-policy.json")
	if err := writeFileSafe(path, []byte("{}\n"), 0600, "", ""); err != nil {
		t.Fatal(err)
	}
	if mode, _, _ := owner(t, path); mode != 0600 {
		t.Errorf("mode %o, want 600", mode)
	}
}

func TestWriteUnknownGroupFailsAndWritesNothing(t *testing.T) {
	path := filepath.Join(t.TempDir(), "joi-api")
	writeWithMode(t, path, "A=1\n", 0640)
	if err := writeFileSafe(path, []byte("A=2\n"), 0640, "", "no-such-group-for-joi-tests"); err == nil {
		t.Fatal("want an error for an unknown group")
	}
	if got := readFile(t, path); got != "A=1\n" {
		t.Errorf("target changed to %q", got)
	}
	if _, err := os.Lstat(path + ".tmp"); !os.IsNotExist(err) {
		t.Errorf("tmp file left behind (%v)", err)
	}
}

func TestWriteNeverWritesThroughAPlantedTmp(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "mesh-policy.json")
	victim := filepath.Join(dir, "victim")
	writeWithMode(t, victim, "VICTIM\n", 0644)
	if err := os.Symlink(victim, path+".tmp"); err != nil {
		t.Fatal(err)
	}
	if err := writeFileSafe(path, []byte("{}\n"), 0600, "", ""); err != nil {
		t.Fatal(err)
	}
	if got := readFile(t, victim); got != "VICTIM\n" {
		t.Errorf("victim overwritten with %q", got)
	}
	if got := readFile(t, path); got != "{}\n" {
		t.Errorf("content %q", got)
	}
}

func TestWriteReplacesASymlinkAtTheTarget(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "mesh-policy.json")
	victim := filepath.Join(dir, "victim")
	writeWithMode(t, victim, "VICTIM\n", 0644)
	if err := os.Symlink(victim, path); err != nil {
		t.Fatal(err)
	}
	if err := writeFileSafe(path, []byte("{}\n"), 0600, "", ""); err != nil {
		t.Fatal(err)
	}
	if got := readFile(t, victim); got != "VICTIM\n" {
		t.Errorf("victim overwritten with %q", got)
	}
	if mode, _, _ := owner(t, path); mode != 0600 { // owner() fails if path is still a symlink
		t.Errorf("mode %o, want 600", mode)
	}
}

func TestSwappedDirectoryIsRefused(t *testing.T) {
	base := t.TempDir() // owned by the test user, like /var/lib/joi is by joi
	elsewhere := filepath.Join(base, "elsewhere")
	if err := os.Mkdir(elsewhere, 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(elsewhere, filepath.Join(base, "policy")); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(base, "policy", "mesh-policy.json")
	if err := writeFileSafe(path, []byte("{}\n"), 0600, "", ""); err == nil {
		t.Fatal("want an error: the directory is a symlink in a directory others can change")
	}
	if _, err := os.Lstat(filepath.Join(elsewhere, "mesh-policy.json")); !os.IsNotExist(err) {
		t.Errorf("file written through the swapped directory (%v)", err)
	}
	if _, err := readFileSafe(path); err == nil {
		t.Error("read through the swapped directory")
	}
	if err := backupFileSafe(path); err == nil {
		t.Error("backup through the swapped directory")
	}
}

func TestReadRefusesASymlinkedFile(t *testing.T) {
	dir := t.TempDir()
	secret := filepath.Join(dir, "secret")
	writeWithMode(t, secret, "SECRET\n", 0600)
	path := filepath.Join(dir, "mesh-policy.json")
	if err := os.Symlink(secret, path); err != nil {
		t.Fatal(err)
	}
	if _, err := readFileSafe(path); err == nil {
		t.Fatal("read through a symlinked file")
	}
	if err := backupFileSafe(path); err == nil {
		t.Fatal("backed up through a symlinked file")
	}
	if b := backups(t, path); len(b) != 0 {
		t.Errorf("backup written: %v", b)
	}
}

func TestPlantedFIFODoesNotHang(t *testing.T) {
	path := filepath.Join(t.TempDir(), "mesh-policy.json")
	if err := syscall.Mkfifo(path, 0644); err != nil {
		t.Skipf("mkfifo: %v", err)
	}
	done := make(chan error, 1)
	go func() { _, err := readFileSafe(path); done <- err }()
	select {
	case err := <-done:
		if err == nil {
			t.Error("read a FIFO as a file")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("readFileSafe hung on a FIFO")
	}
}

func TestReadMissingFileIsNotExist(t *testing.T) {
	path := filepath.Join(t.TempDir(), "nope")
	if _, err := readFileSafe(path); !os.IsNotExist(err) {
		t.Errorf("want a not-exist error, got %v", err)
	}
	if _, err := readDirSafe(filepath.Join(t.TempDir(), "users")); !os.IsNotExist(err) {
		t.Errorf("want a not-exist error for a missing directory, got %v", err)
	}
}

func TestBackupIsRootOnlyAndNeverFollowsAPlantedName(t *testing.T) {
	old := backupStamp
	backupStamp = func() string { return "TEST" }
	defer func() { backupStamp = old }()

	dir := t.TempDir()
	path := filepath.Join(dir, "joi-api")
	writeWithMode(t, path, "SECRET=1\n", 0640)
	if err := backupFileSafe(path); err != nil {
		t.Fatal(err)
	}
	if mode, _, _ := owner(t, path+".bak.TEST"); mode != 0600 {
		t.Errorf("backup mode %o, want 600", mode)
	}
	if got := readFile(t, path+".bak.TEST"); got != "SECRET=1\n" {
		t.Errorf("backup content %q", got)
	}

	// A symlink planted at the next backup's name is never followed: the backup fails
	pol := filepath.Join(dir, "mesh-policy.json")
	writeWithMode(t, pol, "{}\n", 0600)
	victim := filepath.Join(dir, "victim")
	writeWithMode(t, victim, "VICTIM\n", 0644)
	if err := os.Symlink(victim, pol+".bak.TEST"); err != nil {
		t.Fatal(err)
	}
	if err := backupFileSafe(pol); err == nil {
		t.Error("backup wrote through a planted name")
	}
	if got := readFile(t, victim); got != "VICTIM\n" {
		t.Errorf("victim overwritten with %q", got)
	}
}

func TestBackupOfMissingFileIsNothing(t *testing.T) {
	path := filepath.Join(t.TempDir(), "mesh-policy.json")
	if err := backupFileSafe(path); err != nil {
		t.Fatalf("missing file: %v", err)
	}
	if b := backups(t, path); len(b) != 0 {
		t.Errorf("backups %v", b)
	}
}

func TestRemoveAndMkdir(t *testing.T) {
	dir := t.TempDir()
	if err := mkdirSafe(filepath.Join(dir, "users"), 0755); err != nil {
		t.Fatal(err)
	}
	if err := mkdirSafe(filepath.Join(dir, "users"), 0755); err != nil {
		t.Fatalf("existing directory: %v", err)
	}
	path := filepath.Join(dir, "users", "x.txt")
	writeWithMode(t, path, "hi\n", 0644)
	if err := removeFileSafe(path); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		t.Errorf("not removed (%v)", err)
	}
	if err := removeFileSafe(path); err != nil {
		t.Errorf("removing a missing file: %v", err)
	}
}

func TestRootGivesFilesToJoi(t *testing.T) {
	if os.Getuid() != 0 {
		t.Skip("needs root")
	}
	if _, err := user.Lookup("joi"); err != nil {
		t.Skip("no joi user")
	}
	dir := t.TempDir()
	env := filepath.Join(dir, "joi-api")
	if err := writeEnvFile(env, []EnvLine{{Key: "A", Value: "1"}}); err != nil {
		t.Fatal(err)
	}
	pol := filepath.Join(dir, "mesh-policy.json")
	if err := writePolicyJSON(pol, map[string]any{"version": float64(1)}); err != nil {
		t.Fatal(err)
	}
	joi, _ := user.Lookup("joi")
	grp, _ := user.LookupGroup("joi")
	juid, _ := strconv.Atoi(joi.Uid)
	jgid, _ := strconv.Atoi(grp.Gid)
	if mode, uid, gid := owner(t, env); mode != 0640 || uid != 0 || gid != jgid {
		t.Errorf("env: mode %o uid %d gid %d, want 640 root:joi", mode, uid, gid)
	}
	if mode, uid, gid := owner(t, pol); mode != 0600 || uid != juid || gid != jgid {
		t.Errorf("policy: mode %o uid %d gid %d, want 600 joi:joi", mode, uid, gid)
	}
}
