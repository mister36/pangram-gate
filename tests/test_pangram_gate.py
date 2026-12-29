"""Unit + integration tests for pangram-gate. Run: python3 -m unittest discover -s tests -v"""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "pangram_gate.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import pangram_gate as pg  # noqa: E402

AI_TEXT = pg.DEMO_APOLOGY
HUMAN_TEXT = pg.DEMO_HUMAN
SHORT_TEXT = "fix typo in readme"


def ai_response(text):
    return {
        "stage": "STAGE_SUCCESS", "text": text, "version": "4.1", "headline": "AI Generated",
        "prediction_short": "AI", "fraction_ai": 0.97, "fraction_ai_assisted": 0.03, "fraction_human": 0.0,
        "windows": [
            {"text": "We sincerely apologize for the disruption.", "label": "AI-Generated",
             "ai_assistance_score": 0.99, "confidence": "High"},
            {"text": "Thank you for your patience.", "label": "AI-Assisted",
             "ai_assistance_score": 0.71, "confidence": "Medium"},
            {"text": "the site was down", "label": "Human Written", "ai_assistance_score": 0.02,
             "confidence": "High"},
        ],
    }


def human_response(text):
    return {"stage": "STAGE_SUCCESS", "text": text, "version": "4.1", "prediction_short": "Human",
            "fraction_ai": 0.0, "fraction_ai_assisted": 0.04, "fraction_human": 0.96,
            "windows": [{"text": text[:80], "label": "Human Written", "ai_assistance_score": 0.03}]}


