// gndctrl Air Traffic Control for OpenCode.
//
// OpenCode runs plugins in-process rather than shell hooks, so this small plugin
// hands each tool call to the same ATC hook scripts the other agents use
// (run with --agent opencode) and blocks the call when a hook denies it.
//
// Install: copy to ~/.config/opencode/plugins/ (install.sh does this when it
// finds OpenCode). The hooks are looked up in $GNDCTRL_HOOK_DIR, else the
// directory install.sh wrote below, else ~/.claude/hooks.
//
// Fails open like the hooks: if python3 or a hook is missing, or a hook errors,
// the tool call goes ahead. Off switches: ATC_EDIT_GATE_OFF=1, ATC_OPS_GATE_OFF=1.
import { spawnSync } from "node:child_process"
import { existsSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"

const INSTALLED_DIR = "__GNDCTRL_HOOK_DIR__"
const HOOK_DIR =
  process.env.GNDCTRL_HOOK_DIR ||
  (INSTALLED_DIR.startsWith("__") ? join(homedir(), ".claude", "hooks") : INSTALLED_DIR)
const HOOKS = ["atc-edit-gate.py", "atc-ops-gate.py"]

function denial(hook, payload) {
  const file = join(HOOK_DIR, hook)
  if (!existsSync(file)) return null
  const r = spawnSync("python3", [file, "--agent", "opencode"], {
    input: JSON.stringify(payload),
    encoding: "utf8",
    timeout: 15000,
  })
  if (r.error || r.status !== 0 || !r.stdout || !r.stdout.trim()) return null
  try {
    const out = JSON.parse(r.stdout).hookSpecificOutput || {}
    if (out.permissionDecision === "deny") return out.permissionDecisionReason || "Blocked by gndctrl"
  } catch {}
  return null
}

export const GndctrlATC = async ({ directory, worktree }) => ({
  "tool.execute.before": async (input, output) => {
    const payload = {
      hook_event_name: "PreToolUse",
      tool_name: input.tool,
      tool_input: (output && output.args) || {},
      session_id: input.sessionID || "",
      cwd: directory || worktree || process.cwd(),
    }
    for (const hook of HOOKS) {
      const reason = denial(hook, payload)
      if (reason) throw new Error(reason)
    }
  },
})
