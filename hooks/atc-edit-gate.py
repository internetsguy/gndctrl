#!/usr/bin/env python3
"""
gndctrl Air Traffic Control — edit gate v2 (PreToolUse: Edit|Write|NotebookEdit).

v1 gated one thing: no edit inside a governed project until the governing *.gndctrl
was Read this session. v2 keeps that and backports the harness-level enforcement
(a platform's dispatch gate; see docs/design/harness-level-enforcement.md) into the standalone
hook, so a plain Claude Code install gets zone-level governance without a dispatch
harness. Checks run in this order — first deny wins:

  1. LOCKED ZONE      stability=locked → deny ALWAYS. Human clearance required;
                      reading the doc does not clear it. (Spec tier 5.)
  2. ZONE LOCK        a DIFFERENT live agent holds this zone in .gndctrl.locks →
                      deny. Our own lock (holder session_id match, or holder pid
                      is an ancestor of this hook) allows. (Spec: one agent per
                      zone.) Byte format mirrors gndctrl/src/gndctrl/lockfile.py
                      AND any harness gate that shares the lock file — keep them in sync.
  3. WEIGHT CLASS     zone declares minimum_agent_class AND env GNDCTRL_AGENT_CLASS
                      is set below it → deny. Class is DECLARED, never inferred
                      (harness-level-enforcement design note); unset env = no check.
  4. DOC READ         governing *.gndctrl not Read this session → deny (v1 gate,
                      with the proven tool_use transcript check).

Edits to the .gndctrl doc itself skip 1–4. Upkeep goes through; an edit that changes
the zone registry asks the user first (Claude: permissionDecision "ask"; other agents:
warn once, then allow the same edit on retry). See check_zone_file_edit().

Zone resolution mirrors the production gate: parse the project .gndctrl zones
registry (YAML), match the edited file against each zone's paths[] patterns,
MOST RESTRICTIVE stability wins on multi-match — a locked file must never slip
through because a permissive catch-all matched first.

Degradation ladder (all fail-open):
  - PyYAML missing / doc malformed / no zones → checks 1-3 skip, check 4 still runs
    (v1 behavior — the hook never requires more than the stdlib to do its base job).
  - Any internal error anywhere → allow. A hook bug must never brick editing.
  - Fail-CLOSED only on deterministic cases: locked zone, live foreign lock,
    declared class below floor, doc not read.

Multi-agent: the same file serves Codex CLI, Cursor, Gemini CLI, Qwen Code, Hermes
Agent, goose and OpenCode when installed with `--agent <name>` (install.sh does this
per detected runtime). With no flag it is the Claude Code hook, unchanged. Patch-style
edits (Codex apply_patch, Hermes and OpenCode patches) are checked file by file from
the patch headers. Outside Claude Code, proof-of-read comes from a
per-session read ledger that this hook writes when the agent reads a *.gndctrl doc
(read tool, or cat/sed/grep/rg in the shell), because those runtimes don't share
Claude's transcript format.

Disable: remove the PreToolUse entry from ~/.claude/settings.json, or set
env ATC_EDIT_GATE_OFF=1.
"""
import sys, os, json, glob, fnmatch, subprocess, re

LOCK_FILENAME = ".gndctrl.locks"

# Most-restrictive-wins ranking. Keep in sync with gndctrl/src/gndctrl/models.py
# and any harness gate that reimplements zone ranking.
_STABILITY_RANK = {"deprecated": 0, "experimental": 1, "active": 2,
                   "stable": 3, "sensitive": 4, "locked": 5}

# Keep in sync with gndctrl/src/gndctrl/models.py AGENT_CLASS_RANK.
_AGENT_CLASS_RANK = {"ultralight": 0, "light": 1, "medium": 2, "heavy": 3, "super": 4}


