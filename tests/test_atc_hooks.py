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
        elif agent in ("hermes", "goose"):
            self.assertEqual(rc, 0)
            self.assertEqual(out["decision"], "block")
            self.assertTrue(out["reason"])
        else:  # claude, codex, qwen, opencode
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


def qwen_tool(cwd, tool, tool_input):
    return {"session_id": "qw-1", "cwd": cwd, "hook_event_name": "PreToolUse",
            "transcript_path": "", "tool_name": tool, "tool_input": tool_input,
            "tool_use_id": "t1"}


def hermes_tool(cwd, tool, args):
    # Hermes shell-hook stdin: agent/shell_hooks.py _payload_fields
    return {"hook_event_name": "pre_tool_call", "tool_name": tool, "tool_input": args,
            "session_id": "her-1", "cwd": cwd, "extra": {}}


def goose_tool(cwd, tool, tool_input):
    return {"event": "PreToolUse", "session_id": "goo-1", "tool_name": tool,
            "tool_input": tool_input, "working_dir": cwd, "matcher_context": tool,
            "tool_call_id": "c1"}


def opencode_tool(cwd, tool, args):
    # what hooks/opencode/gndctrl-atc.js sends
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args,
            "session_id": "ses_1", "cwd": cwd}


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

    # Qwen Code ------------------------------------------------------------------
    def test_qwen_edit_denied_until_read_file(self):
        e = qwen_tool(self.proj, "edit", {"file_path": os.path.join(self.proj, "src/a.py"),
                                          "old_string": "a", "new_string": "b"})
        self.assertDenied("qwen", *self.run_hook(EDIT, e, "qwen"))
        self.assertAllowed(*self.run_hook(EDIT, qwen_tool(self.proj, "read_file",
                                                          {"file_path": self.doc}), "qwen"))
        self.assertAllowed(*self.run_hook(EDIT, e, "qwen"))

    # Hermes Agent ---------------------------------------------------------------
    def test_hermes_write_denied_until_read(self):
        e = hermes_tool(self.proj, "write_file", {"path": "src/a.py", "content": "x"})
        self.assertDenied("hermes", *self.run_hook(EDIT, e, "hermes"))
        self.assertAllowed(*self.run_hook(EDIT, hermes_tool(self.proj, "read_file",
                                                            {"path": "proj.gndctrl"}), "hermes"))
        self.assertAllowed(*self.run_hook(EDIT, e, "hermes"))

    def test_hermes_v4a_patch_hits_locked_zone(self):
        patch = ("*** Begin Patch\n*** Update File: src/a.py\n@@\n-a\n+b\n"
                 "*** Update File: secrets/k.txt\n@@\n-a\n+b\n*** End Patch\n")
        self.run_hook(EDIT, hermes_tool(self.proj, "terminal", {"command": "cat proj.gndctrl"}), "hermes")
        rc, out = self.run_hook(EDIT, hermes_tool(self.proj, "patch", {"patch": patch}), "hermes")
        self.assertDenied("hermes", rc, out)
        self.assertIn("VAULT", out["reason"])

    def test_hermes_path_patch_uses_path(self):
        e = hermes_tool(self.proj, "patch", {"path": "secrets/k.txt", "old_string": "a", "new_string": "b"})
        rc, out = self.run_hook(EDIT, e, "hermes")
        self.assertIn("locked", out["reason"])

    # goose ----------------------------------------------------------------------
    def test_goose_edit_denied_until_doc_read_via_shell(self):
        e = goose_tool(self.proj, "edit", {"path": "src/a.py", "before": "a", "after": "b"})
        self.assertDenied("goose", *self.run_hook(EDIT, e, "goose"))
        self.assertAllowed(*self.run_hook(EDIT, goose_tool(self.proj, "shell",
                                                           {"command": "grep -n CORE proj.gndctrl"}), "goose"))
        self.assertAllowed(*self.run_hook(EDIT, e, "goose"))

    # OpenCode -------------------------------------------------------------------
    def test_opencode_edit_with_either_path_key(self):
        for args in ({"filePath": os.path.join(self.proj, "src/a.py"), "oldString": "a", "newString": "b"},
                     {"path": "src/a.py", "oldString": "a", "newString": "b"}):
            self.assertDenied("opencode", *self.run_hook(EDIT, opencode_tool(self.proj, "edit", args), "opencode"))
        self.assertAllowed(*self.run_hook(EDIT, opencode_tool(self.proj, "read", {"filePath": self.doc}), "opencode"))
        self.assertAllowed(*self.run_hook(EDIT, opencode_tool(self.proj, "edit", args), "opencode"))

    def test_opencode_patch_text(self):
        patch = "*** Begin Patch\n*** Add File: secrets/new.txt\n+x\n*** End Patch"
        rc, out = self.run_hook(EDIT, opencode_tool(self.proj, "apply_patch", {"patchText": patch}), "opencode")
        self.assertIn("locked", out["hookSpecificOutput"]["permissionDecisionReason"])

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

    def test_local_agent_shell_tools(self):
        cases = [("qwen", qwen_tool, "run_shell_command"), ("hermes", hermes_tool, "terminal"),
                 ("goose", goose_tool, "shell"), ("opencode", opencode_tool, "bash")]
        for agent, build, tool in cases:
            with self.subTest(agent=agent):
                cmd = build(self.proj, tool, {"command": "systemctl restart core"})
                self.assertDenied(agent, *self.run_hook(OPS, cmd, agent))
                self.run_hook(OPS, build(self.proj, tool, {"command": "sed -n 1,5p proj.gndctrl"}), agent)
                self.assertAllowed(*self.run_hook(OPS, cmd, agent))

    def test_harmless_command_allowed(self):
        self.assertAllowed(*self.run_hook(OPS, codex_bash(self.proj, "ls -la"), "codex"))


