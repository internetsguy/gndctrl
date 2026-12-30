#!/usr/bin/env bash
set -e

# Pinned release: bump VERSION (and tag it) to ship a new one.
VERSION="v1.26.2"
REPO="https://github.com/internetsguy/gndctrl.git"
REF="${GNDCTRL_REF:-$VERSION}"   # tag or branch to install from (e.g. GNDCTRL_REF=my-branch)
RAW="https://raw.githubusercontent.com/internetsguy/gndctrl/${REF}"
MIN_PYTHON="3.9"
CLAUDE_DIR="${HOME}/.claude"
HOOK_DIR="${CLAUDE_DIR}/hooks"

# Run from a clone (./install.sh)? Then install that checkout's CLI and hooks instead of
# downloading the pinned release. Piped through `curl | bash` there is no checkout, so it downloads.
LOCAL_SRC=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    _here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    if [ -f "${_here}/hooks/atc-edit-gate.py" ] && [ -f "${_here}/pyproject.toml" ]; then
        LOCAL_SRC="${_here}"
    fi
fi

# ── Colour helpers ────────────────────────────────────────────────────────────
red()   { printf '\033[0;31m%s\033[0m\n' "$*"; }
green() { printf '\033[0;32m%s\033[0m\n' "$*"; }
dim()   { printf '\033[2m%s\033[0m\n'   "$*"; }

echo ""
echo "  gndctrl installer"
echo "  ─────────────────────────────────────────"

# ── Python check ──────────────────────────────────────────────────────────────
if ! command -v python3 &>/dev/null; then
    red "  ✗ Python 3.9+ is required but not found"
    echo "    Install Python from https://python.org and try again."
    exit 1
fi

PYVER=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
PYMINOR=$(python3 -c "import sys; print(sys.version_info.minor)")
PYMAJOR=$(python3 -c "import sys; print(sys.version_info.major)")

if [ "$PYMAJOR" -lt 3 ] || { [ "$PYMAJOR" -eq 3 ] && [ "$PYMINOR" -lt 9 ]; }; then
    red "  ✗ Python $MIN_PYTHON+ required (found $PYVER)"
    exit 1
fi

dim "  Python $PYVER ✓"

# ── pip check ─────────────────────────────────────────────────────────────────
if ! python3 -m pip --version &>/dev/null; then
    red "  ✗ pip not found. Install pip and try again."
    exit 1
fi

# ── Install ───────────────────────────────────────────────────────────────────
echo "  Installing gndctrl ${REF} from GitHub..."
echo ""

if [ -n "$LOCAL_SRC" ]; then
    dim "  Using this checkout: ${LOCAL_SRC}"
    python3 -m pip install --quiet "${LOCAL_SRC}"
else
    python3 -m pip install --quiet "git+${REPO}@${REF}"
fi

green "  ✓ gndctrl CLI installed"
echo ""

# ── Air Traffic Control — enforcement hooks ───────────────────────────────────
# The CLI is passive (init / audit / report). ATC is the enforcement layer: two
# Claude Code PreToolUse hooks that DENY an edit / dangerous command until the
# governing .gndctrl has been read this session. This is what makes gndctrl
# mechanical instead of prose nobody follows — so install it, not just the CLI.
echo "  Installing Air Traffic Control enforcement hooks..."

if [ -z "$LOCAL_SRC" ] && ! command -v curl &>/dev/null; then
    red "  ✗ curl is required to fetch the ATC hooks"
    echo "    Install curl and re-run, or install the hooks manually (see hooks/README.md)."
    exit 1
fi

mkdir -p "$HOOK_DIR"

fetch() {  # fetch <remote-path> <local-dest>
    if [ -n "$LOCAL_SRC" ]; then
        cp "${LOCAL_SRC}/$1" "$2"
        return
    fi
    if ! curl -fsSL "${RAW}/$1" -o "$2"; then
        red "  ✗ failed to download $1"
        exit 1
    fi
}

