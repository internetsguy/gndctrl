#!/usr/bin/env python3
"""
gndctrl Air Traffic Control — ops gate (PreToolUse: Bash).

The edit gate (`atc-edit-gate.py`) clears EDITS to governed files. But the actions
that take a platform DOWN are COMMANDS — a service restart, a DNS reload, a container
recreate. Those are otherwise ungated: an agent can run a documented-dangerous command
with a cross-zone side effect and never read the hazard. (Seen in the wild: a routine
service-restart command changed a core container's internal IP and locked every tenant
out — the hazard was documented in the right zone, but *running the command* surfaced
nothing, because edits are gated and commands are not. This closes that gap.)

This hook makes ops hazards mechanical, mirroring the edit gate: when a Bash command
matches a governed hazard, it DENIES until the governing document has been Read this
session. The agent reads the hazard, understands the blast radius + recovery, then
retries. The user is never prompted. Together the two gates are Air Traffic Control:
edits and commands, both cleared before takeoff.

DATA-DRIVEN — the hook has NO platform-specific rules. It reads a hazard registry
(ATC_OPS_HAZARDS env, else ~/.claude/atc-ops-hazards.json). Each hazard:
    {"id","pattern"(regex on the command),"doc"(file to read),"severity","reason"}
Add/adjust hazards by editing that file — never this code. That's what makes the
gate portable to any platform installing gndctrl.

Fail-OPEN on any internal error (never brick the shell because of a hook bug).
Fail-CLOSED only on the deterministic "this command is a known hazard and you have
not read its doc this session."

Multi-agent: installed with `--agent <name>` the same file gates the shell tool of
Codex CLI (Bash), Cursor (Shell), Gemini CLI and Qwen Code (run_shell_command),
Hermes Agent (terminal), goose (shell) and OpenCode (bash).
Outside Claude Code the "doc read this session" proof comes from the shared read
ledger (see atc-edit-gate.py), which both gates write when the agent reads a doc.

Disable: set ATC_OPS_GATE_OFF=1, or remove the Bash PreToolUse entry from
~/.claude/settings.json.
"""
import sys, os, json, re, glob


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


def _registry_paths():
    env = os.environ.get("ATC_OPS_HAZARDS")
    if env:
        yield env
    yield os.path.expanduser("~/.claude/atc-ops-hazards.json")


def _load_hazards():
    for p in _registry_paths():
        try:
            if p and os.path.exists(p):
                with open(p) as f:
                    return json.load(f).get("hazards", [])
        except Exception:
            return []  # malformed registry → fail open (no gating)
    return []


def _doc_read_this_session(transcript_path: str, doc: str) -> bool:
    """True iff the transcript holds a GENUINE Read tool_use whose file_path is `doc`
    (abs path or basename match) — NOT a mere co-occurrence of 'Read' + the filename in
    prose, injected context, or this gate's own prior deny message (the substring version
    of this check false-satisfied after one denial, because the deny reason itself contains
    the doc path). Same proof as the edit gate — keep the two in sync."""
    if not transcript_path or not os.path.exists(transcript_path):
        return True  # can't verify → fail open (don't block on missing transcript)
    doc_abs = os.path.abspath(doc)
    doc_base = os.path.basename(doc)
    try:
        with open(transcript_path, errors="ignore") as f:
            for line in f:
                if doc_base not in line or "Read" not in line:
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
                    if os.path.abspath(fp2) == doc_abs or os.path.basename(fp2) == doc_base:
                        return True
    except Exception:
        return True  # fail open on transcript read error
    return False


def main():
    if os.environ.get("ATC_OPS_GATE_OFF") == "1":
        allow()
    try:
        data = json.load(sys.stdin)
    except Exception:
        allow()
    if not isinstance(data, dict):
        allow()
    try:
        canon = normalize(data)
    except Exception:
        allow()
    if canon["kind"] != "shell":
        allow()
    command = canon["command"]
    if not command:
        allow()

    hazards = _load_hazards()
    if not hazards:
        allow()

    session = canon["session_id"]
    if AGENT != "claude":
        # Remember reads of hazard docs (and *.gndctrl docs) done through the shell,
        # so a later hazardous command in the same session is cleared.
        wanted = {os.path.basename(h.get("doc") or "") for h in hazards if h.get("doc")}
        record_reads(session, shell_reads(command, canon["cwd"], wanted) +
                     shell_reads(command, canon["cwd"]))

    transcript = canon["transcript"]
    for hz in hazards:
        pattern = hz.get("pattern")
        doc = hz.get("doc")
        if not pattern or not doc:
            continue
        try:
            if not re.search(pattern, command):
                continue
        except re.error:
            continue  # bad regex in registry → skip that hazard, don't block
        if AGENT == "claude":
            if _doc_read_this_session(transcript, doc):
                continue  # already read the hazard doc this session → allow
        elif ledger_has_read(session, [os.path.expanduser(doc)]):
            continue
        sev = hz.get("severity", "high")
        reason = hz.get("reason", "")
        how = ("Grep/Read the relevant zone (not the whole file)" if AGENT == "claude"
               else f"Locate the relevant zone and {_READ_HINT[AGENT]} (not the whole file)")
        deny(
            f"⛔ gndctrl Air Traffic Control — ops command not cleared (severity: {sev}).\n"
            f"This command is a governed hazard. Before running it, read the governing "
            f"document so you know the blast radius and recovery:\n    {doc}\n"
            + (f"\n{reason}\n" if reason else "")
            + f"\n{how}, then retry the command. "
            "This gate exists because the most dangerous actions on a platform are commands, "
            "not edits — and a documented hazard is worthless if nobody reads it before "
            "acting. (Override for one command only if you're certain: ATC_OPS_GATE_OFF=1.)"
        )
    allow()


if __name__ == "__main__":
    main()
