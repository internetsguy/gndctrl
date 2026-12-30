#!/usr/bin/env python3
"""
gndctrl Air Traffic Control — channel gate (PreToolUse: Bash|Edit|Write|NotebookEdit).

The edit and ops gates clear an action once the governing document has been Read.
That is right for an agent working at a keyboard. It is wrong for a turn that
arrived through a Claude Code CHANNEL (for example a robot's voice channel): there,
anyone in the room can start a turn and a spoken "yes" can answer a permission
prompt, so "the agent read the doc" is not a clearance anyone should trust.

This hook adds a third clearance level, per channel: on a turn that came in through
a configured channel, actions in the policy's locked set are DENIED and nothing in
the session clears them — not a doc read, not an allow rule, not a spoken yes. On
every other turn the hook does nothing at all; the edit and ops gates keep working
as before.

How a channel turn is recognised: Claude Code records each incoming message in the
session transcript, which the other gates already read. A channel event carries a
`<channel source="NAME" ...>` tag. The hook walks the transcript and takes the most
recent turn start: a human message (typed turn) or an entry carrying the channel
tag (channel turn). Tool results and assistant messages are never turn starts, so
nothing the agent prints or reads can turn a channel turn into a typed one.

What it denies on a channel turn (policy fields in brackets):
  - a Bash command matching a pattern               [locked_commands]
  - running a script, or inline code (-c), whose text mentions a locked module or
    matches a locked pattern — comments count       [locked_imports, locked_commands]
  - running a script that resolves to a locked zone [registries, locked_zones]
  - editing a file in a locked zone or a protected path, or a Bash command that
    could write to a protected path                 [protected_paths]
It checks what a command RUNS, not what it mentions: `cat motor.py` passes,
`python3 motor.py` does not.

DATA-DRIVEN: no platform rules live here. Policy: ATC_CHANNEL_POLICY env, else
~/.claude/atc-channel-policy.json (sample: atc-channel-policy.sample.json). Edit
the policy, never this hook. No policy file = the hook does nothing.

FAILURE MODE — the one deliberate difference from the other gates. They fail open
on any internal error so a hook bug never bricks editing. This one fails OPEN on
typed turns (it never acts there) and fails CLOSED on a channel turn: if it cannot
decide (unreadable policy, unreadable registry, internal error), it denies the run
or edit. A channel turn can always be redone from the keyboard; a wrong allow on a
voice turn can move hardware. Set "fail_closed": false in the policy to fail open.

Limits: a command built to hide what it runs (encoded payloads, code fetched at
run time, scripts sourced more than one level deep) can get past pattern and text
checks. This is a fence, not a sandbox; keep physical safeguards.

Disable: remove the PreToolUse entry from ~/.claude/settings.json, or set env
ATC_CHANNEL_GATE_OFF=1 in the environment Claude Code starts with (a prefix on an
agent's command does not reach the hook).
"""
import sys, os, re, json, glob, fnmatch, shlex

# Most-restrictive ranking. Keep in sync with atc-edit-gate.py / models.py.
_STABILITY_RANK = {"deprecated": 0, "experimental": 1, "active": 2,
                   "stable": 3, "sensitive": 4, "locked": 5}

_MAX_SCRIPT_BYTES = 1_000_000
_INTERPRETERS_PY = re.compile(r"^(python|python3|python3\.\d+|pypy3?)$")
_INTERPRETERS_SH = {"bash", "sh", "zsh", "dash", "ksh"}
_INTERPRETERS_FILE = {"node", "bun", "deno", "perl", "ruby", "php", "lua", "Rscript"}
_SOURCE = {"source", "."}
# Wrappers that run the command after them. Value = flags that take an argument.
_WRAPPERS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U"},
    "env": {"-u", "-C", "-S"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p"},
    "stdbuf": {"-i", "-o", "-e"},
    "nohup": set(), "exec": set(), "time": set(), "setsid": set(),
    "command": set(), "builtin": set(), "xargs": {"-I", "-n", "-P", "-d", "-L", "-s", "-E", "-a"},
    "uv": set(), "poetry": set(), "pipenv": set(),
}
_WRAPPER_SUBCMD = {"uv": {"run"}, "poetry": {"run"}, "pipenv": {"run"}}
_READONLY = {"cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ls",
             "wc", "stat", "file", "jq", "diff", "cmp", "md5sum", "sha256sum", "echo",
             "printf", "true", "test", "[", "pwd", "realpath", "readlink", "dirname",
             "basename", "find", "tree", "git"}