# ── Agent dialects ────────────────────────────────────────────────────────────
# One hook file serves several agent runtimes. The installer passes --agent per
# runtime; with no flag the hook behaves exactly as the original Claude Code hook.
#   claude  Claude Code   PreToolUse   tool_name Edit|Write|NotebookEdit|Bash|Read
#   codex   Codex CLI     PreToolUse   tool_name apply_patch (patch text in
#                                      tool_input.command) | Bash
#   cursor  Cursor        preToolUse   tool_name Write|Edit|Delete|Read|Grep|Shell,
#                         beforeReadFile / beforeShellExecution (top-level fields)
#   gemini  Gemini CLI    BeforeTool   write_file|replace|read_file|read_many_files|
#                                      grep_search|run_shell_command
#   qwen    Qwen Code     PreToolUse   write_file|edit|replace|read_file|read_many_files|
#                                      grep_search|run_shell_command (Claude-style output)
#   hermes  Hermes Agent  pre_tool_call  write_file|patch (path/old_string/new_string,
#                                      or a V4A patch in tool_input.patch)|read_file|terminal
#   goose   goose         PreToolUse   write|edit (path)|shell; cwd in working_dir
#   opencode OpenCode     plugin (hooks/opencode/gndctrl-atc.js) calls this hook with
#                                      tool_name edit|write|patch|apply_patch|read|bash|shell
# Local models (Ollama, LM Studio, llama.cpp) have no hooks of their own: they are
# covered through whichever of these agents runs them.
# Deny output differs per runtime (see deny()). Non-Claude runtimes don't share
# Claude's transcript format, so proof-of-read comes from a small per-session read
# ledger (~/.gndctrl/atc-reads/) that these hooks write when they see a read.
# Keep this block identical in atc-edit-gate.py and atc-ops-gate.py.
AGENTS = ("claude", "codex", "cursor", "gemini", "qwen", "hermes", "goose", "opencode")


def _agent_from_argv():
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a.startswith("--agent="):
            v = a.split("=", 1)[1]
            break
        if a == "--agent" and i + 1 < len(argv):
            v = argv[i + 1]
            break
    else:
        v = os.environ.get("GNDCTRL_AGENT", "claude")
    v = (v or "claude").strip().lower()
    return v if v in AGENTS else "claude"


AGENT = _agent_from_argv()

_EDIT_TOOLS = {
    "claude": {"Edit", "Write", "NotebookEdit"},
    "codex": {"apply_patch", "Edit", "Write"},
    "cursor": {"Write", "Edit", "MultiEdit", "StrReplace", "Delete"},
    "gemini": {"write_file", "replace"},
    "qwen": {"write_file", "edit", "replace"},
    "hermes": {"write_file", "patch"},
    "goose": {"write", "edit"},
    "opencode": {"edit", "write", "patch", "apply_patch", "multiedit"},
}
_SHELL_TOOLS = {
    "claude": {"Bash"},
    "codex": {"Bash", "shell", "exec_command"},
    "cursor": {"Shell", "Bash"},
    "gemini": {"run_shell_command"},
    "qwen": {"run_shell_command"},
    "hermes": {"terminal"},
    "goose": {"shell"},
    "opencode": {"bash", "shell"},
}
_READ_TOOLS = {
    "claude": {"Read"},
    "codex": set(),          # Codex reads files through the shell
    "cursor": {"Read", "Grep"},
    "gemini": {"read_file", "read_many_files", "grep_search"},
    "qwen": {"read_file", "read_many_files", "grep_search"},
    "hermes": {"read_file"},
    "goose": set(),          # goose reads files through the shell
    "opencode": {"read"},
}
# Tools whose input can be a multi-file patch ("*** Update File: <path>" headers)
# instead of a single path: {agent: {tool: (input keys to try...)}}.
_PATCH_TOOLS = {
    "codex": {"apply_patch": ("command", "input", "patch")},
    "hermes": {"patch": ("patch",)},
    "opencode": {"patch": ("patchText", "patch"), "apply_patch": ("patchText", "patch")},
}
_PATH_KEYS = ("file_path", "notebook_path", "path", "target_file", "filePath",
              "absolute_path", "dir_path")
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$",
                            re.MULTILINE)
_READ_VERB_RE = re.compile(r"(?:^|[\s;&|(`])(?:cat|head|tail|sed|awk|less|more|grep|egrep|fgrep|rg|nl|bat|view)\b")


