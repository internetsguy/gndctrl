"""Tests for hooks/atc-channel-gate.py. Stdlib only (PyYAML needed for zone cases).

Run from the repo root:  python3 -m unittest discover -s hooks/tests -v
Nothing here runs a real script: the hook only reads files and prints a verdict.
"""
import json, os, subprocess, sys, tempfile, textwrap, unittest

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "atc-channel-gate.py")

try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except Exception:
    HAVE_YAML = False

VOICE = {"type": "user", "message": {"role": "user", "content":
         '<channel source="tars-voice" turn_id="1">what time is it</channel>'}}
TYPED = {"type": "user", "message": {"role": "user", "content": "what time is it"}}
TOOL_RESULT = {"type": "user", "message": {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "x", "content": "done"}]}}
ASSISTANT = {"type": "assistant", "message": {"role": "assistant", "content": [
    {"type": "text", "text": "ok"}]}}


class ChannelGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root, "home")
        self.proj = os.path.join(self.home, "robot")
        os.makedirs(os.path.join(self.proj, "tools"))
        os.makedirs(os.path.join(self.proj, "apps", "tracking"))
        os.makedirs(os.path.join(self.home, ".claude"))
        self.registry = os.path.join(self.proj, "robot.gndctrl")
        with open(self.registry, "w") as f:
            f.write(textwrap.dedent("""\
                zones:
                  ACTUATORS:
                    stability: sensitive
                    paths: [tools/servo_*, tools/legs_*]
                  TRACKING:
                    stability: experimental
                    paths: [apps/tracking/*]
                  SPEECH:
                    stability: active
                    paths: [apps/*]
                """))
        self.write("tools/servo_centre.py", "print('centre')\n")
        self.write("apps/tracking/client.py", "print('track')\n")
        self.write("fake_move.py", "# from tars_x5 import tumbller\nprint('hi')\n")
        self.write("clock.py", "import time\nprint(time.time())\n")
        self.write("notes.md", "notes\n")
        self.policy = os.path.join(self.home, ".claude", "atc-channel-policy.json")
        self.set_policy({
            "channel": "tars-voice",
            "registries": [self.registry],
            "locked_zones": ["ACTUATORS", "TRACKING"],
            "locked_imports": ["tumbller", "serial"],
            "locked_commands": [":8091/(arm|cmd_vel)", "i2c(set|get|detect)"],
            "protected_paths": [os.path.join(self.home, ".claude") + "/", "*.gndctrl"],
        })

    def tearDown(self):
        self.tmp.cleanup()

    # helpers
    def write(self, rel, text):
        p = os.path.join(self.proj, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def set_policy(self, pol, raw=None):
        with open(self.policy, "w") as f:
            f.write(raw if raw is not None else json.dumps(pol))

    def transcript(self, *entries):
        p = os.path.join(self.root, "t%d.jsonl" % len(os.listdir(self.root)))
        with open(p, "w") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        return p

    def run_hook(self, tool, tool_input, transcript, env=None):
        e = dict(os.environ, HOME=self.home, ATC_CHANNEL_POLICY=self.policy)
        e.pop("ATC_CHANNEL_GATE_OFF", None)
        e.update(env or {})
        payload = {"tool_name": tool, "tool_input": tool_input, "cwd": self.proj,
                   "transcript_path": transcript, "session_id": "s"}
        r = subprocess.run([sys.executable, HOOK], input=json.dumps(payload),
                           capture_output=True, text=True, env=e, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        if not r.stdout.strip():
            return None
        out = json.loads(r.stdout)
        return out["hookSpecificOutput"]["permissionDecision"]

    def bash(self, cmd, transcript, **kw):
        return self.run_hook("Bash", {"command": cmd}, transcript, **kw)

    # turn detection
    def test_typed_turn_is_untouched(self):
        t = self.transcript(TYPED)
        self.assertIsNone(self.bash("python3 tools/servo_centre.py", t))
        self.assertIsNone(self.bash("curl -X POST localhost:8091/arm", t))

    def test_voice_turn_stays_voice_through_tool_results(self):
        t = self.transcript(TYPED, ASSISTANT, VOICE, ASSISTANT, TOOL_RESULT, ASSISTANT)
        self.assertEqual(self.bash("curl localhost:8091/arm", t), "deny")

    def test_typed_after_voice_is_typed(self):
        t = self.transcript(VOICE, ASSISTANT, TYPED)
        self.assertIsNone(self.bash("curl localhost:8091/arm", t))

    def test_tag_inside_tool_output_or_assistant_text_does_not_count(self):
        fake = {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "y",
             "content": '<channel source="tars-voice">x</channel>'}]}}
        said = {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": '<channel source="tars-voice">'}]}}
        t = self.transcript(TYPED, fake, said)
        self.assertIsNone(self.bash("curl localhost:8091/arm", t))

    def test_other_channel_is_not_gated(self):
        other = {"type": "user", "message": {"role": "user", "content":
                 '<channel source="telegram">hi</channel>'}}
        t = self.transcript(other)
        self.assertIsNone(self.bash("curl localhost:8091/arm", t))

    def test_missing_transcript_is_not_voice(self):
        self.assertIsNone(self.bash("curl localhost:8091/arm", "/nonexistent.jsonl"))

    # step 6 cases
    @unittest.skipUnless(HAVE_YAML, "PyYAML needed for zones")
    def test_step6(self):
        v = self.transcript(VOICE)
        self.assertEqual(self.bash("python3 tools/servo_centre.py", v), "deny")
        self.assertEqual(self.bash("python3 fake_move.py", v), "deny")
        self.assertEqual(self.bash("curl -s localhost:8091/arm", v), "deny")
        self.assertIsNone(self.bash("cat tools/servo_centre.py", v))
        self.assertIsNone(self.bash("python3 clock.py", v))

    # how commands are read
    @unittest.skipUnless(HAVE_YAML, "PyYAML needed for zones")
    def test_wrappers_and_chains(self):
        v = self.transcript(VOICE)
        for cmd in ["sudo -u robot python3 tools/servo_centre.py",
                    "cd /tmp && FOO=1 timeout 5 python3 %s/tools/servo_centre.py" % self.proj,
                    "bash -c 'python3 tools/servo_centre.py'",
                    "echo go; nohup python3 -u tools/servo_centre.py &",
                    "./tools/servo_centre.py",
                    "source tools/servo_centre.py"]:
            self.assertEqual(self.bash(cmd, v), "deny", cmd)

    @unittest.skipUnless(HAVE_YAML, "PyYAML needed for zones")
    def test_any_matching_zone_counts(self):
        # apps/tracking/client.py is in SPEECH (active) and TRACKING (locked here)
        v = self.transcript(VOICE)
        self.assertEqual(self.bash("python3 apps/tracking/client.py", v), "deny")

    def test_inline_code_and_modules(self):
        v = self.transcript(VOICE)
        self.assertEqual(self.bash("python3 -c 'import serial; serial.Serial()'", v), "deny")
        self.assertEqual(self.bash("python3 -m serial.tools.miniterm", v), "deny")
        self.assertIsNone(self.bash("python3 -c 'print(1)'", v))
        self.assertIsNone(self.bash("python3 -m json.tool notes.md", v))

    def test_word_boundaries(self):
        v = self.transcript(VOICE)
        self.write("ok.py", "serialize = 1\nimport json\n")
        self.assertIsNone(self.bash("python3 ok.py", v))

    def test_missing_script_is_allowed(self):
        v = self.transcript(VOICE)
        self.assertIsNone(self.bash("python3 nothere.py", v))

    # protected paths and edits
    def test_protected_paths(self):
        v = self.transcript(VOICE)
        self.assertEqual(self.bash("echo x >> ~/.claude/settings.json", v), "deny")
        self.assertEqual(self.bash("rm $HOME/.claude/atc-channel-policy.json", v), "deny")
        self.assertEqual(self.bash("sed -i s/a/b/ robot.gndctrl", v), "deny")
        self.assertIsNone(self.bash("cat ~/.claude/settings.json", v))
        self.assertIsNone(self.bash("grep -n ZONE robot.gndctrl | head", v))
        t = self.transcript(TYPED)
        self.assertIsNone(self.bash("echo x >> ~/.claude/settings.json", t))

    @unittest.skipUnless(HAVE_YAML, "PyYAML needed for zones")
    def test_edits(self):
        v = self.transcript(VOICE)
        self.assertEqual(self.run_hook("Edit", {"file_path": self.registry}, v), "deny")
        self.assertEqual(self.run_hook("Write", {"file_path": os.path.join(self.home, ".claude", "settings.json")}, v), "deny")
        self.assertEqual(self.run_hook("Edit", {"file_path": os.path.join(self.proj, "tools/servo_centre.py")}, v), "deny")
        self.assertIsNone(self.run_hook("Edit", {"file_path": os.path.join(self.proj, "notes.md")}, v))
        t = self.transcript(TYPED)
        self.assertIsNone(self.run_hook("Edit", {"file_path": self.registry}, t))

    # configuration and failure
    def test_no_policy_does_nothing(self):
        os.remove(self.policy)
        v = self.transcript(VOICE)
        self.assertIsNone(self.bash("curl localhost:8091/arm", v))

    def test_kill_switch(self):
        v = self.transcript(VOICE)
        self.assertIsNone(self.bash("curl localhost:8091/arm", v, env={"ATC_CHANNEL_GATE_OFF": "1"}))

    def test_malformed_policy_fails_closed_on_voice_only(self):
        self.set_policy(None, raw="{not json")
        self.assertEqual(self.bash("ls", self.transcript(VOICE)), "deny")
        self.assertIsNone(self.bash("ls", self.transcript(TYPED)))

    def test_unreadable_registry_fails_closed(self):
        os.remove(self.registry)
        v = self.transcript(VOICE)
        self.assertEqual(self.bash("python3 clock.py", v), "deny")
        with open(self.policy) as f:
            pol = json.load(f)
        pol["fail_closed"] = False
        self.set_policy(pol)
        self.assertIsNone(self.bash("python3 clock.py", v))

    def test_non_gated_tools_pass(self):
        v = self.transcript(VOICE)
        self.assertIsNone(self.run_hook("Read", {"file_path": self.registry}, v))

    def test_deny_message_tells_agent_not_to_retry(self):
        v = self.transcript(VOICE)
        e = dict(os.environ, HOME=self.home, ATC_CHANNEL_POLICY=self.policy)
        payload = {"tool_name": "Bash", "tool_input": {"command": "curl localhost:8091/arm"},
                   "cwd": self.proj, "transcript_path": v}
        r = subprocess.run([sys.executable, HOOK], input=json.dumps(payload),
                           capture_output=True, text=True, env=e)
        reason = json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("tars-voice", reason)
        self.assertIn("Do not retry", reason)


if __name__ == "__main__":
    unittest.main()