_GIT_READONLY = {"status", "diff", "log", "show", "blame", "ls-files", "grep", "rev-parse"}


def allow():
    sys.exit(0)


def deny(reason: str):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


class GateError(Exception):
    pass


# ── Policy ────────────────────────────────────────────────────────────────────

def policy_path():
    return os.environ.get("ATC_CHANNEL_POLICY") or os.path.expanduser("~/.claude/atc-channel-policy.json")


def load_policy():
    """(policy dict | None if no file, error string | None)."""
    p = policy_path()
    if not os.path.exists(p):
        return None, None
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return {}, "policy is not a JSON object"
        return raw, None
    except Exception as e:
        return {}, f"policy unreadable ({type(e).__name__})"


def policy_channels(pol):
    ch = pol.get("channels") or pol.get("channel") or []
    if isinstance(ch, str):
        ch = [ch]
    return [str(c) for c in ch if str(c).strip()]


# ── Which turn is this? ───────────────────────────────────────────────────────

def _channel_re(channels):
    if channels:
        names = "|".join(re.escape(c) for c in channels)
    else:
        names = r"[\w.:-]+"  # unknown policy: any channel counts
    # Matches the tag whether stored raw or JSON-escaped (source=\"name\").
    return re.compile(r"<channel\s+source=\\?[\"']?(" + names + r")\\?[\"'\s>]")


def _content_kind(content):
    """'human' if the message holds human-written text, 'tool' if it is only tool
    results, None if empty."""
    if isinstance(content, str):
        return "human" if content.strip() else None
    if isinstance(content, list):
        kinds = set()
        for b in content:
            if isinstance(b, dict):
                kinds.add("tool" if b.get("type") == "tool_result" else "human")
            elif isinstance(b, str) and b.strip():
                kinds.add("human")
        if "human" in kinds:
            return "human"
        if "tool" in kinds:
            return "tool"
    return None


def channel_of_turn(transcript_path, channels):
    """Channel name if the current turn started from a channel event, else None.
    Raises GateError if the transcript exists but cannot be read."""
    if not transcript_path or not os.path.exists(transcript_path):
        return None  # no transcript (SDK, tests): nothing to go on — treat as typed
    tag = _channel_re(channels)
    current = None
    try:
        with open(transcript_path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                typ = obj.get("type")
                if typ == "assistant":
                    continue
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                kind = _content_kind(msg.get("content")) if typ == "user" else None
                if typ == "user" and kind == "tool":
                    continue  # tool output is never a turn start
                m = tag.search(line)
                if m:
                    current = m.group(1)
                elif typ == "user" and kind == "human" and not obj.get("isMeta") \
                        and not obj.get("isCompactSummary"):
                    current = None  # a typed (non-channel) message started a turn
    except Exception as e:
        raise GateError(f"transcript unreadable ({type(e).__name__})")
    return current


# ── Zones ─────────────────────────────────────────────────────────────────────

def load_registries(paths):
    """[(govern_dir, {zone: {'stability','paths'}})]. Raises GateError if a listed
    registry cannot be parsed (PyYAML missing counts)."""
    out = []
    if not paths:
        return out
    try:
        import yaml
    except Exception:
        raise GateError("PyYAML missing, zones cannot be resolved")
    for p in paths:
        p = os.path.abspath(os.path.expanduser(str(p)))
        try:
            with open(p, encoding="utf-8") as f:
                raw = yaml.safe_load(f)
        except Exception as e:
            raise GateError(f"registry {p} unreadable ({type(e).__name__})")
        zones = {}
        for zid, z in ((raw or {}).get("zones") or {}).items():
            if isinstance(z, dict):
                zones[str(zid)] = {
                    "stability": str(z.get("stability", "active")).lower(),
                    "paths": [str(x).strip() for x in (z.get("paths") or []) if str(x).strip()],
                }
        out.append((os.path.dirname(p), zones))
    return out


def zones_for_file(registries, abspath):
    """Every zone (in every registry whose root holds the file) matching it."""
    hits = []
    for root, zones in registries:
        try:
            rel = os.path.relpath(abspath, root)
        except ValueError:
            continue
        if rel.startswith(".."):
            continue
        for zid, z in zones.items():
            for pat in z["paths"]:
                pat = pat.lstrip("./") if pat.startswith("./") else pat
                if rel == pat or fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel, pat.rstrip("/") + "/*"):
                    hits.append(zid)
                    break
    return hits