def _abs(p, cwd):
    p = os.path.expanduser(str(p).strip())
    return os.path.abspath(p if os.path.isabs(p) else os.path.join(cwd or os.getcwd(), p))


def normalize(data):
    """Map any runtime's hook payload to one shape:
    {kind: edit|shell|read|other, paths: [abs...], command, session_id, transcript, cwd}."""
    ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    roots = data.get("workspace_roots") or []
    cwd = (data.get("cwd") or data.get("working_dir")
           or (roots[0] if isinstance(roots, list) and roots else "") or os.getcwd())
    session = str(data.get("session_id") or data.get("conversation_id") or "")
    out = {"kind": "other", "paths": [], "command": "", "session_id": session,
           "transcript": data.get("transcript_path") or "", "cwd": cwd}
    tool = str(data.get("tool_name") or "")
    event = str(data.get("hook_event_name") or "")

    if AGENT == "cursor" and event == "beforeReadFile":
        out["kind"] = "read"
        if data.get("file_path"):
            out["paths"] = [_abs(data["file_path"], cwd)]
        return out
    if AGENT == "cursor" and event == "beforeShellExecution":
        out["kind"], out["command"] = "shell", str(data.get("command") or "")
        return out

    if tool in _EDIT_TOOLS[AGENT]:
        out["kind"] = "edit"
        text = patch_text(tool, ti)
        if text is not None:
            out["paths"] = [_abs(a or b, cwd) for a, b in _PATCH_FILE_RE.findall(text)]
        else:
            for k in _PATH_KEYS:
                if isinstance(ti.get(k), str) and ti[k].strip():
                    out["paths"] = [_abs(ti[k], cwd)]
                    break
    elif tool in _SHELL_TOOLS[AGENT]:
        cmd = ti.get("command") or ti.get("cmd") or ""
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        out["kind"], out["command"] = "shell", str(cmd)
    elif tool in _READ_TOOLS[AGENT]:
        out["kind"] = "read"
        for k in _PATH_KEYS:
            if isinstance(ti.get(k), str) and ti[k].strip():
                out["paths"].append(_abs(ti[k], cwd))
                break
        for p in (ti.get("paths") or []) if isinstance(ti.get("paths"), list) else []:
            out["paths"].append(_abs(p, cwd))
    return out


def patch_text(tool, ti):
    """The patch text when this tool call carries a multi-file patch, else None."""
    keys = _PATCH_TOOLS.get(AGENT, {}).get(tool)
    if not keys:
        return None
    for k in keys:
        v = ti.get(k)
        if isinstance(v, list):
            v = "\n".join(str(x) for x in v)
        if isinstance(v, str) and v.strip():
            return v
    return None


def shell_reads(command, cwd, wanted=None):
    """Files a shell command reads with cat/sed/grep/... Only tokens that are, or end
    with, one of `wanted` basenames (default: any *.gndctrl) count; a token written to
    with `>` does not."""
    try:
        if not command or not _READ_VERB_RE.search(command):
            return []
        found = []
        for tok in re.findall(r"""[^\s'"`;|&<>()]+""", command):
            base = os.path.basename(tok)
            if wanted is not None:
                if base not in wanted:
                    continue
            elif not base.endswith(".gndctrl"):
                continue
            if re.search(r">>?\s*" + re.escape(tok) + r"(?:\s|$)", command):
                continue
            p = _abs(tok, cwd)
            found.extend(glob.glob(p) if any(c in tok for c in "*?[") else [p])
        return found
    except Exception:
        return []


def _ledger_file(session_id):
    import hashlib
    base = os.environ.get("GNDCTRL_STATE_DIR") or os.path.expanduser("~/.gndctrl/atc-reads")
    key = hashlib.sha256(f"{AGENT}:{session_id}".encode()).hexdigest()[:32]
    return os.path.join(base, key + ".json")


def record_reads(session_id, paths):
    """Remember that this session read `paths`. Fail-silent; bounded size."""
    if not session_id or not paths:
        return
    try:
        f = _ledger_file(session_id)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        try:
            with open(f, encoding="utf-8") as fh:
                seen = json.load(fh).get("read", [])
        except Exception:
            seen = []
        merged = list(dict.fromkeys(list(seen) + [os.path.abspath(p) for p in paths]))[-2000:]
        tmp = f + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"agent": AGENT, "read": merged}, fh)
        os.replace(tmp, f)
    except Exception:
        pass


