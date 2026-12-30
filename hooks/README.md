# Air Traffic Control — gndctrl's read-before-act clearance gates

**Air Traffic Control (ATC)** is gndctrl's clearance layer: the pieces that require an
agent to get clearance — read the governing document — *before it acts*. It's one part of
gndctrl's broader enforcement (which also includes the dispatch gate and zone locks), not
the whole of it. ATC's job is narrow and mechanical: "read the governing document before
you act" stops being prose nobody follows and becomes a tripwire that self-corrects.

These are pre-tool hooks for [Claude Code](https://claude.com/claude-code), Codex,
Cursor, Gemini CLI, Qwen Code, Hermes Agent, goose and OpenCode, including when those
agents run local models through Ollama (see [Other agents](#other-agents) below).
They deny a tool call with a reason; the agent reads the named document, then retries. The user is
never prompted. There are two deny gates — edits and commands — plus a session-start injector that
announces governance when a session opens, and an optional channel gate for turns that arrive
through a Claude Code channel:

| Hook | File | Event · what it does |
|---|---|---|
| **Edit gate** | `atc-edit-gate.py` | `PreToolUse` · denies any `Edit`/`Write`/`NotebookEdit` inside a gndctrl-governed project until its `.gndctrl` is read; v2 also enforces locked zones, zone locks, and class floors |
| **Ops gate** | `atc-ops-gate.py` | `PreToolUse` · denies any `Bash` command matching a governed **ops hazard** until its doc is read |
| **Session-start** | `atc-session-start.py` | `SessionStart` · announces governed projects + the pre-flight rule at session open (injects context, never denies) |
| **Channel gate** | `atc-channel-gate.py` | `PreToolUse` · on a turn from a configured Claude Code channel, denies listed commands, locked-zone scripts and protected-path edits; nothing clears it. Inert without a policy file |

`install.sh` installs and wires all of these automatically, for Claude Code and (except
the channel gate, which reads Claude Code's own channel events) for any of the other
agents below that it finds installed. The sections below document
what each does and how to configure it; you only touch this by hand if you want to
customize.

---

## The edit gate (`atc-edit-gate.py`) — v2, zone-aware

v1 gated one thing: no edit inside a governed project until the governing `*.gndctrl`
was Read this session. v2 keeps that and adds zone-level enforcement, backported from
the reference platform's dispatch gate. Checks run in order; first deny wins:

1. **Locked zone.** The edited file resolves to a zone with `stability: locked` →
   deny, always. Reading the doc does not clear it; locked means human clearance only.
   The deny message instructs the agent to present its change as a diff and stop.
2. **Zone lock.** A *different* live agent holds the file's zone in `.gndctrl.locks` →
   deny, naming the holder. Your own lock (matching session id, or a holder PID that is
   an ancestor of the hook process) passes. Locks from a different host are always
   respected — the hook can't judge another machine's PIDs. Stale locks (dead PID, same
   host) are ignored, so a crashed agent never wedges a zone.
3. **Weight class.** The zone declares `minimum_agent_class` AND the environment
   declares `GNDCTRL_AGENT_CLASS` below it → deny. Class is **declared, never
   inferred**: if the env var is unset, no class check runs. Set it per session or per
   provider (`GNDCTRL_AGENT_CLASS=heavy`).
4. **Doc-read.** The v1 gate, unchanged: deny until the governing `*.gndctrl` has been
   genuinely Read this session (verified as an actual `Read` tool_use in the transcript,
   not a mention of the filename in prose). The deny message now names the resolved zone
   and its stability so the agent can Grep straight to the right section.

**Editing the zone file itself.** Upkeep of the `.gndctrl` (logbook entries, notes,
gotchas, version bumps) goes straight through. An edit that changes the zone registry
(adds or removes a zone, or changes a zone's `stability`, `paths` or
`minimum_agent_class`), deletes the doc, or leaves it unparseable is a high-level change,
because it changes what every agent may edit:

- **Claude Code:** the hook answers `ask`. You get an OK prompt that lists the exact
  changes (for example `VAULT stability locked → active`), and the agent is told at the
  same moment that it's about to make a governance change and must not work around a no.
- **Every other agent:** none of them has an `ask` a hook can rely on for edits, so the first
  attempt is denied with the same warning and an instruction to get your OK. The same
  edit retried in the same session then goes through once; a different change warns
  again. That retry is on the agent's honour. Cursor shows you the warning's first line.

Zone detection compares the parsed zones before and after the edit (PyYAML). Without
PyYAML it compares the zone-related lines instead. For a Codex patch it looks at the
changed lines. When a tool's input doesn't show the new text, it treats the edit as a
zone change. Turn the prompt off with `ATC_ZONE_FILE_PROMPT_OFF=1`; locked zones stay
hard blocks either way.

**How the file resolves to a zone:** the hook parses the project `.gndctrl` zone
registry and matches the file against each zone's `paths[]` patterns. When more than one
zone matches (a broad `"*"` catch-all and a specific `"legal/*"` locked zone), the
**most restrictive stability wins** — a locked file never slips through because a
permissive zone matched first.

**Degradation ladder (all fail-open):** zone parsing needs PyYAML. If PyYAML is missing,
the doc is malformed, or the registry is empty, checks 1–3 skip and check 4 still runs —
the hook never needs more than the stdlib to do its base job. Any internal error anywhere
allows the edit: a hook bug must never brick editing. The gate fails **closed** only on
the deterministic cases: locked zone, live foreign lock, declared class below floor, doc
not read.

Disable: `ATC_EDIT_GATE_OFF=1`, or remove the PreToolUse entry from
`~/.claude/settings.json`.

## The ops gate (`atc-ops-gate.py`)

The edit gate clears **edits**; but the actions that take a platform *down* are
**commands** — a service restart, a DNS reload, a container recreate. Those are otherwise
ungated. This hook closes that gap: when a Bash command matches a governed **ops hazard**,
it blocks until the hazard's governing document has been read in the current session.

It is **data-driven** — the hook contains no platform-specific rules. It reads a hazard
registry; you describe your platform's dangerous commands there and never touch the hook.

### Hazard registry

`install.sh` seeds `~/.claude/atc-ops-hazards.json` from `atc-ops-hazards.sample.json`.
Edit that file (or point `ATC_OPS_HAZARDS` at any path) and replace the examples with your
own hazards. Each entry:

| field | meaning |
|---|---|
| `id` | short identifier |
| `pattern` | Python regex matched against the full command string |
| `doc` | the governing document that must be read this session before the command runs |
| `severity` | free-form label surfaced in the deny message (`outage`, `catastrophic`, …) |
| `reason` | one or two sentences: the blast radius and the safe alternative/recovery |

Guidance: gate the **raw dangerous command**, not a safe wrapper (gate `docker restart
core-app`, not the health-checked deploy script that supersedes it). Point `doc` at the
zone that actually documents the hazard, so reading it teaches the recovery.

- **Fail-open** on any internal error, a missing/malformed registry, or an unverifiable
  transcript. **Fail-closed** only on the deterministic case: the command matches a hazard
  *and* its doc has not been read this session.
- **Escape hatch:** `ATC_OPS_GATE_OFF=1` disables the gate for a command you're sure of.

### Investigation tripwires

The ops gate's hazards don't have to be commands. A hazard whose `pattern` matches a
**path** fires on any Bash command that touches that path — `grep`, `cat`, `ls`,
`sqlite3`, anything — which turns the ops gate into a *read-before-you-diagnose* gate:

```json
{
  "id": "billing-investigate",
  "pattern": "/srv/myapp/billing/",
  "doc": "/srv/myapp/myapp.gndctrl",
  "severity": "info",
  "reason": "Read the BILLING zone registry entry before inspecting or asserting anything about this code. One read satisfies the whole session."
}
```

This pattern earned its place after a real incident: an agent spent hours of raw
grep/sqlite spelunking on a billing problem, re-deriving from scratch what the billing
zone's gotchas already said. Edits were gated; *investigation* wasn't — so the documented
knowledge was never loaded. An `info`-severity path tripwire closes that gap: the first
command that wanders into the zone gets denied once, the agent reads the zone doc, and
every subsequent command flows freely.

Use `severity: info` for these (they're guidance loads, not outage risks) and scope the
`pattern` to the zone's directory, not the whole project — the goal is one forced read
of the right section, not friction on everything.

## The session-start injector (`atc-session-start.py`)

A `SessionStart` hook that closes the cold-start gap: without it, an agent only
discovers gndctrl when the edit gate denies its first edit. With it, every session opens
already knowing which projects are governed and what the rules are — the tripwires
become the backstop instead of the introduction.

At session open it scans from the session's working directory — **up** to find an
enclosing governed project, and **down** (3 levels, common junk dirs pruned) to find
governed subprojects — and injects a context block listing every reachable `*.gndctrl`
plus the three standing rules: read the governing doc before editing, locked zones are
human-clearance only, one agent per zone at a time.

In an ungoverned directory it injects nothing and stays silent. Pure stdlib, fail-open.
Disable: `ATC_SESSION_START_OFF=1`, or remove the SessionStart entry from
`~/.claude/settings.json`.

---

## The channel gate (`atc-channel-gate.py`)

The edit and ops gates clear an action once its governing doc has been Read. That is
the right bar for an agent at a keyboard. It is the wrong bar for a turn that arrives
through a [Claude Code channel](https://code.claude.com/docs/en/channels), such as a
robot's voice channel: anyone in the room can start that turn, and a spoken "yes" can
answer a permission prompt. The channel gate adds a level nothing in the session can
clear: on a channel turn, the actions you list are denied — no doc read, allow rule or
yes gets them through. On every other turn the hook does nothing.

**How it tells the turns apart.** Claude Code writes each incoming message to the
session transcript (the same file the other gates read). A channel event carries a
`<channel source="NAME" ...>` tag. The gate takes the latest turn start: a human
message (typed) or an entry carrying the tag (channel). Tool results and assistant
text are never turn starts, so nothing the agent prints or reads changes the verdict.

**What it denies on a channel turn** (policy fields in brackets):

| Check | Example |
|---|---|
| Bash command matches a pattern `[locked_commands]` | `curl localhost:9000/arm`, `i2cset ...` |
| A script it runs, or `-c` code, mentions a locked module or pattern — comments count `[locked_imports]` | `python3 tools/servo_centre.py` (imports `serial`) |
| A script it runs is in a locked zone of a listed registry — any matching zone, not only the most restrictive `[registries, locked_zones]` | `python3 apps/vision/tracking_client.py` (MOTION) |
| `python3 -m` with a locked module | `python3 -m serial.tools.miniterm` |
| Edit/Write in a locked zone or protected path; Bash that could write a protected path `[protected_paths]` | `sed -i ... my-device.gndctrl`, `>> ~/.claude/settings.json` |

It checks what a command **runs**, not what it mentions: `cat tools/servo_centre.py`
passes, `python3 tools/servo_centre.py` does not. It sees through `sudo`, `env`,
`timeout`, `nohup`, `VAR=value` prefixes, `bash -c '...'`, chains (`;`, `&&`, `|`) and
`source`. A script that doesn't exist is allowed (nothing runs).

**Policy.** `ATC_CHANNEL_POLICY`, else `~/.claude/atc-channel-policy.json`. No file =
the hook is a no-op, so installing it changes nothing until you write one. Start from
`atc-channel-policy.sample.json`, which is an example for a device with a voice channel:
replace every value with your own. `channel` (or a `channels` list) names the channel
source(s) to gate.

**Failure mode — the one deliberate difference from the other gates.** They fail open
so a hook bug never bricks editing. This gate fails open on typed turns (it never acts
there) but fails **closed** on a channel turn: if it can't read the policy, a registry
(PyYAML missing counts) or a script, it denies the run or edit. A channel turn can
always be redone from the keyboard; a wrong allow on a voice turn can move hardware.
Set `"fail_closed": false` to fail open instead.

**Limits.** A command built to hide what it runs (encoded payloads, code fetched at run
time, a script that sources another that sources a third) can get past text checks.
It is a fence, not a sandbox — keep physical safeguards and the channel server's own
checks.

**Tests.** `python3 -m unittest discover -s tests -v` (stdlib; PyYAML for the zone
cases). They only feed the hook JSON; nothing is executed.

Disable: remove its PreToolUse entry, or start Claude Code with
`ATC_CHANNEL_GATE_OFF=1` in its environment.

---

## Install

The recommended path is the repo installer, which copies both hooks, seeds the hazard
registry, and merges the `PreToolUse` entries into `~/.claude/settings.json` idempotently.
Set `GNDCTRL_REF=<branch or tag>` to install from something other than the pinned release:

```bash
curl -fsSL https://raw.githubusercontent.com/internetsguy/gndctrl/master/install.sh | bash
```

> **Upgrading from v1 — one intentional behavior change.** The edit gate now enforces
> **locked zones**: an agent can no longer edit a `stability: locked` zone even after
> reading the governing doc (human clearance only). It also respects zone locks and, when
> `GNDCTRL_AGENT_CLASS` is set, per-zone class floors. If an upgrade suddenly starts
> denying an edit that v1 allowed, that is the feature v1 was missing — not a regression.

### Manual install

If you'd rather wire it yourself:

1. Copy the hooks somewhere stable, e.g. `~/.claude/hooks/atc-edit-gate.py`,
   `~/.claude/hooks/atc-ops-gate.py`, `~/.claude/hooks/atc-session-start.py` and
   `~/.claude/hooks/atc-channel-gate.py` (plus `~/.claude/atc-channel-policy.json`
   if you use channels).
2. (Ops gate only) copy `atc-ops-hazards.sample.json` to `~/.claude/atc-ops-hazards.json`
   and replace the examples with your own hazards.
3. Register both in `~/.claude/settings.json`:

   ```json
   {
     "hooks": {
       "PreToolUse": [
         {
           "matcher": "Edit|Write|NotebookEdit",
           "hooks": [
             { "type": "command", "command": "python3 ~/.claude/hooks/atc-edit-gate.py" }
           ]
         },
         {
           "matcher": "Bash",
           "hooks": [
             { "type": "command", "command": "python3 ~/.claude/hooks/atc-ops-gate.py" }
           ]
         },
         {
           "matcher": "Bash|Edit|Write|NotebookEdit",
           "hooks": [
             { "type": "command", "command": "python3 ~/.claude/hooks/atc-channel-gate.py" }
           ]
         }
       ],
       "SessionStart": [
         {
           "hooks": [
             { "type": "command", "command": "python3 ~/.claude/hooks/atc-session-start.py" }
           ]
         }
       ]
     }
   }
   ```

---

## Other agents

The same three files run under each agent's hook system. Pass `--agent <name>` (or set
`GNDCTRL_AGENT`); without it they behave exactly as the Claude Code hooks always have.
Each file reads that agent's input shape and answers in that agent's deny format.

| Agent | Config file `install.sh` wires | Events · matcher | Deny format |
|---|---|---|---|
| **Codex** | `~/.codex/hooks.json` | `PreToolUse` edit gate `^(apply_patch\|Edit\|Write\|Bash\|shell\|exec_command)$`, ops gate `^(Bash\|shell\|exec_command)$`; `SessionStart` | `hookSpecificOutput.permissionDecision: "deny"` |
| **Cursor** | `~/.cursor/hooks.json` (`version: 1`) | `preToolUse` edit gate `Write\|Edit\|MultiEdit\|StrReplace\|Delete\|Read\|Grep\|Shell`, ops gate `Shell`; `beforeReadFile` edit gate; `sessionStart` | `permission: "deny"` + `agent_message`, exit 2 |
| **Gemini CLI** | `~/.gemini/settings.json` (`hooks`) | `BeforeTool` edit gate `write_file\|replace\|read_file\|read_many_files\|grep_search\|run_shell_command`, ops gate `run_shell_command`; `SessionStart` | `{"decision": "deny", "reason": …}` |
| **Qwen Code** | `~/.qwen/settings.json` (`hooks`) | `PreToolUse` edit gate `write_file\|edit\|replace\|read_file\|read_many_files\|grep_search\|run_shell_command`, ops gate `run_shell_command`; `SessionStart` | `hookSpecificOutput.permissionDecision: "deny"` |
| **Hermes Agent** | `~/.hermes/config.yaml` (`hooks:` → `pre_tool_call`) | edit gate `write_file\|patch\|read_file\|terminal`, ops gate `terminal` | `{"decision": "block", "reason": …}` |
| **goose** | `~/.agents/plugins/gndctrl-atc/hooks/hooks.json` (a user plugin) | `PreToolUse` edit gate `^(write\|edit\|shell)$`, ops gate `^shell$` | `{"decision": "block", "reason": …}` |
| **OpenCode** | `~/.config/opencode/plugins/gndctrl-atc.js` ([`opencode/gndctrl-atc.js`](opencode/gndctrl-atc.js)) | `tool.execute.before` runs both gates with `--agent opencode` | the plugin throws the deny reason |

Commands look like `python3 "/home/you/.claude/hooks/atc-edit-gate.py" --agent codex`.

**How "read the doc" is proven.** Claude Code's transcript is parsed for a `Read` of the
`.gndctrl`. The other agents' transcripts aren't a stable format, so the hooks keep a small
per-session read ledger instead (`~/.gndctrl/atc-reads/`, or `$GNDCTRL_STATE_DIR`). A read
is recorded when the agent uses its read tool on a `.gndctrl` (Cursor `Read`/`Grep` and
`beforeReadFile`, Gemini `read_file`/`read_many_files`/`grep_search`) or runs a shell read
of one (`cat`, `sed -n`, `head`, `grep`, `rg`, …), which is how Codex reads. A shell
command that *writes* to the doc (`>`/`>>`) doesn't count, and reading `.gndctrl.locks`
doesn't count. Sessions don't share reads.

**Patches.** Codex edits through `apply_patch`, and Hermes (`patch` with a V4A patch) and
OpenCode (`patch`/`apply_patch`) can too; every file named in the patch
(`*** Add/Update/Delete File:`, `*** Move to:`) is checked, and the first deny wins.

**Local models (Ollama, LM Studio, llama.cpp).** A model server has no tool calls and
no hooks of its own, so there is nothing to gate there. The agent running the model is
what edits files and runs commands, and that's where these hooks sit. `ollama launch`
starts Claude Code, Codex, OpenCode or Hermes Agent against a local model, and each of
those is covered above. Agents with no pre-tool hook at all (Aider, for one) can't be
gated this way.

**Trust steps.** Codex skips new or changed hooks until you trust them: open Codex and run
`/hooks`. Gemini CLI fingerprints hooks and lists them under `/hooks`; enable them there if
it asks. Cursor picks up `~/.cursor/hooks.json` on its next start. Qwen Code asks you to
approve project-level hooks; the user-level ones `install.sh` writes run as they are.
Hermes asks once before it runs each new shell hook: approve both, or start it with
`--accept-hooks`. If your `~/.hermes/config.yaml` already has a `hooks:` section,
`install.sh` leaves the file alone and prints the lines to add. goose loads user plugins
from `~/.agents/plugins/` on start. OpenCode loads `~/.config/opencode/plugins/` on start.

**Limits, stated plainly.**
- These adapters are tested against each agent's documented hook payloads, not yet in
  live sessions of each agent.
- Codex's own docs call hooks "a useful guardrail, not a complete enforcement boundary".
- Cursor doesn't fully document the `tool_input` fields for every tool, so the edit gate
  accepts several common path keys (`file_path`, `path`, `target_file`, `filePath`, …).
- The session-start announcement isn't wired for Hermes, goose or OpenCode: goose's
  `SessionStart` can't add context, and Hermes and OpenCode would need it on every turn.
  The edit gate's deny message names the doc to read, so the gates still work.
- OpenCode's next major version is reworking its plugin API; the plugin targets the
  current documented `tool.execute.before` hook.
- As with Claude Code, a file written through the shell isn't seen by the edit gate.
- The read ledger is a local file; like the environment switches, an agent that sets out
  to cheat can edit it.