class FakePangram:
    """Local stand-in for text.external-api.pangram.com with the async task API."""

    def __init__(self, pending_polls=1, fail_post=None):
        self.posts, self.gets, self.headers = [], 0, []
        self.pending_polls, self.fail_post = pending_polls, fail_post
        self.tasks = {}
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                fake.headers.append(dict(self.headers))
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.posts.append(body)
                if fake.fail_post:
                    return self._send(fake.fail_post, {"detail": "nope"})
                tid = "task-%d" % len(fake.posts)
                fake.tasks[tid] = [body["text"], 0]
                self._send(200, {"task_id": tid})

            def do_GET(self):
                fake.gets += 1
                fake.headers.append(dict(self.headers))
                tid = self.path.rsplit("/", 1)[-1]
                text, polls = fake.tasks[tid]
                fake.tasks[tid][1] += 1
                if polls < fake.pending_polls:
                    return self._send(200, {"task_id": tid, "stage": "STAGE_PREPROCESSING"})
                resp = ai_response(text) if "apologize" in text else human_response(text)
                self._send(200, resp)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def slack_event(text, tool="mcp__slack__post_message"):
    return {"session_id": "s1", "transcript_path": "/tmp/t.jsonl", "cwd": "/tmp",
            "permission_mode": "default", "hook_event_name": "PreToolUse", "tool_name": tool,
            "tool_use_id": "toolu_01", "tool_input": {"channel": "#customers", "text": text}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("PANGRAM")}
        self.env.update(PANGRAM_GATE_CACHE_DIR=self.tmp.name, PANGRAM_API_KEY="test-key",
                        PANGRAM_GATE_KEY_FILE=os.path.join(self.tmp.name, "no-key"))

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, event, **env):
        e = dict(self.env, **env)
        stdin = event if isinstance(event, str) else json.dumps(event)
        p = subprocess.run([sys.executable, SCRIPT], input=stdin, capture_output=True, text=True, env=e, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def ledger(self):
        with open(os.path.join(self.tmp.name, "spend.json")) as f:
            return json.load(f)

    def cfg(self, **env):
        return pg.Config(dict(self.env, **env))


class ExtractionTests(Base):
    def ex(self, tool, inp):
        return pg.extract(tool, inp, self.cfg())

    def test_git_commit_multiple_m(self):
        label, text = pg.extract_bash('git commit -m "subject line" -m "body paragraph here"')
        self.assertEqual(label, "git commit message")
        self.assertEqual(text, "subject line\n\nbody paragraph here")

    def test_claude_code_heredoc_commit(self):
        cmd = ("git add -A && git commit -m \"$(cat <<'EOF'\nRefactor the auth flow\n\nWe streamline things.\n\n"
               "Co-Authored-By: Claude <noreply@anthropic.com>\nEOF\n)\"")
        label, text = pg.extract_bash(cmd)
        self.assertEqual(label, "git commit message")
        self.assertIn("We streamline things.", text)
        self.assertNotIn("$(cat", text)
        self.assertNotIn("Co-Authored-By", pg.clean_prose(text))

    def test_gh_pr_create_body_and_title(self):
        label, text = pg.extract_bash('gh pr create --title "Add gate" --body "This PR adds a gate."')
        self.assertEqual(label, "pull request")
        self.assertIn("Add gate", text)
        self.assertIn("This PR adds a gate.", text)

    def test_gh_body_equals_form_and_api_field(self):
        self.assertIn("hello there", pg.extract_bash("gh issue comment 4 --body='hello there'")[1])
        self.assertIn("api body", pg.extract_bash("gh api repos/a/b/issues/1/comments -f body='api body'")[1])

    def test_curl_slack_webhook_json(self):
        cmd = "curl -X POST -H 'Content-type: application/json' --data '{\"text\":\"we shipped it\"}' https://hooks.slack.com/services/T/B/X"
        self.assertEqual(pg.extract_bash(cmd)[1], "we shipped it")

    def test_heredoc_into_markdown_file(self):
        label, text = pg.extract_bash("cat > NOTES.md <<'EOF'\n# Notes\nsome prose\nEOF")
        self.assertEqual(label, "NOTES.md")
        self.assertIn("some prose", text)

    def test_ignores_non_outbound_bash(self):
        self.assertIsNone(pg.extract_bash("ls -la && npm test"))
        self.assertIsNone(pg.extract_bash("git status"))
        self.assertIsNone(pg.extract_bash("echo hi | grep -m 1 hi"))

    def test_write_and_edit_only_prose_files(self):
        self.assertEqual(self.ex("Write", {"file_path": "/r/README.md", "content": "words"}), ("README.md", "words"))
        self.assertIsNone(self.ex("Write", {"file_path": "/r/app.py", "content": "x = 1"}))
        self.assertEqual(self.ex("Edit", {"file_path": "/r/a.mdx", "old_string": "a", "new_string": "b"}), ("a.mdx", "b"))
        multi = self.ex("MultiEdit", {"file_path": "/r/a.md", "edits": [{"new_string": "x"}, {"new_string": "y"}]})
        self.assertEqual(multi, ("a.md", "x\n\ny"))

    def test_mcp_outbound_nested_fields(self):
        inp = {"channel": "C1", "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "nested prose"}}]}
        self.assertEqual(self.ex("mcp__slack__post_message", inp), ("slack post message", "nested prose"))
        self.assertEqual(self.ex("mcp__gmail__send_email", {"to": "a@b.c", "subject": "s", "body": "b"})[0], "gmail send email")
        self.assertIsNotNone(self.ex("mcp__x__create_tweet", {"text": "t"}))

    def test_mcp_read_tools_ignored(self):
        self.assertIsNone(self.ex("mcp__slack__search_messages", {"query": "a long query " * 20}))
        self.assertIsNone(self.ex("mcp__gmail__read_email", {"id": "1"}))

    def test_clean_prose_strips_code_urls_markup(self):
        md = "# Title\n\nSee https://x.com/a and `code`.\n\n```py\nprint('hi')\n```\n- **bold** item\n[link text](http://a.b)"
        out = pg.clean_prose(md)
        for gone in ("https://", "print(", "`", "**", "#"):
            self.assertNotIn(gone, out)
        self.assertIn("link text", out)
        self.assertIn("bold item", out)


class HookContractTests(Base):
    def test_blocks_ai_text_with_exact_deny_schema(self):
        out = self.run_hook(slack_event(AI_TEXT), PANGRAM_GATE_MOCK="1")
        self.assertEqual(set(out), {"systemMessage", "hookSpecificOutput"})
        hso = out["hookSpecificOutput"]
        self.assertEqual(set(hso), {"hookEventName", "permissionDecision", "permissionDecisionReason"})
        self.assertEqual(hso["hookEventName"], "PreToolUse")
        self.assertEqual(hso["permissionDecision"], "deny")
        self.assertIn("100% AI-written", hso["permissionDecisionReason"])
        self.assertIn("Flagged passages", hso["permissionDecisionReason"])
        self.assertIn("sincerely apologize", hso["permissionDecisionReason"])
        self.assertIn("BLOCKED", out["systemMessage"])

    def test_human_prose_passes_silently(self):
        # Silence, never "allow": an allow decision would skip the user's permission prompts.
        self.assertIsNone(self.run_hook(slack_event(HUMAN_TEXT), PANGRAM_GATE_MOCK="1"))

    def test_short_text_skipped_without_api_call(self):
        fake = FakePangram()
        self.addCleanup(fake.close)
        self.assertIsNone(self.run_hook(slack_event(SHORT_TEXT), PANGRAM_GATE_API_BASE=fake.url))
        self.assertEqual(fake.posts, [])

    def test_non_matching_tools_and_events_pass(self):
        self.assertIsNone(self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "Read",
                                         "tool_input": {"file_path": "/a.md"}}, PANGRAM_GATE_MOCK="1"))
        ev = slack_event(AI_TEXT)
        ev["hook_event_name"] = "PostToolUse"
        self.assertIsNone(self.run_hook(ev, PANGRAM_GATE_MOCK="1"))

    def test_malformed_stdin_fails_open(self):
        self.assertIsNone(self.run_hook("{not json"))
        self.assertIsNone(self.run_hook(""))

    def test_disable_switch(self):
        self.assertIsNone(self.run_hook(slack_event(AI_TEXT), PANGRAM_GATE_MOCK="1", PANGRAM_GATE_DISABLE="1"))

    def test_threshold_env(self):
        self.assertIsNone(self.run_hook(slack_event(AI_TEXT), PANGRAM_GATE_MOCK="1", PANGRAM_GATE_THRESHOLD="1.0"))

    def test_git_commit_blocked_end_to_end(self):
        cmd = "git commit -m \"$(cat <<'EOF'\n%s\nEOF\n)\"" % AI_TEXT
        out = self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}},
                            PANGRAM_GATE_MOCK="1")
        self.assertIn("git commit message", out["hookSpecificOutput"]["permissionDecisionReason"])