def ledger_has_read(session_id, docs):
    """True iff this session's ledger shows a read of one of `docs` (abs path or
    basename match, same rule as the Claude transcript check). No session id → can't
    verify → True (fail open)."""
    if not session_id:
        return True
    try:
        with open(_ledger_file(session_id), encoding="utf-8") as fh:
            seen = json.load(fh).get("read", [])
    except Exception:
        return False
    doc_abs = set(os.path.abspath(x) for x in docs)
    doc_base = set(os.path.basename(x) for x in docs)
    return any(p in doc_abs or os.path.basename(p) in doc_base for p in seen)


_READ_HINT = {
    "claude": "Read",
    "codex": "read it with a shell command (e.g. `grep -n ZONE_ID file` then `sed -n 'A,Bp' file`)",
    "cursor": "Read",
    "gemini": "read_file",
    "qwen": "read_file",
    "hermes": "read_file",
    "goose": "read it with a shell command (e.g. `grep -n ZONE_ID file` then `sed -n 'A,Bp' file`)",
    "opencode": "read",
}


def allow():
    sys.exit(0)


def deny(reason: str):
    """Block the tool call in the current runtime's own format."""
    if AGENT == "cursor":
        print(json.dumps({"permission": "deny",
                          "user_message": reason.splitlines()[0],
                          "agent_message": reason}))
        sys.stderr.write(reason + "\n")
        sys.exit(2)
    if AGENT == "gemini":
        print(json.dumps({"decision": "deny", "reason": reason}))
        sys.exit(0)
    if AGENT in ("hermes", "goose"):
        print(json.dumps({"decision": "block", "reason": reason}))
        sys.exit(0)
    print(json.dumps({  # claude, codex, qwen and the opencode plugin share this shape
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


# ── Zone registry (fail-open: {} on any problem) ──────────────────────────────

def load_zones(govern_dir, docs):
    """{zone_id: {'stability','minimum_agent_class','paths':[...]}} from the first
    doc in govern_dir with a NON-EMPTY zones dict (an un-renamed init stub ships
    `zones: {}` and sorts first — binding to it would disable zone checks silently)."""
    try:
        import yaml
    except Exception:
        return {}
    try:
        for c in docs:
            try:
                with open(c, encoding="utf-8") as f:
                    raw = yaml.safe_load(f)
            except Exception:
                continue
            if isinstance(raw, dict) and isinstance(raw.get("zones"), dict) and raw["zones"]:
                out = {}
                for zid, z in raw["zones"].items():
                    if not isinstance(z, dict):
                        continue
                    paths = [str(p).strip() for p in (z.get("paths") or []) if str(p).strip()]
                    out[zid] = {
                        "stability": str(z.get("stability", "active")).lower(),
                        "minimum_agent_class": (str(z["minimum_agent_class"]).lower()
                                                if z.get("minimum_agent_class") else None),
                        "paths": paths,
                    }
                return out
        return {}
    except Exception:
        return {}


def zone_for_file(zones, relfile):
    """Most restrictive matching zone id, or None. Mirrors production _zone_for_file."""
    try:
        rel = str(relfile).strip().lstrip("./")
        best, best_rank = None, -1
        for zid, z in zones.items():
            for pat in z["paths"]:
                pat = pat.lstrip("./")
                if rel == pat or fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel, pat.rstrip("/") + "/*"):
                    rank = _STABILITY_RANK.get(z["stability"], 2)
                    if rank > best_rank:
                        best, best_rank = zid, rank
                    break
        return best
    except Exception:
        return None


# ── .gndctrl.locks (read-only here; format mirrors lockfile.py) ───────────────

def _pid_alive(pid) -> bool:
    try:
        n = int(pid)
    except (TypeError, ValueError):
        return False
    if n <= 0:
        return False  # os.kill(0,0) hits our own process group — pid<=0 is never a holder
    try:
        os.kill(n, 0)
        return True
    except OSError:
        return False


def _ancestor_pids():
    """PIDs from this hook up to init — a lock held by an ancestor (the Claude Code
    process that spawned us) is OUR lock. /proc on Linux, ps fallback elsewhere;
    empty set on failure (fail-open handled by caller)."""
    out, pid, hops = set(), os.getpid(), 0
    try:
        while pid > 1 and hops < 32:
            out.add(pid)
            try:
                with open(f"/proc/{pid}/stat") as f:
                    pid = int(f.read().split(")")[-1].split()[1])
            except Exception:
                r = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                                   capture_output=True, text=True, timeout=2)
                pid = int(r.stdout.strip() or 0)
            hops += 1
        out.add(pid)
    except Exception:
        pass
    return out


def foreign_lock_holder(govern_dir, zone, session_id):
    """The live lock entry for `zone` held by someone OTHER than this session/process
    tree, or None. Read-only, shared-lock, fail-open (None on any error)."""
    try:
        import fcntl, socket
        p = os.path.join(govern_dir, LOCK_FILENAME)
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_SH)
            try:
                raw = json.load(fh)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        e = (raw.get("zones") or {}).get(zone)
        if not isinstance(e, dict):
            return None
        host = e.get("host")
        if host and host != socket.gethostname():
            return e  # foreign host: can't judge its PIDs, must respect the lock
        if not _pid_alive(e.get("pid")):
            return None  # stale — lockfile.py reclaims it on next mutate
        if session_id and e.get("holder") and e["holder"] == session_id:
            return None  # ours by session id
        if int(e.get("pid", -1)) in _ancestor_pids():
            return None  # ours by process ancestry
        return e
    except Exception:
        return None