fetch "hooks/atc-edit-gate.py"      "${HOOK_DIR}/atc-edit-gate.py"
fetch "hooks/atc-ops-gate.py"       "${HOOK_DIR}/atc-ops-gate.py"
fetch "hooks/atc-session-start.py"  "${HOOK_DIR}/atc-session-start.py"
fetch "hooks/atc-channel-gate.py"   "${HOOK_DIR}/atc-channel-gate.py"
fetch "hooks/atc-channel-policy.sample.json" "${HOOK_DIR}/atc-channel-policy.sample.json"
fetch "hooks/opencode/gndctrl-atc.js" "${HOOK_DIR}/gndctrl-atc.js"
chmod +x "${HOOK_DIR}/atc-edit-gate.py" "${HOOK_DIR}/atc-ops-gate.py" "${HOOK_DIR}/atc-session-start.py" "${HOOK_DIR}/atc-channel-gate.py"
dim "  Hooks → ${HOOK_DIR}/atc-{edit,ops,channel}-gate.py + atc-session-start.py ✓"

# PyYAML enables zone-level enforcement in the edit gate (locked zones, class floors,
# zone locks). Without it the gate degrades gracefully to doc-read gating only.
if python3 -c "import yaml" 2>/dev/null; then
    dim "  PyYAML present — zone-level enforcement active ✓"
else
    python3 -m pip install --quiet pyyaml 2>/dev/null \
        && dim "  PyYAML installed — zone-level enforcement active ✓" \
        || dim "  PyYAML unavailable — edit gate degrades to doc-read gating (pip install pyyaml to upgrade)"
fi

# Seed the ops-hazard registry only if the user doesn't already have one.
HAZARDS="${CLAUDE_DIR}/atc-ops-hazards.json"
if [ ! -f "$HAZARDS" ]; then
    fetch "hooks/atc-ops-hazards.sample.json" "$HAZARDS"
    dim "  Ops-hazard registry seeded → ${HAZARDS} (edit it with YOUR dangerous commands)"
else
    dim "  Ops-hazard registry already present → ${HAZARDS} (left untouched)"
fi

# Wire both gates into ~/.claude/settings.json — idempotent, preserves existing config.
SETTINGS="${CLAUDE_DIR}/settings.json"
[ -f "$SETTINGS" ] && cp "$SETTINGS" "${SETTINGS}.bak"
SETTINGS="$SETTINGS" python3 - <<'PY'
import json, os
p = os.environ["SETTINGS"]
os.makedirs(os.path.dirname(p), exist_ok=True)
try:
    with open(p) as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        cfg = {}
except Exception:
    cfg = {}

pre = cfg.setdefault("hooks", {}).setdefault("PreToolUse", [])
if not isinstance(pre, list):
    cfg["hooks"]["PreToolUse"] = pre = []

def present(basename):
    for entry in pre:
        for h in (entry.get("hooks") or []):
            if basename in (h.get("command") or ""):
                return True
    return False

def add(matcher, cmd):
    for entry in pre:
        if entry.get("matcher") == matcher:
            entry.setdefault("hooks", []).append({"type": "command", "command": cmd})
            return
    pre.append({"matcher": matcher, "hooks": [{"type": "command", "command": cmd}]})

added = []
if not present("atc-edit-gate.py"):
    add("Edit|Write|NotebookEdit", "python3 ~/.claude/hooks/atc-edit-gate.py")
    added.append("edit gate")
if not present("atc-ops-gate.py"):
    add("Bash", "python3 ~/.claude/hooks/atc-ops-gate.py")
    added.append("ops gate")
if not present("atc-channel-gate.py"):
    # Inert until ~/.claude/atc-channel-policy.json exists (no policy = no-op).
    add("Bash|Edit|Write|NotebookEdit", "python3 ~/.claude/hooks/atc-channel-gate.py")
    added.append("channel gate")

sess = cfg["hooks"].setdefault("SessionStart", [])
if not isinstance(sess, list):
    cfg["hooks"]["SessionStart"] = sess = []