def stop_event(message, active=False, transcript=None):
    return {"session_id": "s1", "transcript_path": transcript or "/nonexistent.jsonl", "cwd": "/tmp",
            "permission_mode": "default", "hook_event_name": "Stop", "stop_hook_active": active,
            "last_assistant_message": message}


class DesktopAndStopTests(Base):
    def transcript(self, user_text):
        path = os.path.join(self.tmp.name, "t.jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": user_text}}) + "\n")
            f.write(json.dumps({"type": "assistant", "message": {"role": "assistant",
                                "content": [{"type": "text", "text": "older"}]}}) + "\n")
        return path

    def test_desktop_workspace_bash_commit_blocked(self):
        cmd = 'git commit -m "%s"' % AI_TEXT.replace("'", "")
        out = self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "mcp__workspace__bash",
                             "tool_input": {"command": cmd}}, PANGRAM_GATE_MOCK="1")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_hooks_json_wires_pretooluse_and_stop(self):
        with open(os.path.join(ROOT, "hooks", "hooks.json")) as f:
            hooks = json.load(f)["hooks"]
        import re
        matcher = re.compile("^(?:%s)$" % hooks["PreToolUse"][0]["matcher"])
        for tool in ("Bash", "Write", "Edit", "MultiEdit", "mcp__workspace__bash", "mcp__slack__post_message"):
            self.assertTrue(matcher.match(tool), tool)
        self.assertFalse(matcher.match("Read"))
        for event in ("PreToolUse", "Stop"):
            cmd = hooks[event][0]["hooks"][0]["command"]
            self.assertIn("${CLAUDE_PLUGIN_ROOT}/scripts/pangram_gate.py", cmd)
            self.assertNotIn("if", hooks[event][0]["hooks"][0])

    def test_stop_blocks_ai_chat_draft_with_decision_block(self):
        out = self.run_hook(stop_event("Here's a draft:\n\n" + AI_TEXT, transcript=self.transcript(
            "draft a reply to customers about the outage")), PANGRAM_GATE_MOCK="1")
        self.assertEqual(out["decision"], "block")
        self.assertIn("100% AI-written", out["reason"])
        self.assertIn("reply again with only the rewritten draft", out["reason"])
        self.assertNotIn("hookSpecificOutput", out)

    def test_stop_never_loops(self):
        self.assertIsNone(self.run_hook(stop_event(AI_TEXT, active=True, transcript=self.transcript("draft it")),
                                        PANGRAM_GATE_MOCK="1", PANGRAM_GATE_STOP="all"))

    def test_stop_ignores_normal_answers_in_drafts_mode(self):
        self.assertIsNone(self.run_hook(stop_event(AI_TEXT, transcript=self.transcript("why is the build failing?")),
                                        PANGRAM_GATE_MOCK="1"))

    def test_stop_checks_quoted_draft_without_transcript(self):
        quoted = "Sure.\n\n" + "\n".join("> " + line for line in AI_TEXT.split(". "))
        out = self.run_hook(stop_event(quoted), PANGRAM_GATE_MOCK="1")
        self.assertEqual(out["decision"], "block")

    def test_stop_all_mode_and_off_mode(self):
        self.assertEqual(self.run_hook(stop_event(AI_TEXT), PANGRAM_GATE_MOCK="1", PANGRAM_GATE_STOP="all")["decision"],
                         "block")
        self.assertIsNone(self.run_hook(stop_event(AI_TEXT, transcript=self.transcript("draft it")),
                                        PANGRAM_GATE_MOCK="1", PANGRAM_GATE_STOP="off"))

    def test_stop_human_draft_and_short_reply_pass(self):
        path = self.transcript("write the outage post")
        self.assertIsNone(self.run_hook(stop_event(HUMAN_TEXT, transcript=path), PANGRAM_GATE_MOCK="1"))
        self.assertIsNone(self.run_hook(stop_event("done, pushed it", transcript=path), PANGRAM_GATE_MOCK="1"))

    def test_stop_fail_closed_never_emits_pretooluse_shape(self):
        out = self.run_hook(stop_event(AI_TEXT), PANGRAM_GATE_STOP="all", PANGRAM_API_KEY="",
                            PANGRAM_GATE_FAIL_CLOSED="1")
        self.assertEqual(set(out), {"systemMessage"})


