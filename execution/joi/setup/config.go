package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// --- Env file ---

type EnvLine struct {
	Raw       string // preserved verbatim for non-key lines
	Key       string // empty for plain comments/blanks
	Value     string
	Commented bool // true = #KEY=VALUE
}

var envKeyRe = regexp.MustCompile(`^#?([A-Z][A-Z0-9_]*)=(.*)$`)

func loadEnvFile(path string) ([]EnvLine, error) {
	data, err := readFileSafe(path)
	if err != nil {
		return nil, fmt.Errorf("read env file: %w", err)
	}
	var lines []EnvLine
	for _, raw := range strings.Split(string(data), "\n") {
		m := envKeyRe.FindStringSubmatch(raw)
		if m != nil {
			commented := strings.HasPrefix(raw, "#")
			lines = append(lines, EnvLine{
				Raw:       raw,
				Key:       m[1],
				Value:     m[2],
				Commented: commented,
			})
		} else {
			lines = append(lines, EnvLine{Raw: raw})
		}
	}
	return lines, nil
}

func writeEnvFile(path string, lines []EnvLine) error {
	var buf strings.Builder
	for i, l := range lines {
		if l.Key != "" {
			if l.Commented {
				buf.WriteString("#" + l.Key + "=" + l.Value)
			} else {
				buf.WriteString(l.Key + "=" + l.Value)
			}
		} else {
			buf.WriteString(l.Raw)
		}
		if i < len(lines)-1 {
			buf.WriteByte('\n')
		}
	}
	// Ensure trailing newline
	s := buf.String()
	if !strings.HasSuffix(s, "\n") {
		s += "\n"
	}
	// Holds the HMAC secret. Always 640 root:joi: joi-api reads it for her tamper check
	return writeFileSafe(path, []byte(s), 0640, "", "joi")
}

// --- Safe file access ---
//
// joi-setup runs as root, but /var/lib/joi belongs to the joi user, and joi-api (the most
// exposed part of Joi) runs as that user. So root must never follow a symlink another
// user could have planted, or it could be tricked into reading, writing or chowning any
// file on the machine. Every path is opened one directory at a time; a symlink is
// followed only inside a directory that root owns and nobody else can write. Files are
// then opened relative to their directory, with O_NOFOLLOW.

// openDirSafe opens the absolute directory dir for the *at calls below. Errors are
// *os.PathError, so os.IsNotExist works on them.
func openDirSafe(dir string) (int, error) {
	if !filepath.IsAbs(dir) {
		return -1, &os.PathError{Op: "open", Path: dir, Err: syscall.EINVAL}
	}
	fd, err := syscall.Open("/", syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_CLOEXEC, 0)
	if err != nil {
		return -1, &os.PathError{Op: "open", Path: "/", Err: err}
	}
	for _, name := range strings.Split(filepath.Clean(dir), "/") {
		if name == "" {
			continue
		}
		next, err := syscall.Openat(fd, name, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0)
		if err == syscall.ELOOP || err == syscall.ENOTDIR {
			// A symlink (or not a directory at all): follow it only where root put it
			if !rootOnlyDir(fd) {
				syscall.Close(fd)
				return -1, &os.PathError{Op: "open", Path: dir, Err: fmt.Errorf("%q is a symlink or not a directory, in a directory other users can change", name)}
			}
			next, err = syscall.Openat(fd, name, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_CLOEXEC, 0)
		}
		syscall.Close(fd)
		if err != nil {
			return -1, &os.PathError{Op: "open", Path: dir, Err: err}
		}
		fd = next
	}
	return fd, nil
}

// rootOnlyDir reports whether the open directory fd is owned by root and writable by
// nobody else, so any symlink in it was put there by root.
func rootOnlyDir(fd int) bool {
	var st syscall.Stat_t
	if err := syscall.Fstat(fd, &st); err != nil {
		return false
	}
	return st.Uid == 0 && st.Mode&0o022 == 0
}