# ── Reading a command ─────────────────────────────────────────────────────────

_SPLIT = re.compile(r"\|\||&&|[;|&\n]|\$\(|`|\)|\(")
_OPS = set(";&|()")


def _quoted_segments(command):
    """Split on shell operators outside quotes. None if quotes don't balance."""
    try:
        lex = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=";&|()")
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return None
    out, cur = [], []
    for t in toks:
        if t and set(t) <= _OPS:
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        out.append(cur)
    return out


def _naive_segments(command):
    """Split on operators anywhere, quotes or not, so code hidden inside quotes,
    $( ) or backticks is still seen. May over-read; that only adds denies."""
    out = []
    for seg in _SPLIT.split(command):
        seg = seg.strip()
        if not seg:
            continue
        try:
            out.append(shlex.split(seg))
        except ValueError:
            out.append(seg.split())
    return out


def token_segments(command):
    segs = _quoted_segments(command) or []
    seen = {tuple(s) for s in segs}
    for s in _naive_segments(command):
        if tuple(s) not in seen:
            segs.append(s)
            seen.add(tuple(s))
    return segs



def strip_wrappers(toks):
    """Drop VAR=value prefixes and wrappers (sudo, env, timeout ...)."""
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            i += 1
            continue
        base = os.path.basename(t)
        if base in _WRAPPERS:
            takes = _WRAPPERS[base]
            i += 1
            if base in _WRAPPER_SUBCMD and i < n and toks[i] in _WRAPPER_SUBCMD[base]:
                i += 1
            if base == "timeout":
                while i < n and toks[i].startswith("-"):
                    i += 2 if toks[i] in takes else 1
                i += 1  # the duration
                continue
            while i < n and toks[i].startswith("-"):
                i += 2 if toks[i] in takes else 1
            continue
        break
    return toks[i:]


def run_targets(command, cwd, depth=0):
    """[(kind, value)] for what the command runs: ('file', abspath) or
    ('code', text) or ('module', name)."""
    out = []
    if depth > 3:
        return out
    for seg in token_segments(command):
        toks = strip_wrappers(seg)
        if not toks:
            continue
        prog = toks[0]
        base = os.path.basename(prog)
        args = toks[1:]

        def path_of(a):
            a = os.path.expanduser(os.path.expandvars(a))
            return os.path.abspath(os.path.join(cwd, a)) if not os.path.isabs(a) else a

        if _INTERPRETERS_PY.match(base):
            j = 0
            while j < len(args):
                a = args[j]
                if a == "-c" and j + 1 < len(args):
                    out.append(("code", args[j + 1]))
                    break
                if a == "-m" and j + 1 < len(args):
                    out.append(("module", args[j + 1]))
                    break
                if a.startswith("-"):
                    j += 1
                    continue
                out.append(("file", path_of(a)))
                break
        elif base in _INTERPRETERS_SH:
            j = 0
            while j < len(args):
                a = args[j]
                if a == "-c" and j + 1 < len(args):
                    out.append(("code", args[j + 1]))
                    out.extend(run_targets(args[j + 1], cwd, depth + 1))
                    break
                if a.startswith("-"):
                    j += 1
                    continue
                out.append(("file", path_of(a)))
                break
        elif base in _SOURCE or base in _INTERPRETERS_FILE:
            for a in args:
                if not a.startswith("-"):
                    out.append(("file", path_of(a)))
                    break
        elif "/" in prog or os.path.isfile(path_of(prog)) and not _on_path(prog):
            out.append(("file", path_of(prog)))
    return out