# ── Transcript proof of Read (v1 logic, unchanged — the proven check) ─────────

def doc_read_this_session(transcript_path, docs):
    """True iff the transcript holds a GENUINE Read tool_use whose file_path is one
    of `docs` — not a mere co-occurrence of 'Read' + the filename in prose or an
    injected deny message (that false-satisfied the substring version of this gate).
    Keep in sync with atc-ops-gate.py:_doc_read_this_session."""
    if not transcript_path or not os.path.exists(transcript_path):
        return False
    doc_abs = set(os.path.abspath(x) for x in docs)
    doc_base = set(os.path.basename(x) for x in docs)
    try:
        with open(transcript_path, errors="ignore") as f:
            for line in f:
                if ".gndctrl" not in line or "Read" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                msg = obj.get("message", obj) if isinstance(obj, dict) else {}
                content = msg.get("content") if isinstance(msg, dict) else None
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not (isinstance(b, dict) and b.get("type") == "tool_use"
                            and b.get("name") == "Read"):
                        continue
                    fp2 = str((b.get("input") or {}).get("file_path", ""))
                    if os.path.abspath(fp2) in doc_abs or os.path.basename(fp2) in doc_base:
                        return True
        return False
    except Exception:
        return True  # fail open on transcript read error


# ── Main ──────────────────────────────────────────────────────────────────────

def _governing_docs(fp):
    """(govern_dir, docs) for the nearest ancestor dir holding a *.gndctrl doc."""
    d = os.path.dirname(fp)
    while True:
        docs = sorted(glob.glob(os.path.join(d, "*.gndctrl")))
        if docs:
            return d, docs
        parent = os.path.dirname(d)
        if parent == d:
            return None, []
        d = parent


# ── Zone-file changes: warn and get the user's OK ─────────────────────────────
# Editing the .gndctrl doc itself is how zones get created, retiered or unlocked.
# Ordinary doc upkeep (logbook entries, notes, gotchas) goes straight through. An
# edit that changes the zone registry (a zone added or removed, its stability,
# paths or minimum_agent_class) is a high-level change:
#   claude  → permissionDecision "ask": Claude Code shows the user an OK prompt,
#             and additionalContext tells the agent what it's about to change.
#   others  → the other agents have no "ask" a hook can rely on for edits, so the
#             first attempt is denied with the warning and an instruction to get
#             the user's OK; the same edit retried in the same session goes
#             through once. That retry is on the agent's honour, and the hooks
#             say so in the docs.