def sess_present(basename):
    for entry in sess:
        for h in (entry.get("hooks") or []):
            if basename in (h.get("command") or ""):
                return True
    return False
if not sess_present("atc-session-start.py"):
    sess.append({"hooks": [{"type": "command", "command": "python3 ~/.claude/hooks/atc-session-start.py"}]})
    added.append("session-start injector")

if added:
    with open(p, "w") as f:
        json.dump(cfg, f, indent=2)
    print("  Wired into settings.json: " + ", ".join(added))
else:
    print("  settings.json already wires the ATC gates — left unchanged")
PY

# ── Other coding agents: Codex, Cursor, Gemini CLI, Qwen Code, Hermes Agent, ──
#    goose, OpenCode. Local models (Ollama etc.) are covered through these.
# The same three hook files speak each agent's hook format when run with
# --agent <name>. Wire them only for agents that are installed (their config
# directory exists). Idempotent, backs up each file first, and never rewrites a
# config file it can't parse (it prints the manual steps instead).
HOOK_DIR="$HOOK_DIR" python3 - <<'PY'
import json, os, shutil

H = os.environ["HOOK_DIR"]
EDIT = os.path.join(H, "atc-edit-gate.py")
OPS = os.path.join(H, "atc-ops-gate.py")
SESS = os.path.join(H, "atc-session-start.py")
home = os.path.expanduser("~")

def cmd(hook, agent):
    return f'python3 "{hook}" --agent {agent}'

def load(path):
    """Return (config, ok). Missing file -> ({}, True); unparseable -> (None, False)."""
    if not os.path.exists(path):
        return {}, True
    try:
        with open(path) as f:
            text = f.read()
        cfg = json.loads(text) if text.strip() else {}
        return (cfg, True) if isinstance(cfg, dict) else (None, False)
    except Exception:
        return None, False

def save(path, cfg):
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
    tmp = path + ".gndctrl-tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)

def mentions(entries, basename):
    return any(basename in json.dumps(e) for e in entries if isinstance(e, dict))

def wire_nested(path, root_key, events, agent, manual):
    """Claude-style shape: {root_key: {Event: [{matcher, hooks: [{type, command}]}]}}."""
    cfg, ok = load(path)
    if not ok:
        print(f"  ! {path} isn't valid JSON — left untouched. Add these hooks by hand:")
        print("    " + manual)
        return
    hooks = cfg.setdefault(root_key, {})
    if not isinstance(hooks, dict):
        print(f"  ! {path}: '{root_key}' isn't an object — left untouched. Add by hand:\n    {manual}")
        return
    added = []
    for event, matcher, hook in events:
        lst = hooks.setdefault(event, [])
        if not isinstance(lst, list) or mentions(lst, os.path.basename(hook)):
            continue
        entry = {"hooks": [{"type": "command", "command": cmd(hook, agent)}]}
        if matcher:
            entry = {"matcher": matcher, **entry}
        lst.append(entry)
        added.append(f"{event}:{os.path.basename(hook)}")
    if added:
        save(path, cfg)
        print(f"  Wired {agent}: {', '.join(added)} → {path}")
    else:
        print(f"  {agent}: ATC hooks already wired in {path} — left unchanged")

# Codex — ~/.codex/hooks.json. apply_patch carries edits; reads happen in the shell.
codex_dir = os.path.join(home, ".codex")
if os.path.isdir(codex_dir):
    wire_nested(
        os.path.join(codex_dir, "hooks.json"), "hooks",
        [("PreToolUse", "^(apply_patch|Edit|Write|Bash|shell|exec_command)$", EDIT),
         ("PreToolUse", "^(Bash|shell|exec_command)$", OPS),
         ("SessionStart", "startup|resume", SESS)],
        "codex", "see hooks/README.md → Codex")
    print("    Codex runs new hooks only after you trust them: open Codex and run /hooks.")