def _on_path(prog):
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d and os.path.isfile(os.path.join(d, prog)):
            return True
    return False


def may_write(command):
    """True unless every segment is a read-only program and there is no
    output redirection."""
    if re.search(r"(^|[^0-9&<>])>{1,2}(?!&)|\btee\b|\bdd\b", command):
        return True
    for seg in token_segments(command):
        toks = strip_wrappers(seg)
        if not toks:
            continue
        base = os.path.basename(toks[0])
        if base not in _READONLY:
            return True
        if base == "find" and any(t in ("-delete", "-exec", "-execdir", "-ok", "-fprint") for t in toks):
            return True
        if base == "git" and (len(toks) < 2 or toks[1] not in _GIT_READONLY):
            return True
    return False


# ── Protected paths ───────────────────────────────────────────────────────────

def _protected_forms(entry):
    """Strings to look for in a command for one protected_paths entry."""
    e = str(entry)
    home = os.path.expanduser("~")
    forms = {e}
    ex = os.path.expanduser(e)
    forms.add(ex)
    if ex.startswith(home + "/"):
        tail = ex[len(home) + 1:]
        forms.update({"~/" + tail, "$HOME/" + tail, "${HOME}/" + tail})
    return forms


def path_is_protected(abspath, protected):
    for entry in protected:
        e = os.path.expanduser(str(entry))
        if any(ch in e for ch in "*?["):
            if fnmatch.fnmatch(abspath, e) or fnmatch.fnmatch(os.path.basename(abspath), e):
                return entry
        elif e.endswith("/"):
            if (abspath + "/").startswith(os.path.abspath(e) + "/"):
                return entry
        elif os.path.abspath(e) == abspath:
            return entry
    return None


def command_mentions_protected(command, protected):
    for entry in protected:
        e = str(entry)
        if any(ch in e for ch in "*?["):
            # *.gndctrl → look for the suffix
            suffix = e.lstrip("*")
            if suffix and suffix in command:
                return entry
            continue
        for form in _protected_forms(e):
            if form and form in command:
                return entry
        # a dot-directory like ~/.claude/ also counts by its last part
        last = os.path.basename(os.path.normpath(os.path.expanduser(e)))
        if last.startswith(".") and re.search(r"(^|[\s/'\"=])" + re.escape(last) + r"(/|\b)", command):
            return entry
    return None


# ── Text checks ───────────────────────────────────────────────────────────────

def text_hits(text, imports, patterns):
    for name in imports:
        if re.search(r"(?<![\w.])" + re.escape(name) + r"(?![\w])", text):
            return f"mentions {name}"
    for pat in patterns:
        try:
            if re.search(pat, text):
                return f"matches {pat}"
        except re.error:
            continue
    return None


def read_script(path):
    if not os.path.exists(path):
        return None  # nothing to run
    if not os.path.isfile(path):
        return ""
    if os.path.getsize(path) > _MAX_SCRIPT_BYTES:
        raise GateError(f"{path} is too large to check")
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except Exception as e:
        raise GateError(f"{path} unreadable ({type(e).__name__})")


# ── Decision ──────────────────────────────────────────────────────────────────