_ZONE_LINE_RE = re.compile(
    r"^\s*(?:zones|stability|paths|minimum_agent_class)\s*:|^\s*-\s+\S|^ {1,4}[A-Za-z0-9_.-]+\s*:\s*$")


def _zone_view(text):
    """{zone: (stability, min_class, paths)} from doc text; None if it can't be parsed
    (no PyYAML, or invalid YAML)."""
    try:
        import yaml
    except Exception:
        return None
    try:
        raw = yaml.safe_load(text) if text.strip() else {}
    except Exception:
        return None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return None
    zones = raw.get("zones") if isinstance(raw.get("zones"), dict) else {}
    out = {}
    for zid, z in zones.items():
        z = z if isinstance(z, dict) else {}
        out[str(zid)] = (
            str(z.get("stability", "active")).lower(),
            str(z["minimum_agent_class"]).lower() if z.get("minimum_agent_class") else "none",
            tuple(str(p).strip() for p in (z.get("paths") or []) if str(p).strip()),
        )
    return out


def _proposed_text(current, ti):
    """The doc's text after this edit, when the tool input says it; else None."""
    for k in ("content", "contents", "file_text", "text"):
        if isinstance(ti.get(k), str):
            return ti[k]
    edits = ti.get("edits") if isinstance(ti.get("edits"), list) else None
    if edits is None:
        edits = [ti]
    text = current
    applied = False
    for e in edits:
        if not isinstance(e, dict):
            return None
        old = e.get("old_string", e.get("old_str", e.get("oldString", e.get("before"))))
        new = e.get("new_string", e.get("new_str", e.get("newString", e.get("after"))))
        if not isinstance(old, str) or not isinstance(new, str):
            return None
        if old not in text:
            return None
        text = text.replace(old, new) if (e.get("replace_all") or e.get("replaceAll")) else text.replace(old, new, 1)
        applied = True
    return text if applied else None


def _patch_section(patch, fp, cwd):
    """(action, lines) for fp's part of a Codex apply_patch, or (None, [])."""
    action, lines, mine = None, [], False
    for line in str(patch).splitlines():
        m = re.match(r"^\*\*\* (Add|Update|Delete) File: (.+?)\s*$", line)
        if m:
            mine = _abs(m.group(2), cwd) == fp
            if mine:
                action = m.group(1)
            continue
        m = re.match(r"^\*\*\* Move to: (.+?)\s*$", line)
        if m:
            if _abs(m.group(1), cwd) == fp:
                action, mine = "Add", True
            continue
        if line.startswith("*** "):
            mine = False
            continue
        if mine:
            lines.append(line)
    return action, lines


def _describe(before, after):
    out = []
    for zid in sorted(set(before) - set(after)):
        out.append(f"removes zone {zid} ({before[zid][0]})")
    for zid in sorted(set(after) - set(before)):
        st, cls, paths = after[zid]
        out.append(f"adds zone {zid} ({st}, {', '.join(paths) or 'no paths'})")
    for zid in sorted(set(before) & set(after)):
        (s0, c0, p0), (s1, c1, p1) = before[zid], after[zid]
        if s0 != s1:
            out.append(f"{zid} stability {s0} → {s1}")
        if c0 != c1:
            out.append(f"{zid} minimum agent class {c0} → {c1}")
        if p0 != p1:
            out.append(f"{zid} paths {', '.join(p0) or 'none'} → {', '.join(p1) or 'none'}")
    return out