# Gemini CLI — ~/.gemini/settings.json, "hooks" object.
gemini_dir = os.path.join(home, ".gemini")
if os.path.isdir(gemini_dir):
    wire_nested(
        os.path.join(gemini_dir, "settings.json"), "hooks",
        [("BeforeTool", "write_file|replace|read_file|read_many_files|grep_search|run_shell_command", EDIT),
         ("BeforeTool", "run_shell_command", OPS),
         ("SessionStart", None, SESS)],
        "gemini", "see hooks/README.md → Gemini CLI")
    print("    Gemini CLI lists hooks under /hooks; enable them there if it asks.")

# Cursor — ~/.cursor/hooks.json, flat shape: {"version": 1, "hooks": {event: [{command, matcher?}]}}.
cursor_dir = os.path.join(home, ".cursor")
if os.path.isdir(cursor_dir):
    path = os.path.join(cursor_dir, "hooks.json")
    cfg, ok = load(path)
    if not ok or not isinstance(cfg.get("hooks", {}), dict):
        print(f"  ! {path} isn't valid hooks JSON — left untouched. Add by hand: see hooks/README.md → Cursor")
    else:
        cfg.setdefault("version", 1)
        hooks = cfg.setdefault("hooks", {})
        added = []
        for event, matcher, hook in [
            ("preToolUse", "Write|Edit|MultiEdit|StrReplace|Delete|Read|Grep|Shell", EDIT),
            ("beforeReadFile", None, EDIT),
            ("preToolUse", "Shell", OPS),
            ("sessionStart", None, SESS),
        ]:
            lst = hooks.setdefault(event, [])
            if not isinstance(lst, list):
                continue
            base = os.path.basename(hook)
            if any(base in json.dumps(e) for e in lst if isinstance(e, dict)):
                continue
            entry = {"command": cmd(hook, "cursor")}
            if matcher:
                entry["matcher"] = matcher
            lst.append(entry)
            added.append(f"{event}:{base}")
        if added:
            save(path, cfg)
            print(f"  Wired cursor: {', '.join(added)} → {path}")
        else:
            print(f"  cursor: ATC hooks already wired in {path} — left unchanged")

# Qwen Code — ~/.qwen/settings.json, Claude-style "hooks" object.
qwen_dir = os.path.join(home, ".qwen")
if os.path.isdir(qwen_dir):
    wire_nested(
        os.path.join(qwen_dir, "settings.json"), "hooks",
        [("PreToolUse", "write_file|edit|replace|read_file|read_many_files|grep_search|run_shell_command", EDIT),
         ("PreToolUse", "run_shell_command", OPS),
         ("SessionStart", None, SESS)],
        "qwen", "see hooks/README.md → Qwen Code")

# Hermes Agent — shell hooks under "hooks:" in ~/.hermes/config.yaml (or $HERMES_HOME).
# Appended as text so comments and layout in the user's YAML are kept. If the file
# already has its own hooks: section, print the lines to add instead.
hermes_dir = os.environ.get("HERMES_HOME") or os.path.join(home, ".hermes")
if os.path.isdir(hermes_dir):
    path = os.path.join(hermes_dir, "config.yaml")
    block = (
        "hooks:\n"
        "  pre_tool_call:\n"
        f"    - command: '{cmd(EDIT, 'hermes')}'\n"
        "      matcher: \"write_file|patch|read_file|terminal\"\n"
        "      timeout: 15\n"
        f"    - command: '{cmd(OPS, 'hermes')}'\n"
        "      matcher: \"terminal\"\n"
        "      timeout: 15\n")
    try:
        text = open(path).read() if os.path.exists(path) else ""
    except Exception:
        text = None
    if text is None:
        print(f"  ! {path} couldn't be read — left untouched. Add by hand: see hooks/README.md → Hermes Agent")
    elif os.path.basename(EDIT) in text:
        print(f"  hermes: ATC hooks already wired in {path} — left unchanged")
    elif any(l.startswith("hooks:") for l in text.splitlines()):
        print(f"  ! {path} already has a hooks: section — left untouched. Add these under it:")
        print("    " + "\n    ".join(block.splitlines()[1:]))
    else:
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak")
        with open(path, "a") as f:
            f.write(("\n" if text and not text.endswith("\n") else "")
                    + "\n# gndctrl Air Traffic Control (added by gndctrl install.sh)\n" + block)
        print(f"  Wired hermes: pre_tool_call:atc-edit-gate.py, pre_tool_call:atc-ops-gate.py → {path}")
        print("    Hermes asks once before it runs a new shell hook: approve both, or start it with --accept-hooks.")