// openFileSafe opens the regular file path for reading, refusing a symlink at the file
// and in directories other users can change.
func openFileSafe(path string) (*os.File, error) {
	dfd, err := openDirSafe(filepath.Dir(path))
	if err != nil {
		return nil, err
	}
	defer syscall.Close(dfd)
	// O_NONBLOCK: a FIFO planted under the name must not hang joi-setup (no effect on files)
	fd, err := syscall.Openat(dfd, filepath.Base(path), syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: path, Err: err}
	}
	f := os.NewFile(uintptr(fd), path)
	fi, err := f.Stat()
	if err != nil || !fi.Mode().IsRegular() {
		f.Close()
		return nil, &os.PathError{Op: "open", Path: path, Err: syscall.EINVAL}
	}
	return f, nil
}

func readFileSafe(path string) ([]byte, error) {
	f, err := openFileSafe(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	return io.ReadAll(f)
}

func readDirSafe(dir string) ([]os.DirEntry, error) {
	dfd, err := openDirSafe(dir)
	if err != nil {
		return nil, err
	}
	d := os.NewFile(uintptr(dfd), dir)
	defer d.Close()
	return d.ReadDir(-1)
}

// mkdirSafe creates the directory dir if it is missing.
func mkdirSafe(dir string, mode uint32) error {
	pfd, err := openDirSafe(filepath.Dir(dir))
	if err != nil {
		return err
	}
	defer syscall.Close(pfd)
	if err := syscall.Mkdirat(pfd, filepath.Base(dir), mode); err != nil && err != syscall.EEXIST {
		return &os.PathError{Op: "mkdir", Path: dir, Err: err}
	}
	return nil
}

// removeFileSafe removes path (a symlink itself, never its target); a missing file is fine.
func removeFileSafe(path string) error {
	dfd, err := openDirSafe(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer syscall.Close(dfd)
	if err := syscall.Unlinkat(dfd, filepath.Base(path)); err != nil && err != syscall.ENOENT {
		return &os.PathError{Op: "remove", Path: path, Err: err}
	}
	return nil
}

// lookupIDs turns user and group names into ids ("" = this process's own).
func lookupIDs(userName, groupName string) (int, int, error) {
	uid, gid := os.Getuid(), os.Getgid()
	if userName != "" {
		u, err := user.Lookup(userName)
		if err != nil {
			return 0, 0, err
		}
		if uid, err = strconv.Atoi(u.Uid); err != nil {
			return 0, 0, err
		}
	}
	if groupName != "" {
		g, err := user.LookupGroup(groupName)
		if err != nil {
			return 0, 0, err
		}
		if gid, err = strconv.Atoi(g.Gid); err != nil {
			return 0, 0, err
		}
	}
	return uid, gid, nil
}

// writeFileSafe replaces path with data through a temp file in the same directory and a
// rename, so a reader never sees half a file. The result has exactly mode and is owned
// by userName:groupName ("" = this process's own), whatever was there before. The temp
// file is created 0600 with O_EXCL and O_NOFOLLOW, so a planted temp file or symlink is
// never written through, and the content is never readable by more users than the
// final file allows. Any failure leaves the target untouched and removes the temp file.
func writeFileSafe(path string, data []byte, mode os.FileMode, userName, groupName string) error {
	uid, gid, err := lookupIDs(userName, groupName)
	if err != nil {
		return fmt.Errorf("owner for %s: %w", path, err)
	}
	dfd, err := openDirSafe(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer syscall.Close(dfd)
	base := filepath.Base(path)
	tmp := base + ".tmp"
	// A left-over temp file (or a planted symlink) is removed, never reused
	if err := syscall.Unlinkat(dfd, tmp); err != nil && err != syscall.ENOENT {
		return &os.PathError{Op: "remove", Path: path + ".tmp", Err: err}
	}
	fd, err := syscall.Openat(dfd, tmp, syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0600)
	if err != nil {
		return &os.PathError{Op: "create", Path: path + ".tmp", Err: err}
	}
	f := os.NewFile(uintptr(fd), path+".tmp")
	fail := func(step string, err error) error {
		f.Close()
		syscall.Unlinkat(dfd, tmp)
		return &os.PathError{Op: step, Path: path + ".tmp", Err: err}
	}
	if _, err := f.Write(data); err != nil {
		return fail("write", err)
	}
	if err := f.Chown(uid, gid); err != nil {
		return fail("chown", err)
	}
	if err := f.Chmod(mode); err != nil { // after chown, exact bits whatever the umask
		return fail("chmod", err)
	}
	if err := f.Sync(); err != nil {
		return fail("sync", err)
	}
	if err := f.Close(); err != nil {
		syscall.Unlinkat(dfd, tmp)
		return &os.PathError{Op: "close", Path: path + ".tmp", Err: err}
	}
	if err := syscall.Renameat(dfd, tmp, dfd, base); err != nil {
		syscall.Unlinkat(dfd, tmp)
		return &os.PathError{Op: "rename", Path: path, Err: err}
	}
	return nil
}

// backupStamp names a backup; to the second, so two saves a minute apart never collide.
var backupStamp = func() string { return time.Now().Format("20060102-150405") }

// backupFileSafe copies path to path.bak.<stamp> as a file only root can read (0600).
// A missing file has nothing to back up. The backup is created with O_EXCL and
// O_NOFOLLOW, so a name planted in advance makes the backup fail instead of writing
// through it.
func backupFileSafe(path string) error {
	src, err := openFileSafe(path)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("backup: %w", err)
	}
	defer src.Close()
	dfd, err := openDirSafe(filepath.Dir(path))
	if err != nil {
		return fmt.Errorf("backup: %w", err)
	}
	defer syscall.Close(dfd)
	name := filepath.Base(path) + ".bak." + backupStamp()
	fd, err := syscall.Openat(dfd, name, syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW|syscall.O_CLOEXEC, 0600)
	if err != nil {
		return fmt.Errorf("backup: %w", &os.PathError{Op: "create", Path: filepath.Join(filepath.Dir(path), name), Err: err})
	}
	out := os.NewFile(uintptr(fd), name)
	fail := func(step string, err error) error {
		out.Close()
		syscall.Unlinkat(dfd, name) // no partial backup left behind
		return fmt.Errorf("backup %s %s: %w", step, path, err)
	}
	if _, err := io.Copy(out, src); err != nil {
		return fail("copy", err)
	}
	if err := out.Sync(); err != nil {
		return fail("sync", err)
	}
	if err := out.Close(); err != nil {
		syscall.Unlinkat(dfd, name)
		return fmt.Errorf("backup close %s: %w", path, err)
	}
	return nil
}

// --- Policy JSON ---

func defaultPolicyDoc() map[string]any {
	return map[string]any{
		"version": float64(1),
		"mode":    "companion",
		"identity": map[string]any{
			"bot_name":        "Joi",
			"owner_id":        nil,
			"allowed_senders": []any{},
			"groups":          map[string]any{},
		},
		"rate_limits": map[string]any{
			"inbound": map[string]any{
				"max_per_hour":   float64(120),
				"max_per_minute": float64(20),
			},
		},
		"validation": map[string]any{
			"max_text_length":      float64(1500),
			"max_timestamp_skew_ms": float64(300000),
		},
		"security": map[string]any{
			"privacy_mode": true,
			"kill_switch":  false,
		},
		"routing": map[string]any{
			"enabled":         false,
			"default_backend": "joi",
			"backends": map[string]any{
				"joi": map[string]any{"url": "http://10.42.0.10:8443"},
			},
			"rules": []any{},
		},
		"wind": map[string]any{
			"enabled":               false,
			"shadow_mode":           true,
			"quiet_hours_start":     float64(23),
			"quiet_hours_end":       float64(7),
			"min_cooldown_seconds":  float64(3600),
			"daily_cap":             float64(3),
			"max_unanswered_streak": float64(2),
			"min_silence_seconds":   float64(1800),
			"impulse_threshold":     0.6,
			"base_impulse":          0.1,
			"silence_weight":        0.3,
			"silence_cap_hours":     24.0,
			"topic_pressure_weight": 0.2,
			"fatigue_weight":        0.3,
			"allowlist":             []any{},
		},
	}
}

func loadPolicyJSON(path string) (map[string]any, error) {
	data, err := readFileSafe(path)
	if os.IsNotExist(err) {
		return defaultPolicyDoc(), nil
	}
	if err != nil {
		return nil, fmt.Errorf("read policy: %w", err)
	}
	var doc map[string]any
	if err := json.Unmarshal(data, &doc); err != nil {
		return nil, fmt.Errorf("parse policy JSON: %w", err)
	}
	// Fill missing sections from defaults
	defaults := defaultPolicyDoc()
	if _, ok := doc["wind"]; !ok {
		doc["wind"] = defaults["wind"]
	}
	if _, ok := doc["security"]; !ok {
		doc["security"] = defaults["security"]
	}
	return doc, nil
}

func writePolicyJSON(path string, doc map[string]any) error {
	data, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return fmt.Errorf("marshal policy: %w", err)
	}
	data = append(data, '\n')
	// Holds phone numbers, and joi-api rewrites it: always 600 joi:joi, like her own copy
	return writeFileSafe(path, data, 0600, "joi", "joi")
}

// jsonToString converts a JSON value to a string based on the setting type.
func jsonToString(val any, typ ValType) string {
	if val == nil {
		return ""
	}
	switch typ {
	case TypeBool:
		return fmt.Sprintf("%v", val)
	case TypeInt:
		if f, ok := val.(float64); ok {
			return strconv.Itoa(int(f))
		}
		return fmt.Sprintf("%v", val)
	case TypeFloat:
		if f, ok := val.(float64); ok {
			return strconv.FormatFloat(f, 'f', -1, 64)
		}
		return fmt.Sprintf("%v", val)
	default:
		return fmt.Sprintf("%v", val)
	}
}

// stringToJSON converts a string setting value back to a typed JSON value.
func stringToJSON(val string, typ ValType) any {
	switch typ {
	case TypeBool:
		return val == "true"
	case TypeInt:
		n, _ := strconv.Atoi(val)
		return float64(n)
	case TypeFloat:
		f, _ := strconv.ParseFloat(val, 64)
		return f
	default:
		return val
	}
}

// --- Prompts directory ---

var promptExts = []struct {
	ext   string
	label string
	typ   ValType
	field string // Model, Context, Compact, Prompt
}{
	{".model", "Model", TypeString, "Model"},
	{".context", "Context msgs", TypeInt, "Context"},
	{".compact_window", "Compact batch", TypeInt, "Compact"},
	{".txt", "System prompt", TypeText, "Prompt"},
	{".translate", "Translation", TypeString, "Translate"},
}

func discoverConversations(promptsDir string) ([]*ConvOverride, error) {
	convMap := make(map[string]*ConvOverride) // key = "scope/id"

	for _, scope := range []string{"users", "groups"} {
		dir := filepath.Join(promptsDir, scope)
		entries, err := readDirSafe(dir)
		if os.IsNotExist(err) {
			continue
		}
		if err != nil {
			return nil, fmt.Errorf("read %s: %w", dir, err)
		}
		for _, e := range entries {
			if e.IsDir() {
				continue
			}
			name := e.Name()
			for _, pe := range promptExts {
				if !strings.HasSuffix(name, pe.ext) {
					continue
				}
				id := strings.TrimSuffix(name, pe.ext)
				if id == "" {
					continue
				}
				key := scope + "/" + id
				conv, ok := convMap[key]
				if !ok {
					conv = &ConvOverride{ID: id, Scope: scope}
					convMap[key] = conv
				}
				// Read file content
				content, err := readFileSafe(filepath.Join(dir, name))
				if err != nil {
					continue
				}
				val := strings.TrimSpace(string(content))
				s := &Setting{
					Label:        pe.label,
					Key:          pe.ext,
					Type:         pe.typ,
					Value:        val,
					OnDisk:       val,
					Active:       true,
					OnDiskActive: true,
				}
				switch pe.field {
				case "Model":
					conv.Model = s
				case "Context":
					conv.Context = s
				case "Compact":
					conv.Compact = s
				case "Prompt":
					// For text, preserve original content (not trimmed)
					s.Value = string(content)
					s.OnDisk = string(content)
					conv.Prompt = s
				case "Translate":
					conv.Translate = s
				}
			}
		}
	}

	result := make([]*ConvOverride, 0, len(convMap))
	for _, c := range convMap {
		result = append(result, c)
	}
	return result, nil
}

// --- Config orchestration ---

const (
	defaultEnvPath    = "/etc/default/joi-api"
	defaultPolicyPath = "/var/lib/joi/policy/mesh-policy.json"
	defaultPromptsDir = "/var/lib/joi/prompts"
)

type Config struct {
	EnvPath    string
	PolicyPath string
	PromptsDir string

	EnvLines  []EnvLine
	PolicyDoc map[string]any

	HW       *Area
	Wind     *Area
	Security *Area
	Convos   []*ConvOverride
}

func LoadAll() (*Config, error) {
	cfg := &Config{EnvPath: defaultEnvPath}

	// Load env file
	lines, err := loadEnvFile(cfg.EnvPath)
	if err != nil {
		return nil, err
	}
	cfg.EnvLines = lines

	// Extract paths from parsed env lines (not os.Getenv)
	cfg.PolicyPath = envValue(lines, "JOI_MESH_POLICY_PATH", defaultPolicyPath)
	cfg.PromptsDir = envValue(lines, "JOI_PROMPTS_DIR", defaultPromptsDir)

	// Load policy JSON
	doc, err := loadPolicyJSON(cfg.PolicyPath)
	if err != nil {
		return nil, err
	}
	cfg.PolicyDoc = doc

	// Populate HW settings from env lines
	cfg.HW = &Area{Name: "HW / Runtime"}
	for _, def := range hwDefs {
		s := &Setting{
			Label:   def.Label,
			Key:     def.Key,
			Type:    def.Type,
			Default: def.Default,
		}
		found := false
		for _, l := range cfg.EnvLines {
			if l.Key == def.Key {
				found = true
				if l.Commented {
					s.Value = def.Default
					s.Active = false
				} else {
					s.Value = l.Value
					s.Active = true
				}
				break
			}
		}
		if !found {
			// Append a commented env line so write can find it
			cfg.EnvLines = append(cfg.EnvLines, EnvLine{
				Key:       def.Key,
				Value:     def.Default,
				Commented: true,
			})
			s.Value = def.Default
			s.Active = false
		}
		s.OnDisk = s.Value
		s.OnDiskActive = s.Active
		cfg.HW.Settings = append(cfg.HW.Settings, s)
	}

	// Populate Wind settings from policy JSON
	cfg.Wind = &Area{Name: "Wind"}
	windSection, _ := doc["wind"].(map[string]any)
	for _, def := range windDefs {
		s := &Setting{
			Label:   def.Label,
			Key:     def.Key,
			Type:    def.Type,
			Default: def.Default,
			Active:  true,
		}
		if val, ok := windSection[def.Key]; ok {
			s.Value = jsonToString(val, def.Type)
		} else {
			s.Value = def.Default
		}
		s.OnDisk = s.Value
		s.OnDiskActive = true
		cfg.Wind.Settings = append(cfg.Wind.Settings, s)
	}

	// Populate Security settings from policy JSON
	cfg.Security = &Area{Name: "Security"}
	secSection, _ := doc["security"].(map[string]any)
	for _, def := range securityDefs {
		s := &Setting{
			Label:   def.Label,
			Key:     def.Key,
			Type:    def.Type,
			Default: def.Default,
			Active:  true,
		}
		if val, ok := secSection[def.Key]; ok {
			s.Value = jsonToString(val, def.Type)
		} else {
			s.Value = def.Default
		}
		s.OnDisk = s.Value
		s.OnDiskActive = true
		cfg.Security.Settings = append(cfg.Security.Settings, s)
	}

	// Discover conversations
	convos, err := discoverConversations(cfg.PromptsDir)
	if err != nil {
		return nil, err
	}
	cfg.Convos = convos

	return cfg, nil
}

// envValue scans parsed env lines for a key, returning its value if active,
// or the fallback if not found or commented out.
func envValue(lines []EnvLine, key, fallback string) string {
	for _, l := range lines {
		if l.Key == key && !l.Commented {
			return l.Value
		}
	}
	return fallback
}

func (cfg *Config) TotalDirty() int {
	n := cfg.HW.DirtyCount() + cfg.Wind.DirtyCount() + cfg.Security.DirtyCount()
	for _, c := range cfg.Convos {
		n += c.DirtyCount()
	}
	return n
}

// DirtyChanges returns human-readable descriptions of all pending changes.
func (cfg *Config) DirtyChanges() []string {
	var changes []string
	for _, area := range []*Area{cfg.HW, cfg.Wind, cfg.Security} {
		for _, s := range area.Settings {
			if s.IsDirty() {
				changes = append(changes, fmt.Sprintf("%s / %s: %s -> %s",
					area.Name, s.Label, displayValue(s, true), displayValue(s, false)))
			}
		}
	}
	for _, c := range cfg.Convos {
		for _, s := range c.AllSettings() {
			if s != nil && s.IsDirty() {
				action := fmt.Sprintf("%s (%s) / %s: ", c.ID, c.Scope, s.Label)
				if s.Deleted {
					action += "remove"
				} else if s.OnDisk == "" && !s.OnDiskActive {
					action += "(new) " + s.Value
				} else {
					action += s.OnDisk + " -> " + s.Value
				}
				changes = append(changes, action)
			}
		}
	}
	return changes
}

// displayValue returns old (disk) or new (memory) value for display.
func displayValue(s *Setting, old bool) string {
	if old {
		if !s.OnDiskActive {
			return "(default)"
		}
		return s.OnDisk
	}
	if !s.Active {
		return "(default)"
	}
	return s.Value
}

func (cfg *Config) Apply() error {
	// Collect files to back up
	backups := make(map[string]bool)
	if cfg.HW.IsDirty() {
		backups[cfg.EnvPath] = true
	}
	if cfg.Wind.IsDirty() || cfg.Security.IsDirty() {
		backups[cfg.PolicyPath] = true
	}
	for _, c := range cfg.Convos {
		for i, s := range c.AllSettings() {
			if s == nil || !s.IsDirty() {
				continue
			}
			ext := promptExts[i].ext
			backups[filepath.Join(cfg.PromptsDir, c.Scope, c.ID+ext)] = true // missing: nothing to back up
		}
	}

	// Backup existing files
	for path := range backups {
		if err := backupFileSafe(path); err != nil {
			return fmt.Errorf("backup failed: %w", err)
		}
	}

	// Stop service
	out, err := exec.Command("systemctl", "stop", "joi-api").CombinedOutput()
	if err != nil {
		msg := strings.ToLower(string(out))
		if !strings.Contains(msg, "not loaded") && !strings.Contains(msg, "not found") {
			return fmt.Errorf("systemctl stop joi-api: %s (%w)", strings.TrimSpace(string(out)), err)
		}
	}

	// Write env file
	if cfg.HW.IsDirty() {
		cfg.syncHWToEnvLines()
		if err := writeEnvFile(cfg.EnvPath, cfg.EnvLines); err != nil {
			return fmt.Errorf("write env: %w", err)
		}
	}

	// Write policy JSON
	if cfg.Wind.IsDirty() || cfg.Security.IsDirty() {
		cfg.syncPolicyToDoc()
		if err := writePolicyJSON(cfg.PolicyPath, cfg.PolicyDoc); err != nil {
			return fmt.Errorf("write policy: %w", err)
		}
	}

	// Write/delete prompt files
	for _, c := range cfg.Convos {
		for i, s := range c.AllSettings() {
			if s == nil || !s.IsDirty() {
				continue
			}
			ext := promptExts[i].ext
			path := filepath.Join(cfg.PromptsDir, c.Scope, c.ID+ext)
			if s.Deleted {
				if err := removeFileSafe(path); err != nil {
					return fmt.Errorf("delete prompt: %w", err)
				}
			} else {
				for _, dir := range []string{cfg.PromptsDir, filepath.Dir(path)} {
					if err := mkdirSafe(dir, 0755); err != nil {
						return fmt.Errorf("mkdir: %w", err)
					}
				}
				if err := writeFileSafe(path, []byte(s.Value), 0644, "", ""); err != nil {
					return fmt.Errorf("write prompt: %w", err)
				}
			}
		}
	}

	return nil
}

func (cfg *Config) syncHWToEnvLines() {
	for _, s := range cfg.HW.Settings {
		if !s.IsDirty() {
			continue
		}
		for i, l := range cfg.EnvLines {
			if l.Key == s.Key {
				cfg.EnvLines[i].Commented = !s.Active
				cfg.EnvLines[i].Value = s.Value
				break
			}
		}
	}
}

// --- Ollama API ---

type OllamaModel struct {
	Name          string
	Size          int64
	ParameterSize string
	Quantization  string
	Family        string
}

type OllamaModelDetail struct {
	Parameters string            // raw "key value\n..." from Modelfile
	Params     map[string]string // parsed key->value
	Template   string
	System     string
	Modelfile  string
}

func ollamaURL(lines []EnvLine) string {
	return envValue(lines, "JOI_OLLAMA_URL", "http://localhost:11434")
}

func listOllamaModels(baseURL string) ([]OllamaModel, error) {
	client := &http.Client{Timeout: 5 * time.Second}
	resp, err := client.Get(baseURL + "/api/tags")
	if err != nil {
		return nil, fmt.Errorf("ollama unreachable: %w", err)
	}
	defer resp.Body.Close()
	var result struct {
		Models []struct {
			Name    string `json:"name"`
			Size    int64  `json:"size"`
			Details struct {
				ParameterSize    string `json:"parameter_size"`
				QuantizationLevel string `json:"quantization_level"`
				Family           string `json:"family"`
			} `json:"details"`
		} `json:"models"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return nil, fmt.Errorf("parse model list: %w", err)
	}
	models := make([]OllamaModel, len(result.Models))
	for i, m := range result.Models {
		models[i] = OllamaModel{
			Name:          m.Name,
			Size:          m.Size,
			ParameterSize: m.Details.ParameterSize,
			Quantization:  m.Details.QuantizationLevel,
			Family:        m.Details.Family,
		}
	}
	return models, nil
}

func showOllamaModel(baseURL, name string) (*OllamaModelDetail, error) {
	client := &http.Client{Timeout: 5 * time.Second}
	body := fmt.Sprintf(`{"name":%q}`, name)
	resp, err := client.Post(baseURL+"/api/show", "application/json", strings.NewReader(body))
	if err != nil {
		return nil, fmt.Errorf("ollama unreachable: %w", err)
	}
	defer resp.Body.Close()
	var result struct {
		Parameters string `json:"parameters"`
		Template   string `json:"template"`
		System     string `json:"system"`
		Modelfile  string `json:"modelfile"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return nil, fmt.Errorf("parse model detail: %w", err)
	}
	params := make(map[string]string)
	for _, line := range strings.Split(result.Parameters, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		parts := strings.SplitN(line, " ", 2)
		if len(parts) == 2 {
			params[strings.TrimSpace(parts[0])] = strings.TrimSpace(parts[1])
		}
	}
	return &OllamaModelDetail{
		Parameters: result.Parameters,
		Params:     params,
		Template:   result.Template,
		System:     result.System,
		Modelfile:  result.Modelfile,
	}, nil
}

func formatBytes(b int64) string {
	const (
		mb = 1024 * 1024
		gb = 1024 * mb
	)
	if b >= gb {
		return fmt.Sprintf("%.1f GB", float64(b)/float64(gb))
	}
	return fmt.Sprintf("%.0f MB", float64(b)/float64(mb))
}

func (cfg *Config) syncPolicyToDoc() {
	windSection, ok := cfg.PolicyDoc["wind"].(map[string]any)
	if !ok {
		windSection = make(map[string]any)
		cfg.PolicyDoc["wind"] = windSection
	}
	for _, s := range cfg.Wind.Settings {
		if s.IsDirty() {
			windSection[s.Key] = stringToJSON(s.Value, s.Type)
		}
	}

	secSection, ok := cfg.PolicyDoc["security"].(map[string]any)
	if !ok {
		secSection = make(map[string]any)
		cfg.PolicyDoc["security"] = secSection
	}
	for _, s := range cfg.Security.Settings {
		if s.IsDirty() {
			secSection[s.Key] = stringToJSON(s.Value, s.Type)
		}
	}
}
