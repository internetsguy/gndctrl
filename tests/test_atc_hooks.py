"""Payload-level tests for the ATC hooks across agent dialects.

These feed each hook the JSON a runtime documents for its pre-tool event and check
the decision and output shape. They do not launch the agents themselves — the
live-fire check in docs/AGENT-SETUP.md Phase 6 is still needed per runtime.

Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EDIT = os.path.join(ROOT, "hooks", "atc-edit-gate.py")
OPS = os.path.join(ROOT, "hooks", "atc-ops-gate.py")
SESSION = os.path.join(ROOT, "hooks", "atc-session-start.py")

try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except Exception:
    HAVE_YAML = False

DOC = textwrap.dedent("""\
    airspace: null
    version: "0.1.0"
    zones:
      CORE:
        stability: active
        paths: ["src/*"]
      VAULT:
        stability: locked
        paths: ["secrets/*"]
    """)


class HookCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.proj = os.path.join(self.tmp.name, "proj")
        os.makedirs(os.path.join(self.proj, "src"))
        os.makedirs(os.path.join(self.proj, "secrets"))
        self.doc = os.path.join(self.proj, "proj.gndctrl")
        with open(self.doc, "w") as f:
            f.write(DOC)
        self.hazards = os.path.join(self.tmp.name, "hazards.json")
        with open(self.hazards, "w") as f:
            json.dump({"hazards": [{"id": "core-restart", "pattern": r"systemctl\s+restart\s+core",
                                    "doc": self.doc, "severity": "outage"}]}, f)
        self.env = dict(os.environ, HOME=self.tmp.name,
                        GNDCTRL_STATE_DIR=os.path.join(self.tmp.name, "state"),
                        ATC_OPS_HAZARDS=self.hazards)
        for k in ("ATC_EDIT_GATE_OFF", "ATC_OPS_GATE_OFF", "GNDCTRL_AGENT", "GNDCTRL_AGENT_CLASS"):
            self.env.pop(k, None)

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, hook, payload, agent=None):
        args = [sys.executable, hook] + (["--agent", agent] if agent else [])
        r = subprocess.run(args, input=json.dumps(payload), capture_output=True,
                           text=True, env=self.env, timeout=30)
        out = json.loads(r.stdout) if r.stdout.strip() else None
        return r.returncode, out

    # decision helpers ---------------------------------------------------------
    def assertDenied(self, agent, rc, out):
        if agent == "cursor":
            self.assertEqual(rc, 2)
            self.assertEqual(out["permission"], "deny")
            self.assertTrue(out["agent_message"])
        elif agent == "gemini":
            self.assertEqual(rc, 0)
            self.assertEqual(out["decision"], "deny")
            self.assertTrue(out["reason"])
        else:  # claude, codex
            self.assertEqual(rc, 0)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def assertAllowed(self, rc, out):
        self.assertEqual(rc, 0)
        self.assertIsNone(out)


# ── payload builders, per documented runtime format ──────────────────────────

def codex_patch(cwd, *files):
    body = "\n".join(f"*** Update File: {f}\n@@\n-old\n+new" for f in files)
    return {"session_id": "codex-1", "cwd": cwd, "hook_event_name": "PreToolUse",
            "tool_name": "apply_patch",
            "tool_input": {"command": f"*** Begin Patch\n{body}\n*** End Patch\n"}}


def codex_bash(cwd, cmd):
    return {"session_id": "codex-1", "cwd": cwd, "hook_event_name": "PreToolUse",
            "tool_name": "Bash", "tool_input": {"command": cmd}}


def cursor_tool(cwd, tool, tool_input):
    return {"conversation_id": "cur-1", "generation_id": "g1", "workspace_roots": [cwd],
            "hook_event_name": "preToolUse", "tool_name": tool, "tool_input": tool_input}


def gemini_tool(cwd, tool, tool_input):
    return {"session_id": "gem-1", "cwd": cwd, "hook_event_name": "BeforeTool",
            "tool_name": tool, "tool_input": tool_input}


class EditGateTests(HookCase):
    # Claude: unchanged behaviour ------------------------------------------------
    def test_claude_denies_unread_then_allows_after_read(self):
        transcript = os.path.join(self.tmp.name, "t.jsonl")
        open(transcript, "w").close()
        p = {"session_id": "c1", "cwd": self.proj, "transcript_path": transcript,
             "tool_name": "Edit", "tool_input": {"file_path": os.path.join(self.proj, "src/a.py")}}
        self.assertDenied("claude", *self.run_hook(EDIT, p))
        with open(transcript, "w") as f:
            f.write(json.dumps({"message": {"content": [
                {"type": "tool_use", "name": "Read", "input": {"file_path": self.doc}}]}}) + "\n")
        self.assertAllowed(*self.run_hook(EDIT, p))

    def test_claude_ignores_non_edit_tools(self):
        p = {"session_id": "c1", "cwd": self.proj, "tool_name": "Bash",
             "tool_input": {"command": "ls"}}
        self.assertAllowed(*self.run_hook(EDIT, p))

    # Codex --------------------------------------------------------------------
    def test_codex_patch_denied_until_doc_read_via_shell(self):
        self.assertDenied("codex", *self.run_hook(EDIT, codex_patch(self.proj, "src/a.py"), "codex"))
        self.assertAllowed(*self.run_hook(EDIT, codex_bash(self.proj, "sed -n '1,20p' proj.gndctrl"), "codex"))
        self.assertAllowed(*self.run_hook(EDIT, codex_patch(self.proj, "src/a.py"), "codex"))

    def test_codex_lockfile_read_does_not_count(self):
        self.run_hook(EDIT, codex_bash(self.proj, "cat .gndctrl.locks"), "codex")
        self.assertDenied("codex", *self.run_hook(EDIT, codex_patch(self.proj, "src/a.py"), "codex"))

    def test_codex_writing_doc_via_redirect_does_not_count(self):
        self.run_hook(EDIT, codex_bash(self.proj, "cat notes.txt > proj.gndctrl"), "codex")
        self.assertDenied("codex", *self.run_hook(EDIT, codex_patch(self.proj, "src/a.py"), "codex"))

    @unittest.skipUnless(HAVE_YAML, "zone checks need PyYAML")
    def test_codex_multi_file_patch_hits_locked_zone(self):
        self.run_hook(EDIT, codex_bash(self.proj, "grep -n VAULT proj.gndctrl"), "codex")
        rc, out = self.run_hook(EDIT, codex_patch(self.proj, "src/a.py", "secrets/key.txt"), "codex")
        self.assertDenied("codex", rc, out)
        self.assertIn("locked", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_codex_sessions_do_not_share_reads(self):
        self.run_hook(EDIT, codex_bash(self.proj, "cat proj.gndctrl"), "codex")
        other = codex_patch(self.proj, "src/a.py")
        other["session_id"] = "codex-2"
        self.assertDenied("codex", *self.run_hook(EDIT, other, "codex"))

    # Cursor -------------------------------------------------------------------
    def test_cursor_write_denied_until_read(self):
        w = cursor_tool(self.proj, "Write", {"file_path": os.path.join(self.proj, "src/a.py")})
        self.assertDenied("cursor", *self.run_hook(EDIT, w, "cursor"))
        self.assertAllowed(*self.run_hook(EDIT, cursor_tool(self.proj, "Read", {"file_path": self.doc}), "cursor"))
        self.assertAllowed(*self.run_hook(EDIT, w, "cursor"))

    def test_cursor_before_read_file_event_counts(self):
        ev = {"conversation_id": "cur-1", "workspace_roots": [self.proj],
              "hook_event_name": "beforeReadFile", "file_path": self.doc, "content": DOC}
        self.assertAllowed(*self.run_hook(EDIT, ev, "cursor"))
        w = cursor_tool(self.proj, "Write", {"file_path": "src/a.py"})
        self.assertAllowed(*self.run_hook(EDIT, w, "cursor"))

    @unittest.skipUnless(HAVE_YAML, "zone checks need PyYAML")
    def test_cursor_locked_zone_denied_after_read(self):
        self.run_hook(EDIT, cursor_tool(self.proj, "Read", {"file_path": self.doc}), "cursor")
        w = cursor_tool(self.proj, "Write", {"file_path": os.path.join(self.proj, "secrets/k")})
        self.assertDenied("cursor", *self.run_hook(EDIT, w, "cursor"))

    # Gemini -------------------------------------------------------------------
    def test_gemini_replace_denied_until_read_file(self):
        e = gemini_tool(self.proj, "replace", {"file_path": os.path.join(self.proj, "src/a.py"),
                                               "old_string": "a", "new_string": "b", "instruction": "x"})
        self.assertDenied("gemini", *self.run_hook(EDIT, e, "gemini"))
        self.assertAllowed(*self.run_hook(EDIT, gemini_tool(self.proj, "read_file", {"file_path": self.doc}), "gemini"))
        self.assertAllowed(*self.run_hook(EDIT, e, "gemini"))

    def test_editing_the_doc_itself_is_allowed(self):
        e = gemini_tool(self.proj, "write_file", {"file_path": self.doc, "content": DOC})
        self.assertAllowed(*self.run_hook(EDIT, e, "gemini"))

    def test_ungoverned_file_allowed(self):
        e = gemini_tool(self.tmp.name, "write_file", {"file_path": os.path.join(self.tmp.name, "x.txt"),
                                                      "content": "x"})
        self.assertAllowed(*self.run_hook(EDIT, e, "gemini"))


class OpsGateTests(HookCase):
    def test_codex_hazard_denied_until_doc_read(self):
        cmd = codex_bash(self.proj, "sudo systemctl restart core")
        self.assertDenied("codex", *self.run_hook(OPS, cmd, "codex"))
        self.run_hook(OPS, codex_bash(self.proj, "grep -n core proj.gndctrl"), "codex")
        self.assertAllowed(*self.run_hook(OPS, cmd, "codex"))

    def test_read_recorded_by_edit_gate_clears_ops_gate(self):
        cmd = gemini_tool(self.proj, "run_shell_command", {"command": "systemctl restart core"})
        self.assertDenied("gemini", *self.run_hook(OPS, cmd, "gemini"))
        self.run_hook(EDIT, gemini_tool(self.proj, "read_file", {"file_path": self.doc}), "gemini")
        self.assertAllowed(*self.run_hook(OPS, cmd, "gemini"))

    def test_cursor_shell_hazard(self):
        cmd = cursor_tool(self.proj, "Shell", {"command": "systemctl restart core",
                                               "working_directory": self.proj})
        self.assertDenied("cursor", *self.run_hook(OPS, cmd, "cursor"))

    def test_harmless_command_allowed(self):
        self.assertAllowed(*self.run_hook(OPS, codex_bash(self.proj, "ls -la"), "codex"))


class SessionStartTests(HookCase):
    def test_cursor_shape(self):
        rc, out = self.run_hook(SESSION, {"workspace_roots": [self.proj],
                                          "hook_event_name": "sessionStart"}, "cursor")
        self.assertIn("proj.gndctrl", out["additional_context"])

    def test_codex_and_gemini_shape(self):
        for agent in ("codex", "gemini"):
            rc, out = self.run_hook(SESSION, {"cwd": self.proj}, agent)
            self.assertIn("proj.gndctrl", out["hookSpecificOutput"]["additionalContext"])


@unittest.skipUnless(HAVE_YAML, "zone-change detection compares parsed zones (PyYAML)")
class ZoneFilePromptTests(HookCase):
    """Edits to the .gndctrl itself: upkeep goes through, zone changes need an OK."""

    def claude_edit(self, old, new):
        return {"session_id": "c1", "cwd": self.proj, "transcript_path": "",
                "hook_event_name": "PreToolUse", "tool_name": "Edit",
                "tool_input": {"file_path": self.doc, "old_string": old, "new_string": new}}

    def test_claude_asks_user_and_tells_agent(self):
        rc, out = self.run_hook(EDIT, self.claude_edit("stability: locked", "stability: active"))
        h = out["hookSpecificOutput"]
        self.assertEqual(h["permissionDecision"], "ask")
        self.assertIn("VAULT stability locked → active", h["permissionDecisionReason"])
        self.assertIn("high-level change", h["additionalContext"])

    def test_claude_doc_upkeep_goes_through(self):
        rc, out = self.run_hook(EDIT, self.claude_edit('version: "0.1.0"', 'version: "0.1.1"'))
        self.assertAllowed(rc, out)

    def test_claude_write_adding_a_zone_asks(self):
        p = {"session_id": "c1", "cwd": self.proj, "tool_name": "Write",
             "tool_input": {"file_path": self.doc,
                            "content": DOC + "  API:\n    stability: active\n    paths: [\"api/*\"]\n"}}
        rc, out = self.run_hook(EDIT, p)
        self.assertIn("adds zone API", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_breaking_the_yaml_is_flagged(self):
        rc, out = self.run_hook(EDIT, self.claude_edit("zones:", "zones: [oops"))
        self.assertIn("unparseable", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_gemini_warns_once_then_lets_the_same_edit_through(self):
        p = gemini_tool(self.proj, "replace", {"file_path": self.doc, "old_string": "src/*",
                                               "new_string": "src/*\", \"lib/*"})
        rc, out = self.run_hook(EDIT, p, "gemini")
        self.assertDenied("gemini", rc, out)
        self.assertIn("CORE paths", out["reason"])
        self.assertAllowed(*self.run_hook(EDIT, p, "gemini"))
        # the OK was used up: the same change asks again next time
        self.assertDenied("gemini", *self.run_hook(EDIT, p, "gemini"))

    def test_a_different_change_needs_its_own_ok(self):
        a = gemini_tool(self.proj, "replace", {"file_path": self.doc, "old_string": "stability: locked",
                                               "new_string": "stability: active"})
        b = gemini_tool(self.proj, "replace", {"file_path": self.doc, "old_string": "stability: active",
                                               "new_string": "stability: stable"})
        self.assertDenied("gemini", *self.run_hook(EDIT, a, "gemini"))
        self.assertDenied("gemini", *self.run_hook(EDIT, b, "gemini"))

    def test_cursor_delete_of_zone_file_warns_the_user(self):
        rc, out = self.run_hook(EDIT, cursor_tool(self.proj, "Delete", {"path": self.doc}), "cursor")
        self.assertDenied("cursor", rc, out)
        self.assertIn("deletes this zone file", out["user_message"])

    def test_codex_patch_on_zone_lines_warns_but_logbook_patch_does_not(self):
        def patch(minus, plus):
            return {"session_id": "codex-1", "cwd": self.proj, "tool_name": "apply_patch",
                    "tool_input": {"command": f"*** Begin Patch\n*** Update File: proj.gndctrl\n@@\n"
                                              f"-{minus}\n+{plus}\n*** End Patch\n"}}
        zone = patch("    stability: locked", "    stability: active")
        self.assertDenied("codex", *self.run_hook(EDIT, zone, "codex"))
        self.assertAllowed(*self.run_hook(EDIT, zone, "codex"))
        self.assertAllowed(*self.run_hook(EDIT, patch('version: "0.1.0"', 'version: "0.1.1"'), "codex"))

    def test_locked_zone_files_still_hard_blocked(self):
        p = gemini_tool(self.proj, "write_file", {"file_path": os.path.join(self.proj, "secrets/k"),
                                                  "content": "x"})
        for _ in range(2):
            self.assertDenied("gemini", *self.run_hook(EDIT, p, "gemini"))

    def test_off_switch(self):
        self.env["ATC_ZONE_FILE_PROMPT_OFF"] = "1"
        self.assertAllowed(*self.run_hook(EDIT, self.claude_edit("stability: locked", "stability: active")))


class InstallerWiringTests(unittest.TestCase):
    """Runs install.sh's agent-wiring block against a throwaway HOME."""

    def setUp(self):
        with open(os.path.join(ROOT, "install.sh")) as f:
            src = f.read()
        opener = "HOOK_DIR=\"$HOOK_DIR\" python3 - <<'PY'\n"
        start = src.index(opener) + len(opener)
        self.block = src[start:src.index("\nPY\n", start)]
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)

    def run_block(self):
        env = dict(os.environ, HOME=self.home, HOOK_DIR=os.path.join(self.home, ".claude", "hooks"))
        subprocess.run([sys.executable, "-c", self.block], env=env, check=True, capture_output=True)

    def read(self, *parts):
        with open(os.path.join(self.home, *parts)) as f:
            return f.read()

    def test_wires_found_agents_once_and_keeps_existing_config(self):
        for d in (".codex", ".cursor", ".gemini"):
            os.makedirs(os.path.join(self.home, d))
        with open(os.path.join(self.home, ".gemini", "settings.json"), "w") as f:
            json.dump({"theme": "dark"}, f)
        self.run_block()
        self.run_block()
        codex = json.loads(self.read(".codex", "hooks.json"))
        self.assertEqual(len(codex["hooks"]["PreToolUse"]), 2)
        self.assertIn("--agent codex", json.dumps(codex))
        cursor = json.loads(self.read(".cursor", "hooks.json"))
        self.assertEqual(cursor["version"], 1)
        self.assertEqual(len(cursor["hooks"]["beforeReadFile"]), 1)
        gemini = json.loads(self.read(".gemini", "settings.json"))
        self.assertEqual(gemini["theme"], "dark")
        self.assertEqual(len(gemini["hooks"]["BeforeTool"]), 2)

    def test_skips_missing_agents_and_unparseable_files(self):
        os.makedirs(os.path.join(self.home, ".cursor"))
        with open(os.path.join(self.home, ".cursor", "hooks.json"), "w") as f:
            f.write("not json {")
        self.run_block()
        self.assertEqual(self.read(".cursor", "hooks.json"), "not json {")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".codex")))


if __name__ == "__main__":
    unittest.main()