def zone_change_summary(fp, canon):
    """List of plain-language zone changes this edit makes to doc `fp`; [] if none."""
    data = canon.get("raw") or {}
    ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    tool = str(data.get("tool_name") or "")
    try:
        with open(fp, encoding="utf-8") as fh:
            current = fh.read()
    except Exception:
        current = ""

    if tool == "Delete":
        return ["deletes this zone file, which switches zone checks off here"]
    patch = patch_text(tool, ti)
    if patch is not None:
        action, lines = _patch_section(patch, fp, canon["cwd"])
        if action == "Delete":
            return ["deletes this zone file, which switches zone checks off here"]
        if action == "Add":
            proposed = "\n".join(l[1:] for l in lines if l.startswith("+"))
        else:
            changed = [l[1:] for l in lines if l[:1] in "+-" and not l.startswith(("+++", "---"))]
            return (["changes zone definitions (stability, paths or class floors)"]
                    if any(_ZONE_LINE_RE.search(l) for l in changed) else [])
    else:
        proposed = _proposed_text(current, ti)
        if proposed is None:
            return ["changes this zone file (the hook couldn't tell which parts)"]

    before, after = _zone_view(current), _zone_view(proposed)
    if after is None and before:
        return ["leaves the zone file unparseable, which switches zone checks off here"]
    if before is None or after is None:
        a = [l for l in current.splitlines() if _ZONE_LINE_RE.search(l)]
        b = [l for l in proposed.splitlines() if _ZONE_LINE_RE.search(l)]
        return ["changes zone definitions (stability, paths or class floors)"] if a != b else []
    return _describe(before, after)


def _ack_file(session_id):
    return _ledger_file(session_id)[:-5] + ".zone-acks.json"


def _take_ack(session_id, key):
    """True (and consumes it) if this exact zone change was already warned about."""
    try:
        f = _ack_file(session_id)
        with open(f, encoding="utf-8") as fh:
            keys = json.load(fh)
        if key in keys:
            keys.remove(key)
            with open(f, "w", encoding="utf-8") as fh:
                json.dump(keys, fh)
            return True
    except Exception:
        pass
    return False


def _store_ack(session_id, key):
    try:
        f = _ack_file(session_id)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        try:
            with open(f, encoding="utf-8") as fh:
                keys = json.load(fh)
        except Exception:
            keys = []
        keys = (keys + [key])[-200:]
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(keys, fh)
    except Exception:
        pass


def check_zone_file_edit(fp, canon):
    """Warn (Claude: ask the user) when an edit to a .gndctrl changes its zones."""
    if os.environ.get("ATC_ZONE_FILE_PROMPT_OFF") == "1":
        return
    changes = zone_change_summary(fp, canon)
    if not changes:
        return
    doc = os.path.basename(fp)
    what = "; ".join(changes)
    agent_note = (
        f"⚠ gndctrl Air Traffic Control — you are about to change zone governance in {doc}: "
        f"{what}.\nThis is a high-level change: it alters which files every agent may edit "
        f"and how carefully. Only make it if the user asked for this zone change. If the user "
        f"declines, do not retry it or make the same change another way (shell, another "
        f"file, or splitting the edit).")
    if AGENT == "claude":
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": f"gndctrl: this edit changes zone rules in {doc}: {what}. "
                                        f"Approve only if you want these zones changed.",
            "additionalContext": agent_note,
        }}))
        sys.exit(0)

    session = canon["session_id"]
    if not session:
        return  # can't remember a warning without a session id → fail open
    import hashlib
    key = hashlib.sha256(f"{fp}\n{what}".encode()).hexdigest()[:24]
    if _take_ack(session, key):
        return
    _store_ack(session, key)
    deny(
        f"⚠ gndctrl: this edit changes zone rules in {doc} ({what}). The agent must ask you "
        f"before it retries.\n"
        f"{agent_note}\n"
        f"Stop now and tell the user exactly which zones change and why, and ask for their OK. "
        f"Only if they say yes, retry this same edit: it will go through once.")