# goose — a user plugin in ~/.agents/plugins/gndctrl-atc/ (hooks/hooks.json).
if os.path.isdir(os.path.join(home, ".config", "goose")):
    pdir = os.path.join(home, ".agents", "plugins", "gndctrl-atc")
    hooks_json = os.path.join(pdir, "hooks", "hooks.json")
    if os.path.exists(hooks_json):
        print(f"  goose: ATC plugin already at {pdir} — left unchanged")
    else:
        os.makedirs(os.path.dirname(hooks_json), exist_ok=True)
        with open(os.path.join(pdir, "plugin.json"), "w") as f:
            json.dump({"name": "gndctrl-atc", "version": "1.0.0",
                       "description": "gndctrl Air Traffic Control: zone and hazard gates"}, f, indent=2)
            f.write("\n")
        with open(hooks_json, "w") as f:
            json.dump({"hooks": {"PreToolUse": [
                {"matcher": "^(write|edit|shell)$",
                 "hooks": [{"type": "command", "command": cmd(EDIT, "goose")}]},
                {"matcher": "^shell$",
                 "hooks": [{"type": "command", "command": cmd(OPS, "goose")}]},
            ]}}, f, indent=2)
            f.write("\n")
        print(f"  Wired goose: PreToolUse:atc-edit-gate.py, PreToolUse:atc-ops-gate.py → {pdir}")

# OpenCode — an in-process plugin in ~/.config/opencode/plugins/ that calls the hooks.
oc_dir = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "opencode")
src_js = os.path.join(H, "gndctrl-atc.js")
if os.path.isdir(oc_dir) and os.path.exists(src_js):
    dest = os.path.join(oc_dir, "plugins", "gndctrl-atc.js")
    with open(src_js) as f:
        js = f.read().replace("__GNDCTRL_HOOK_DIR__", H.replace("\\", "/"))
    old = open(dest).read() if os.path.exists(dest) else None
    if old == js:
        print(f"  opencode: ATC plugin already at {dest} — left unchanged")
    else:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if old is not None:
            shutil.copy2(dest, dest + ".bak")
        with open(dest, "w") as f:
            f.write(js)
        print(f"  Wired opencode: tool.execute.before → {dest}")
PY

echo ""
green "  ✓ gndctrl + Air Traffic Control installed"
echo ""
echo "  Enforcement is now live in new Claude Code sessions, and in any other agent"
echo "  wired above (Codex, Cursor, Gemini CLI, Qwen Code, Hermes Agent, goose,"
echo "  OpenCode), including when they run local models through Ollama:"
echo "    • edit gate — zone-aware: locked zones deny always, zone locks respected,"
echo "                  class floors enforced (GNDCTRL_AGENT_CLASS), doc-read required"
echo "    • ops gate  — blocks a hazardous command until its governing doc is read"
echo "    • session-start — announces governed projects + the pre-flight rule at open"
echo "    • channel gate — inert until you add ~/.claude/atc-channel-policy.json; then"
echo "                  locks the actions you list on turns from a Claude Code channel"
echo "                  (sample: ${HOOK_DIR}/atc-channel-policy.sample.json)"
echo "    Tune hazards in ~/.claude/atc-ops-hazards.json"
echo ""
echo "  Agent-driven install? The runbook is docs/AGENT-SETUP.md (routed from AGENTS.md)."
echo ""
echo "  Quick start:"
echo "    gndctrl init          # scaffold .gndctrl in current project"
echo "    gndctrl audit         # validate all zone markers"
echo "    gndctrl preflight     # list zones and run pre-flight check"
echo "    gndctrl --help        # full command reference"
echo ""