class PangramApiTests(Base):
    def setUp(self):
        super().setUp()
        self.fake = FakePangram(pending_polls=2)
        self.addCleanup(self.fake.close)
        self.env["PANGRAM_GATE_API_BASE"] = self.fake.url

    def test_async_task_flow_and_request_shape(self):
        out = self.run_hook(slack_event(AI_TEXT))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("100% AI-written", reason)
        self.assertIn('[AI-Generated 0.99] "We sincerely apologize', reason)
        self.assertNotIn("the site was down", reason)
        self.assertEqual(len(self.fake.posts), 1)
        self.assertEqual(self.fake.posts[0]["model"], "default")
        self.assertEqual(self.fake.gets, 3)  # two pending polls, then success
        self.assertTrue(all({k.lower(): v for k, v in h.items()}.get("x-api-key") == "test-key" for h in self.fake.headers))

    def test_cache_hit_skips_api_and_spend(self):
        self.run_hook(slack_event(AI_TEXT))
        out = self.run_hook(slack_event(AI_TEXT))
        self.assertIn("cached", out["systemMessage"])
        self.assertEqual(len(self.fake.posts), 1)
        ledger = self.ledger()
        self.assertEqual(list(ledger.values())[0], {"usd": 0.05, "checks": 1})

    def test_human_text_passes_via_api(self):
        self.assertIsNone(self.run_hook(slack_event(HUMAN_TEXT)))
        self.assertEqual(len(self.fake.posts), 1)

    def test_daily_cap_blocks_spend_and_fails_open(self):
        out = self.run_hook(slack_event(AI_TEXT), PANGRAM_GATE_DAILY_CAP_USD="0.04")
        self.assertNotIn("hookSpecificOutput", out)
        self.assertIn("daily cap $0.04 reached", out["systemMessage"])
        self.assertEqual(self.fake.posts, [])

    def test_daily_cap_accumulates(self):
        self.run_hook(slack_event(AI_TEXT), PANGRAM_GATE_DAILY_CAP_USD="0.10")
        self.run_hook(slack_event(HUMAN_TEXT), PANGRAM_GATE_DAILY_CAP_USD="0.10")
        out = self.run_hook(slack_event(HUMAN_TEXT + " one more"), PANGRAM_GATE_DAILY_CAP_USD="0.10")
        self.assertIn("daily cap", out["systemMessage"])
        self.assertEqual(len(self.fake.posts), 2)

    def test_daily_cap_fail_closed(self):
        out = self.run_hook(slack_event(AI_TEXT), PANGRAM_GATE_DAILY_CAP_USD="0", PANGRAM_GATE_FAIL_CLOSED="1")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_missing_key_fails_open(self):
        out = self.run_hook(slack_event(AI_TEXT), PANGRAM_API_KEY="")
        self.assertIn("PANGRAM_API_KEY is not set", out["systemMessage"])
        self.assertEqual(self.fake.posts, [])

    def test_api_error_fails_open_and_refunds(self):
        self.fake.fail_post = 500
        out = self.run_hook(slack_event(AI_TEXT))
        self.assertIn("HTTP 500", out["systemMessage"])
        ledger = self.ledger()
        self.assertEqual(list(ledger.values())[0]["usd"], 0.0)


class UnitTests(Base):
    def test_cost_rounds_up_per_100_words(self):
        cfg = self.cfg()
        self.assertAlmostEqual(pg.estimate_cost(1, cfg), 0.05)
        self.assertAlmostEqual(pg.estimate_cost(100, cfg), 0.05)
        self.assertAlmostEqual(pg.estimate_cost(101, cfg), 0.10)

    def test_summarize_scores_ai_plus_assisted(self):
        v = pg.summarize(ai_response("x"))
        self.assertEqual(v["score"], 1.0)
        self.assertEqual([w["label"] for w in v["flagged"]], ["AI-Generated", "AI-Assisted"])

    def test_cache_key_depends_on_model(self):
        self.assertNotEqual(pg.cache_key("a", "default"), pg.cache_key("a", "pangram-4"))


if __name__ == "__main__":
    unittest.main()