def check_edit(fp, canon):
    """Deny (exits) if editing `fp` is not cleared; return normally to allow."""
    govern_dir, docs = _governing_docs(fp)
    if not govern_dir:
        return

    # Maintaining a .gndctrl doc itself is allowed; a change to its zones asks first.
    if fp in (os.path.abspath(x) for x in docs):
        check_zone_file_edit(fp, canon)
        return

    relfile = os.path.relpath(fp, govern_dir)
    zones = load_zones(govern_dir, docs)
    zid = zone_for_file(zones, relfile) if zones else None
    z = zones.get(zid) if zid else None

    # ── 1. Locked zone: hard deny, always ─────────────────────────────────────
    if z and z["stability"] == "locked":
        deny(
            f"⛔ gndctrl Air Traffic Control — {relfile} is in zone {zid}, stability=locked "
            f"(prohibited airspace).\n"
            f"Locked zones require HUMAN clearance — reading the doc does not clear them and "
            f"no agent may auto-edit here. Do not retry this edit. Instead: present your "
            f"proposed change to the user as a diff and wait for them to apply it themselves, "
            f"or ask them to lower the zone's stability in the project's .gndctrl if it no "
            f"longer needs protection."
        )

    # ── 2. Zone concurrency lock ──────────────────────────────────────────────
    if zid:
        holder = foreign_lock_holder(govern_dir, zid, canon["session_id"])
        if holder:
            deny(
                f"⛔ gndctrl Air Traffic Control — zone {zid} is locked by another agent "
                f"({holder.get('provider') or 'unknown provider'}, pid {holder.get('pid')}, "
                f"since {holder.get('acquired_at')}).\n"
                f"gndctrl allows one agent per zone at a time so agents don't make conflicting "
                f"edits. Work on a different zone, or wait and retry — a crashed holder's lock "
                f"self-heals via PID liveness."
            )

    # ── 3. Weight class (declared, never inferred) ────────────────────────────
    if z and z["minimum_agent_class"]:
        declared = os.environ.get("GNDCTRL_AGENT_CLASS", "").lower()
        if declared in _AGENT_CLASS_RANK:
            if _AGENT_CLASS_RANK[declared] < _AGENT_CLASS_RANK.get(z["minimum_agent_class"], 0):
                deny(
                    f"⛔ gndctrl Air Traffic Control — zone {zid} requires agent class "
                    f"{z['minimum_agent_class'].upper()}; this session is declared "
                    f"{declared.upper()} (GNDCTRL_AGENT_CLASS).\n"
                    f"Do not retry. Tell the user this task needs a heavier agent for this zone."
                )

    # ── 4. Doc-read gate (v1) ─────────────────────────────────────────────────
    if AGENT == "claude":
        if doc_read_this_session(canon["transcript"], docs):
            return
    elif ledger_has_read(canon["session_id"], docs):
        return

    preferred = os.path.join(govern_dir, os.path.basename(govern_dir) + ".gndctrl")
    if preferred not in docs:
        preferred = docs[0]
    zone_hint = f" It is governed by zone {zid} ({z['stability']})." if z else ""
    how = ("Grep it to locate the zone and Read just that range" if AGENT == "claude"
           else f"locate the zone and {_READ_HINT[AGENT]} — just that range")
    deny(
        "⛔ gndctrl Air Traffic Control — edit not cleared.\n"
        f"Before editing {relfile} you must read the part of the governing project document "
        f"that covers it:\n    {preferred}\n{zone_hint}\n"
        "Read the RELEVANT section, not the whole file: read the zone registry to find which "
        "zone owns this file, then that zone's @gndctrl markers / gotchas / logbook. For a "
        f"large doc, {how} — do NOT page the "
        f"entire document. A targeted, partial {'Read' if AGENT == 'claude' else 'read'} satisfies this gate. Then retry this edit. "
        "(Reading the governing document before you touch its code is the whole point of "
        "gndctrl — editing first is the #1 recurring failure.)"
    )


def main():
    if os.environ.get("ATC_EDIT_GATE_OFF") == "1":
        allow()

    try:
        data = json.load(sys.stdin)
    except Exception:
        allow()
    if not isinstance(data, dict):
        allow()

    try:
        canon = normalize(data)
        canon["raw"] = data
    except Exception:
        allow()

    if AGENT != "claude":
        # Non-Claude runtimes: this hook also sees reads, so it can keep the
        # per-session read ledger that stands in for Claude's transcript proof.
        if canon["kind"] == "read":
            record_reads(canon["session_id"], canon["paths"])
            allow()
        if canon["kind"] == "shell":
            record_reads(canon["session_id"], shell_reads(canon["command"], canon["cwd"]))
            allow()

    if canon["kind"] != "edit" or not canon["paths"]:
        allow()

    for fp in canon["paths"]:
        try:
            check_edit(fp, canon)
        except SystemExit:
            raise
        except Exception:
            continue  # fail open on internal error for this path
    allow()


if __name__ == "__main__":
    main()