class SessionStartTests(HookCase):
    def test_cursor_shape(self):
        rc, out = self.run_hook(SESSION, {"workspace_roots": [self.proj],
                                          "hook_event_name": "sessionStart"}, "cursor")
        self.assertIn("proj.gndctrl", out["additional_context"])

    def test_codex_and_gemini_shape(self):
        for agent in ("codex", "gemini", "qwen"):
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

    def test_wires_local_model_agents(self):
        for d in (".qwen", ".hermes", os.path.join(".config", "goose"), os.path.join(".config", "opencode")):
            os.makedirs(os.path.join(self.home, d))
        with open(os.path.join(self.home, ".hermes", "config.yaml"), "w") as f:
            f.write("model:\n  provider: ollama  # local\n")
        hook_dir = os.path.join(self.home, ".claude", "hooks")
        os.makedirs(hook_dir)
        shutil.copy(os.path.join(ROOT, "hooks", "opencode", "gndctrl-atc.js"), hook_dir)
        self.run_block()
        self.run_block()
        qwen = json.loads(self.read(".qwen", "settings.json"))
        self.assertEqual(len(qwen["hooks"]["PreToolUse"]), 2)
        self.assertIn("--agent qwen", json.dumps(qwen))
        hermes = self.read(".hermes", "config.yaml")
        self.assertTrue(hermes.startswith("model:\n  provider: ollama  # local\n"))
        self.assertEqual(hermes.count("atc-edit-gate.py"), 1)
        self.assertIn("--agent hermes", hermes)
        if HAVE_YAML:
            import yaml
            cfg = yaml.safe_load(hermes)
            self.assertEqual(len(cfg["hooks"]["pre_tool_call"]), 2)
            self.assertEqual(cfg["model"]["provider"], "ollama")
        goose = json.loads(self.read(".agents", "plugins", "gndctrl-atc", "hooks", "hooks.json"))
        self.assertIn("--agent goose", json.dumps(goose))
        js = self.read(".config", "opencode", "plugins", "gndctrl-atc.js")
        self.assertIn(hook_dir, js)
        self.assertNotIn('"__GNDCTRL_HOOK_DIR__"', js)

    def test_hermes_with_own_hooks_section_is_left_alone(self):
        os.makedirs(os.path.join(self.home, ".hermes"))
        body = "hooks:\n  on_session_start:\n    - command: echo hi\n"
        with open(os.path.join(self.home, ".hermes", "config.yaml"), "w") as f:
            f.write(body)
        self.run_block()
        self.assertEqual(self.read(".hermes", "config.yaml"), body)

    def test_skips_missing_agents_and_unparseable_files(self):
        os.makedirs(os.path.join(self.home, ".cursor"))
        with open(os.path.join(self.home, ".cursor", "hooks.json"), "w") as f:
            f.write("not json {")
        self.run_block()
        self.assertEqual(self.read(".cursor", "hooks.json"), "not json {")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".codex")))


if __name__ == "__main__":
    unittest.main()