def _deny_msg(channel, what):
    return (
        f"⛔ gndctrl Air Traffic Control — blocked on a {channel} channel turn: {what}.\n"
        "This action is locked for turns that arrive through this channel. Nothing in the "
        "session clears it: not reading a document, not an allow rule, not a spoken or typed "
        "yes. Do not retry it or look for another way to do it. Tell the user in one short "
        "sentence that gndctrl blocked it on a channel turn and that it can be done from "
        "the keyboard."
    )


def decide(data, pol, channel):
    tool = data.get("tool_name")
    ti = data.get("tool_input") or {}
    cwd = data.get("cwd") or os.getcwd()
    imports = [str(x) for x in (pol.get("locked_imports") or [])]
    patterns = [str(x) for x in (pol.get("locked_commands") or [])]
    protected = [str(x) for x in (pol.get("protected_paths") or [])]
    locked_zones = set(str(x) for x in (pol.get("locked_zones") or []))
    registries = load_registries(pol.get("registries") or []) if locked_zones else []

    if tool in ("Edit", "Write", "NotebookEdit"):
        fp = ti.get("file_path") or ti.get("notebook_path") or ""
        if not fp:
            return None
        fp = os.path.abspath(os.path.join(cwd, os.path.expanduser(fp)))
        hit = path_is_protected(fp, protected)
        if hit:
            return f"editing {fp} (protected path {hit})"
        zs = [z for z in zones_for_file(registries, fp) if z in locked_zones]
        if zs:
            return f"editing {fp} (zone {zs[0]})"
        return None

    if tool != "Bash":
        return None
    command = ti.get("command") or ""
    if not command.strip():
        return None

    for pat in patterns:
        try:
            if re.search(pat, command):
                return f"the command matches the locked pattern {pat}"
        except re.error:
            continue

    hit = command_mentions_protected(command, protected)
    if hit and may_write(command):
        return f"the command could change a protected path ({hit})"

    for kind, val in run_targets(command, cwd):
        if kind == "module":
            why = text_hits(val.replace(".", " "), imports, [])
            if why:
                return f"running module {val}, which {why}"
            continue
        if kind == "code":
            why = text_hits(val, imports, patterns)
            if why:
                return f"running inline code that {why}"
            continue
        path = val
        zs = [z for z in zones_for_file(registries, path) if z in locked_zones]
        if zs:
            return f"running {path} (zone {zs[0]})"
        if path_is_protected(path, protected):
            return f"running {path} (protected path)"
        text = read_script(path)
        if text:
            why = text_hits(text, imports, patterns)
            if why:
                return f"running {path}, which {why}"
    return None


def main():
    if os.environ.get("ATC_CHANNEL_GATE_OFF") == "1":
        allow()
    try:
        data = json.load(sys.stdin)
    except Exception:
        allow()
    if not isinstance(data, dict) or data.get("tool_name") not in ("Bash", "Edit", "Write", "NotebookEdit"):
        allow()

    pol, pol_err = load_policy()
    if pol is None:
        allow()  # not configured
    channels = policy_channels(pol) if not pol_err else []
    fail_closed = pol.get("fail_closed", True) is not False if not pol_err else True

    try:
        channel = channel_of_turn(data.get("transcript_path") or "", channels)
    except GateError as e:
        if fail_closed:
            deny(_deny_msg("channel", f"the gate could not tell which turn this is ({e})"))
        allow()
    if not channel:
        allow()  # typed turn: not this gate's business

    if pol_err:
        deny(_deny_msg(channel, f"the channel policy could not be read ({pol_err})"))

    try:
        why = decide(data, pol, channel)
    except GateError as e:
        if fail_closed:
            deny(_deny_msg(channel, f"the gate could not check this action ({e})"))
        allow()
    except Exception as e:
        if fail_closed:
            deny(_deny_msg(channel, f"the gate hit an internal error ({type(e).__name__})"))
        allow()
    if why:
        deny(_deny_msg(channel, why))
    allow()


if __name__ == "__main__":
    main()
