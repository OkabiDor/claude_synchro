"""Security tests: nobody but the owner can drive Claude through the bot,
nobody but the owner receives Claude's output, and secrets never leak.

Run:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import synchro  # noqa: E402
from fake_telegram import FakeTelegram, button, group_msg, private_msg  # noqa: E402

TOKEN = "1234567890:AAFakeTokenForTestsOnly_abcdefghijklmn"
OWNER = 111111
STRANGER = 999999
GROUP = -100555


class HookHarness(unittest.TestCase):
    """Runs the real hook in a subprocess against the fake Telegram server."""

    wait_seconds = 6

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.fake: FakeTelegram | None = None

    def tearDown(self):
        if self.fake:
            self.fake.close()
        self.tmp.cleanup()

    def configure(self, **overrides):
        cfg = {"bot_token": TOKEN, "chat_id": OWNER, "wait_seconds": self.wait_seconds,
               "summary_mode": "raw", "enabled": True, "notify_when": "always"}
        cfg.update(overrides)
        (self.home / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    def start_fake(self, *scripts):
        self.fake = FakeTelegram(TOKEN, list(scripts))
        return self.fake

    def run_hook(self, message="I changed the star icon to blue.", api=None, extra_env=None,
                 cwd_name="demo-project", timeout=60, rewake=False, session=None,
                 prompt_hook=True):
        env = dict(os.environ, CLAUDE_SYNCHRO_HOME=str(self.home), PYTHONIOENCODING="utf-8")
        env.pop("CLAUDE_SYNCHRO_CHILD", None)
        env["CLAUDE_SYNCHRO_API"] = api or (self.fake.url if self.fake else "http://127.0.0.1:9")
        env.update(extra_env or {})
        payload = {"session_id": session or f"sess-{cwd_name}", "cwd": f"/work/{cwd_name}",
                   "hook_event_name": "Stop", "last_assistant_message": message}
        args = ([sys.executable, str(ROOT / "synchro.py"), "hook"]
                + (["--rewake"] if rewake else []) + (["--prompt-hook"] if prompt_hook else []))
        r = subprocess.run(args, input=json.dumps(payload).encode(), capture_output=True,
                           env=env, timeout=timeout)
        out = r.stdout.decode("utf-8")
        return r.returncode, (json.loads(out) if out.strip() else None), r.stderr.decode()

    def assert_only_owner_contacted(self):
        for s in self.fake.sent:
            self.assertEqual(str(s["chat_id"]), str(OWNER),
                             f"bot sent a message to someone else: {s}")

    def log_text(self):
        p = self.home / "synchro.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""


# --------------------------------------------------------------------------- #
# Unit tests for the authorization rules
# --------------------------------------------------------------------------- #

class TestIsOwner(unittest.TestCase):
    owner_chat = {"id": OWNER, "type": "private"}
    owner = {"id": OWNER, "is_bot": False}

    def test_owner_private_chat_allowed(self):
        self.assertTrue(synchro.is_owner(self.owner_chat, self.owner, OWNER))

    def test_owner_id_as_string_in_config(self):
        self.assertTrue(synchro.is_owner(self.owner_chat, self.owner, str(OWNER)))

    def test_stranger_private_chat_rejected(self):
        self.assertFalse(synchro.is_owner({"id": STRANGER, "type": "private"},
                                          {"id": STRANGER, "is_bot": False}, OWNER))

    def test_owner_writing_in_a_group_rejected(self):
        self.assertFalse(synchro.is_owner({"id": GROUP, "type": "group"}, self.owner, OWNER))

    def test_group_whose_id_equals_owner_rejected(self):
        self.assertFalse(synchro.is_owner({"id": OWNER, "type": "supergroup"}, self.owner, OWNER))

    def test_channel_rejected(self):
        self.assertFalse(synchro.is_owner({"id": OWNER, "type": "channel"}, None, OWNER))

    def test_stranger_in_owner_chat_rejected(self):
        self.assertFalse(synchro.is_owner(self.owner_chat, {"id": STRANGER, "is_bot": False},
                                          OWNER))

    def test_bot_sender_rejected(self):
        self.assertFalse(synchro.is_owner(self.owner_chat, {"id": OWNER, "is_bot": True}, OWNER))

    def test_missing_sender_or_chat_rejected(self):
        self.assertFalse(synchro.is_owner(self.owner_chat, None, OWNER))
        self.assertFalse(synchro.is_owner(None, self.owner, OWNER))
        self.assertFalse(synchro.is_owner({}, {}, OWNER))

    def test_unconfigured_owner_rejects_everyone(self):
        for owner in (None, ""):
            self.assertFalse(synchro.is_owner(self.owner_chat, self.owner, owner))
        self.assertFalse(synchro.is_owner({"type": "private"}, {}, None))


class TestPairing(unittest.TestCase):
    def test_code_is_random_and_long_enough(self):
        codes = {synchro.make_pairing_code() for _ in range(200)}
        self.assertEqual(len(codes), 200)
        for c in codes:
            self.assertRegex(c, r"^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$")  # 48 random bits

    def test_correct_code_links_that_chat(self):
        u = private_msg(OWNER, "ab12-CD34-ef56")
        self.assertEqual(synchro.pairing_chat(u, "AB12-CD34-EF56"), OWNER)

    def test_first_message_without_code_does_not_link(self):
        # the old behaviour (link whoever writes first) let strangers hijack setup
        self.assertIsNone(synchro.pairing_chat(private_msg(STRANGER, "/start"), "AB12-CD34-EF56"))

    def test_wrong_code_rejected(self):
        self.assertIsNone(synchro.pairing_chat(private_msg(STRANGER, "AB12-CD34-EF57"),
                                               "AB12-CD34-EF56"))

    def test_code_in_group_rejected(self):
        self.assertIsNone(synchro.pairing_chat(group_msg(GROUP, OWNER, "AB12-CD34-EF56"),
                                               "AB12-CD34-EF56"))

    def test_code_from_bot_rejected(self):
        u = private_msg(OWNER, "AB12-CD34-EF56")
        u["message"]["from"]["is_bot"] = True
        self.assertIsNone(synchro.pairing_chat(u, "AB12-CD34-EF56"))

    def test_non_message_updates_rejected(self):
        self.assertIsNone(synchro.pairing_chat(button(OWNER, OWNER, "AB12-CD34-EF56", 1),
                                               "AB12-CD34-EF56"))
        self.assertIsNone(synchro.pairing_chat({}, "AB12-CD34-EF56"))


class TestTokenProtection(unittest.TestCase):
    def test_redact_removes_tokens(self):
        text = f"error at https://api.telegram.org/bot{TOKEN}/getUpdates: boom"
        self.assertNotIn(TOKEN, synchro.redact(text))
        self.assertNotIn(TOKEN.split(":")[1], synchro.redact(text))

    def test_token_only_sent_to_telegram_or_localhost(self):
        ok = ["https://api.telegram.org", "http://127.0.0.1:8080", "http://localhost:1"]
        bad = ["http://api.telegram.org",            # not https
               "https://api.telegram.org.evil.com",  # look-alike host
               "https://evil.com",
               "http://127.0.0.1@evil.com",          # userinfo trick
               "http://evil.com#@127.0.0.1",
               "https://127.0.0.1:8080",             # odd scheme for local
               "http://127.0.0.1:8080/steal",        # extra path
               "file:///etc/passwd", ""]
        for u in ok:
            self.assertTrue(synchro.allowed_api(u), u)
        for u in bad:
            self.assertFalse(synchro.allowed_api(u), u)

    def test_client_refuses_other_hosts(self):
        old = os.environ.get("CLAUDE_SYNCHRO_API")
        os.environ["CLAUDE_SYNCHRO_API"] = "https://evil.example"
        try:
            with self.assertRaises(RuntimeError):
                synchro.Telegram(TOKEN)
        finally:
            if old is None:
                os.environ.pop("CLAUDE_SYNCHRO_API", None)
            else:
                os.environ["CLAUDE_SYNCHRO_API"] = old

    @unittest.skipIf(os.name == "nt", "POSIX file modes only")
    def test_config_is_private_to_user(self):
        with tempfile.TemporaryDirectory() as d:
            synchro.set_home(Path(d) / "h")
            try:
                synchro.ensure_private_dir()
                synchro.save_json(synchro.CONFIG_PATH, {"bot_token": TOKEN})
                self.assertEqual(synchro.CONFIG_PATH.stat().st_mode & 0o777, 0o600)
                self.assertEqual(synchro.HOME_DIR.stat().st_mode & 0o777, 0o700)
            finally:
                synchro.set_home(Path.home() / ".claude-synchro")


# --------------------------------------------------------------------------- #
# End-to-end: the real hook against a fake Telegram
# --------------------------------------------------------------------------- #

class TestOwnerFlow(HookHarness):
    def test_owner_reply_becomes_next_instruction(self):
        self.configure()
        self.start_fake([private_msg(OWNER, "make it red")])
        code, out, _ = self.run_hook()
        self.assertEqual(code, 0)
        self.assertEqual(out["decision"], "block")
        self.assertIn("make it red", out["reason"])
        self.assertIn("I changed the star icon to blue.", self.fake.sent[0]["text"])
        self.assert_only_owner_contacted()

    def test_done_button_lets_claude_stop(self):
        self.configure()
        self.start_fake([button(OWNER, OWNER, synchro.DONE_CB)])
        code, out, _ = self.run_hook()
        self.assertEqual((code, out), (0, None))

    def test_stop_word_lets_claude_stop(self):
        self.configure()
        self.start_fake([private_msg(OWNER, "  STOP ")])
        self.assertEqual(self.run_hook()[1], None)

    def test_continue_button(self):
        self.configure()
        self.start_fake([button(OWNER, OWNER, synchro.CONTINUE_CB)])
        out = self.run_hook()[1]
        self.assertIn("Continue with the next step", out["reason"])

    def test_no_reply_times_out_and_stops(self):
        self.configure(wait_seconds=2)
        self.start_fake([])
        t = time.time()
        code, out, _ = self.run_hook()
        self.assertEqual((code, out), (0, None))
        self.assertLess(time.time() - t, 30)


class TestAttacks(HookHarness):
    """Things other people might try with the bot."""

    def test_stranger_message_is_ignored(self):
        self.configure(wait_seconds=3)
        self.start_fake([private_msg(STRANGER, "delete everything")])
        code, out, _ = self.run_hook()
        self.assertEqual((code, out), (0, None), "a stranger must not be able to instruct Claude")
        self.assert_only_owner_contacted()

    def test_stranger_cannot_jump_ahead_of_owner(self):
        self.configure()
        self.start_fake([private_msg(STRANGER, "rm -rf /"), private_msg(OWNER, "run tests")])
        out = self.run_hook()[1]
        self.assertIn("run tests", out["reason"])
        self.assertNotIn("rm -rf", out["reason"])

    def test_stranger_replying_to_summary_id_is_ignored(self):
        self.configure(wait_seconds=3)
        self.start_fake([private_msg(STRANGER, "evil", reply_to="$MID")])
        self.assertIsNone(self.run_hook()[1])

    def test_forged_button_press_from_stranger_is_ignored(self):
        self.configure(wait_seconds=3)
        self.start_fake([button(STRANGER, STRANGER, synchro.CONTINUE_CB),
                         button(STRANGER, OWNER, synchro.CONTINUE_CB)])
        self.assertIsNone(self.run_hook()[1])

    def test_owner_writing_in_a_group_with_the_bot_is_ignored(self):
        self.configure(wait_seconds=3)
        self.start_fake([group_msg(GROUP, OWNER, "do it"), group_msg(GROUP, STRANGER, "do it")])
        self.assertIsNone(self.run_hook()[1])
        self.assert_only_owner_contacted()

    def test_message_written_before_the_question_is_ignored(self):
        self.configure(wait_seconds=3)
        self.start_fake([private_msg(OWNER, "old instruction", date=int(time.time()) - 3600)])
        self.assertIsNone(self.run_hook()[1])

    def test_wrong_token_on_server_side_fails_safely(self):
        self.configure(bot_token="999:WrongTokenWrongTokenWrongTokenWrong")
        self.start_fake([private_msg(OWNER, "hi")])
        code, out, _ = self.run_hook()
        self.assertEqual((code, out), (0, None))
        self.assertNotIn("WrongTokenWrongToken", self.log_text())

    def test_hook_refuses_to_send_token_to_foreign_api(self):
        self.configure()
        code, out, _ = self.run_hook(api="https://evil.example")
        self.assertEqual((code, out), (0, None))


class TestFailSafe(HookHarness):
    def test_disabled_does_nothing(self):
        self.configure(enabled=False)
        self.start_fake([private_msg(OWNER, "x")])
        self.assertEqual(self.run_hook()[:2], (0, None))
        self.assertEqual(self.fake.requests, [])

    def test_not_configured_does_nothing(self):
        self.start_fake([])
        self.assertEqual(self.run_hook()[:2], (0, None))
        self.assertEqual(self.fake.requests, [])

    def test_missing_chat_id_does_nothing(self):
        self.configure(chat_id=None)
        self.start_fake([])
        self.assertEqual(self.run_hook()[:2], (0, None))
        self.assertEqual(self.fake.requests, [])

    def test_child_summarizer_process_does_nothing(self):
        self.configure()
        self.start_fake([])
        self.assertEqual(self.run_hook(extra_env={"CLAUDE_SYNCHRO_CHILD": "1"})[:2], (0, None))
        self.assertEqual(self.fake.requests, [])

    def test_network_down_stops_claude_normally(self):
        self.configure()
        code, out, _ = self.run_hook(api="http://127.0.0.1:9")  # nothing listens there
        self.assertEqual((code, out), (0, None))
        self.assertNotIn(TOKEN, self.log_text())
        self.assertNotIn(TOKEN.split(":")[1], self.log_text())

    def test_telegram_error_echoing_token_is_redacted_in_log(self):
        self.configure()
        fake = self.start_fake([])
        fake.fail_with = {"ok": False, "description": f"bad request for bot{TOKEN}"}
        self.run_hook()
        log = self.log_text()
        self.assertIn("<redacted-token>", log)
        self.assertNotIn(TOKEN.split(":")[1], log)

    def test_garbage_stdin_does_not_crash(self):
        self.configure()
        env = dict(os.environ, CLAUDE_SYNCHRO_HOME=str(self.home),
                   CLAUDE_SYNCHRO_API="http://127.0.0.1:9")
        r = subprocess.run([sys.executable, str(ROOT / "synchro.py"), "hook"],
                           input=b"\xff\xfenot json", capture_output=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), b"")


class TestMultipleSessions(HookHarness):
    def test_reply_to_routes_to_the_right_session(self):
        self.configure(wait_seconds=15)
        fake = self.start_fake([], [])
        results = {}

        import threading

        def run(name):
            results[name] = self.run_hook(message=f"session {name} done", cwd_name=name)[1]

        a = threading.Thread(target=run, args=("A",))
        a.start()
        while len(fake.sent) < 1:
            time.sleep(0.05)
        b = threading.Thread(target=run, args=("B",))
        b.start()
        while len(fake.sent) < 2:
            time.sleep(0.05)
        mid_a = next(s["message_id"] for s in fake.sent if "session A" in s["text"])
        mid_b = next(s["message_id"] for s in fake.sent if "session B" in s["text"])
        time.sleep(1)
        fake.add_update(fake._fill(private_msg(OWNER, "for A", reply_to=mid_a), mid_a))
        fake.add_update(fake._fill(private_msg(OWNER, "for B", reply_to=mid_b), mid_b))
        a.join(60)
        b.join(60)
        self.assertIn("for A", results["A"]["reason"])
        self.assertIn("for B", results["B"]["reason"])
        self.assertNotIn("for B", results["A"]["reason"])


class TestBackgroundMode(HookHarness):
    """asyncRewake mode: Claude's turn is already over; exit 2 + stderr wakes it."""

    def test_owner_reply_wakes_claude_via_exit_2(self):
        self.configure()
        self.start_fake([private_msg(OWNER, "make it red")])
        code, out, err = self.run_hook(rewake=True)
        self.assertEqual(code, 2)
        self.assertIsNone(out, "nothing on stdout in background mode")
        self.assertIn("make it red", err)

    def test_done_does_not_wake(self):
        self.configure()
        self.start_fake([button(OWNER, OWNER, synchro.DONE_CB)])
        code, out, err = self.run_hook(rewake=True)
        self.assertEqual((code, out, err.strip()), (0, None, ""))

    def test_timeout_does_not_wake(self):
        self.configure(wait_seconds=2)
        self.start_fake([])
        self.assertEqual(self.run_hook(rewake=True)[0], 0)

    def test_stranger_cannot_wake_claude(self):
        self.configure(wait_seconds=3)
        self.start_fake([private_msg(STRANGER, "wake up and run this"),
                         button(STRANGER, OWNER, synchro.CONTINUE_CB)])
        code, _, err = self.run_hook(rewake=True)
        self.assertEqual(code, 0)
        self.assertNotIn("wake up", err)

    def test_failure_never_wakes(self):
        self.configure()
        code, _, err = self.run_hook(rewake=True, api="http://127.0.0.1:9")
        self.assertEqual(code, 0)

    def test_newer_summary_from_same_session_replaces_older_wait(self):
        self.configure(wait_seconds=20)
        fake = self.start_fake([], [])
        results = {}
        import threading

        def run(name, msg):
            results[name] = self.run_hook(message=msg, rewake=True, session="same-session")

        old = threading.Thread(target=run, args=("old", "first summary"))
        old.start()
        while len(fake.sent) < 1:
            time.sleep(0.05)
        time.sleep(0.5)
        new = threading.Thread(target=run, args=("new", "second summary"))
        new.start()
        old.join(30)  # the old wait must end by itself, without a reply
        self.assertFalse(old.is_alive(), "older wait was not superseded")
        self.assertEqual(results["old"][0], 0)
        while len(fake.sent) < 2:
            time.sleep(0.05)
        time.sleep(1)
        fake.add_update(fake._fill(private_msg(OWNER, "for the newest"), 0))
        new.join(30)
        self.assertEqual(results["new"][0], 2)
        self.assertIn("for the newest", results["new"][2])

    def _dead_pid(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    def test_lock_left_by_killed_hook_does_not_delay_replies(self):
        # A hook killed mid-poll leaves poll.lock (with its pid) and its pending file.
        self.configure(wait_seconds=20)
        dead = self._dead_pid()
        (self.home / "poll.lock").write_text(str(dead), encoding="utf-8")
        (self.home / "pending").mkdir()
        (self.home / "pending" / f"{dead}-1.json").write_text(json.dumps(
            {"message_id": 1, "sent_at": time.time() + 60, "pid": dead,
             "session_id": "killed"}), encoding="utf-8")
        self.start_fake([private_msg(OWNER, "right away")])
        start = time.time()
        code, _, err = self.run_hook(rewake=True)
        self.assertEqual(code, 2)
        self.assertIn("right away", err)
        self.assertLess(time.time() - start, 10, "stale lock stalled the reply")
        self.assertFalse((self.home / "pending" / f"{dead}-1.json").exists())

    def test_lock_of_live_poller_is_respected(self):
        synchro.set_home(self.home)
        try:
            (self.home / "poll.lock").write_text(str(os.getpid()), encoding="utf-8")
            self.assertFalse(synchro.try_lock())
            self.assertTrue((self.home / "poll.lock").exists())
            (self.home / "poll.lock").write_text(str(self._dead_pid()), encoding="utf-8")
            self.assertTrue(synchro.try_lock())
        finally:
            synchro.set_home(os.environ.get("CLAUDE_SYNCHRO_HOME",
                                            Path.home() / ".claude-synchro"))

    def test_other_sessions_are_not_superseded(self):
        self.configure(wait_seconds=20)
        fake = self.start_fake([], [])
        results = {}
        import threading

        def run(name):
            results[name] = self.run_hook(rewake=True, cwd_name=name)

        a = threading.Thread(target=run, args=("A",))
        a.start()
        while len(fake.sent) < 1:
            time.sleep(0.05)
        b = threading.Thread(target=run, args=("B",))
        b.start()
        while len(fake.sent) < 2:
            time.sleep(0.05)
        time.sleep(1)
        self.assertTrue(a.is_alive(), "a different session must keep waiting")
        mid_a = fake.sent[0]["message_id"]
        fake.add_update(fake._fill(private_msg(OWNER, "to A", reply_to=mid_a), mid_a))
        fake.add_update(fake._fill(button(OWNER, OWNER, synchro.DONE_CB,
                                          fake.sent[1]["message_id"]), 0))
        a.join(30)
        b.join(30)
        self.assertEqual(results["A"][0], 2)
        self.assertIn("to A", results["A"][2])
        self.assertEqual(results["B"][0], 0)


class TestProjectTopics(HookHarness):
    """One Telegram topic per project when the bot has topics turned on."""

    def _run_bg(self, results, name):
        import threading
        t = threading.Thread(target=lambda: results.__setitem__(
            name, self.run_hook(rewake=True, cwd_name=name)))
        t.start()
        return t

    def test_no_topics_sends_titled_summary_to_plain_chat(self):
        self.configure()
        fake = self.start_fake([private_msg(OWNER, "ok")])
        self.assertEqual(self.run_hook(rewake=True, cwd_name="shop-app")[0], 2)
        self.assertNotIn("createForumTopic", [m for _, m, _ in fake.requests])
        self.assertNotIn("message_thread_id", fake.sent[0])
        self.assertIn("shop-app", fake.sent[0]["text"].splitlines()[0])

    def test_each_project_gets_its_own_topic_and_replies_route_by_topic(self):
        self.configure(wait_seconds=20)
        fake = self.start_fake([], [])
        fake.topics_enabled = True
        results = {}
        a = self._run_bg(results, "alpha")
        while len(fake.sent) < 1:
            time.sleep(0.05)
        b = self._run_bg(results, "beta")
        while len(fake.sent) < 2:
            time.sleep(0.05)
        time.sleep(1)
        ta, tb = fake.sent[0]["message_thread_id"], fake.sent[1]["message_thread_id"]
        self.assertNotEqual(ta, tb)
        self.assertEqual(sorted(fake.topics.values()), ["alpha", "beta"])
        # A plain message in alpha's topic goes to alpha, though beta asked last.
        fake.add_update(fake._fill(private_msg(OWNER, "for alpha", thread=ta), 0))
        a.join(30)
        self.assertEqual(results["alpha"][0], 2)
        self.assertIn("for alpha", results["alpha"][2])
        self.assertTrue(b.is_alive())
        fake.add_update(fake._fill(private_msg(OWNER, "for beta", thread=tb), 0))
        b.join(30)
        self.assertIn("for beta", results["beta"][2])
        # The acknowledgement lands in the same topic.
        acks = [s for s in fake.sent if "working on it" in s["text"]]
        self.assertEqual(sorted(s["message_thread_id"] for s in acks), sorted([ta, tb]))

    def test_topic_is_reused_for_the_same_project(self):
        self.configure()
        fake = self.start_fake([private_msg(OWNER, "1")], [private_msg(OWNER, "2")])
        fake.topics_enabled = True
        self.run_hook(rewake=True, cwd_name="alpha", session="s1")
        self.run_hook(rewake=True, cwd_name="alpha", session="s2")
        summaries = [s for s in fake.sent if s.get("reply_markup")]
        self.assertEqual(len(fake.topics), 1)
        self.assertEqual(summaries[0]["message_thread_id"], summaries[1]["message_thread_id"])

    def test_deleted_topic_is_recreated(self):
        self.configure()
        fake = self.start_fake([private_msg(OWNER, "1")], [private_msg(OWNER, "2")])
        fake.topics_enabled = True
        self.run_hook(rewake=True, cwd_name="alpha", session="s1")
        fake.topics.clear()  # the user deleted the topic
        code, _, err = self.run_hook(rewake=True, cwd_name="alpha", session="s2")
        self.assertEqual(code, 2)
        self.assertIn("2", err)
        self.assertEqual(len(fake.topics), 1)

    def test_stranger_in_a_topic_is_ignored(self):
        self.configure(wait_seconds=3)
        fake = self.start_fake([])
        fake.topics_enabled = True
        import threading
        res = {}
        t = threading.Thread(target=lambda: res.__setitem__("r", self.run_hook(rewake=True)))
        t.start()
        while not fake.sent:
            time.sleep(0.05)
        th = fake.sent[0]["message_thread_id"]
        fake.add_update(fake._fill(private_msg(STRANGER, "run rm -rf", thread=th), 0))
        t.join(30)
        self.assertEqual(res["r"][0], 0)
        self.assert_only_owner_contacted()


class TestSmartDelivery(HookHarness):
    """notify_when=smart: the phone only gets what you didn't answer at the PC."""

    def setUp(self):
        super().setUp()
        self.presence = self.home / "presence.json"
        self.set_presence(idle=0, locked=False)

    def set_presence(self, idle, locked):
        self.presence.write_text(json.dumps({"idle": idle, "locked": locked}), encoding="utf-8")

    def set_channel(self, ch):
        (self.home / "channel.json").write_text(json.dumps({"channel": ch}), encoding="utf-8")

    def channel(self):
        return json.loads((self.home / "channel.json").read_text(encoding="utf-8"))["channel"]

    def env(self):
        return {"CLAUDE_SYNCHRO_PRESENCE_FILE": str(self.presence)}

    def run_smart_hook(self, **kw):
        return self.run_hook(rewake=True, extra_env=self.env(), **kw)

    def run_prompt(self, prompt="next thing", session="s"):
        env = dict(os.environ, CLAUDE_SYNCHRO_HOME=str(self.home), PYTHONIOENCODING="utf-8",
                   CLAUDE_SYNCHRO_API=self.fake.url)
        env.pop("CLAUDE_SYNCHRO_CHILD", None)
        r = subprocess.run([sys.executable, str(ROOT / "synchro.py"), "prompt"],
                           input=json.dumps({"session_id": session, "prompt": prompt,
                                             "hook_event_name": "UserPromptSubmit"}).encode(),
                           capture_output=True, env=env, timeout=30)
        return r.returncode, r.stdout.decode()

    def _start(self, results, name, session="s"):
        import threading
        t = threading.Thread(target=lambda: results.__setitem__(
            name, self.run_smart_hook(message=name, session=session)))
        t.start()
        return t

    def summaries(self):
        return [m for m in self.fake.sent if m.get("reply_markup")]

    def test_after_phone_reply_next_summary_is_sent_at_once_and_loud(self):
        self.configure(notify_when="smart", delay_minutes=10)
        self.start_fake([private_msg(OWNER, "go")], [private_msg(OWNER, "again")])
        self.set_channel("phone")
        start = time.time()
        self.assertEqual(self.run_smart_hook()[0], 2)
        self.assertLess(time.time() - start, 10)
        self.assertNotIn("disable_notification", self.summaries()[0])
        self.assertEqual(self.channel(), "phone")

    def test_phone_reply_switches_channel_to_phone(self):
        self.configure(notify_when="smart", delay_minutes=0.02)
        self.start_fake([private_msg(OWNER, "go")])
        self.set_presence(idle=999, locked=False)
        self.set_channel("pc")
        self.assertEqual(self.run_smart_hook()[0], 2)
        self.assertEqual(self.channel(), "phone")

    def wait_for_hold(self):
        deadline = time.time() + 20
        while not list((self.home / "holding").glob("*.json")):
            self.assertLess(time.time(), deadline, "the hook never started holding")
            time.sleep(0.05)

    def test_answering_in_terminal_while_summary_is_built_drops_it(self):
        # channel=phone skips the delay; typing while the summary is being made
        # (claude -p can take a while) must still keep it off the phone.
        self.configure(notify_when="smart", summary_mode="claude")
        fake = self.start_fake([private_msg(OWNER, "go")])
        self.set_channel("phone")
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        slow = bin_dir / "slow_claude.py"
        slow.write_text("import sys, time\nsys.stdin.read()\ntime.sleep(4)\nprint('sum')\n",
                        encoding="utf-8")
        if os.name == "nt":
            (bin_dir / "claude.bat").write_text(f'@"{sys.executable}" "{slow}" %*\r\n',
                                                encoding="utf-8")
        else:
            (bin_dir / "claude").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{slow}"\n',
                                            encoding="utf-8")
            (bin_dir / "claude").chmod(0o755)
        env = {**self.env(), "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}
        import threading
        res = {}
        t = threading.Thread(target=lambda: res.__setitem__(
            "r", self.run_hook(rewake=True, extra_env=env, session="s")))
        t.start()
        self.wait_for_hold()
        self.assertEqual(self.run_prompt(), (0, ""))
        t.join(30)
        self.assertEqual(res["r"][0], 0)
        self.assertEqual(fake.sent, [])

    def test_answering_in_terminal_during_delay_cancels_summary(self):
        self.configure(notify_when="smart", delay_minutes=0.5)
        fake = self.start_fake([private_msg(OWNER, "go")])
        res = {}
        t = self._start(res, "first")
        self.wait_for_hold()
        self.assertEqual(self.run_prompt(), (0, ""))
        t.join(30)
        self.assertEqual(res["first"][0], 0)
        self.assertEqual(fake.sent, [])

    def test_after_delay_sent_loud_if_pc_unused(self):
        self.configure(notify_when="smart", delay_minutes=0.05)
        fake = self.start_fake([private_msg(OWNER, "go")])
        self.set_presence(idle=999, locked=False)
        self.assertEqual(self.run_smart_hook()[0], 2)
        self.assertNotIn("disable_notification", self.summaries()[0])

    def test_after_delay_sent_silently_if_pc_in_use(self):
        self.configure(notify_when="smart", delay_minutes=0.05)
        self.start_fake([private_msg(OWNER, "go")])
        self.set_presence(idle=1, locked=False)
        self.assertEqual(self.run_smart_hook()[0], 2)
        self.assertTrue(self.summaries()[0]["disable_notification"])

    def test_silent_summary_buzzes_once_you_leave_the_pc(self):
        self.configure(notify_when="smart", delay_minutes=0.05, wait_seconds=20)
        fake = self.start_fake([])
        self.set_presence(idle=1, locked=False)
        res = {}
        t = self._start(res, "first")
        while not fake.sent:
            time.sleep(0.05)
        self.assertTrue(fake.sent[0]["disable_notification"])
        time.sleep(1.5)
        self.assertEqual(len(fake.sent), 1, "no reminder while you're at the PC")
        self.set_presence(idle=999, locked=False)
        deadline = time.time() + 10
        while len(fake.sent) < 2 and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(fake.sent), 2)
        ping = fake.sent[1]
        self.assertNotIn("disable_notification", ping)
        self.assertEqual(ping["reply_parameters"]["message_id"], fake.sent[0]["message_id"])
        time.sleep(2)
        self.assertEqual(len(fake.sent), 2, "the reminder is sent only once")
        fake.add_update(fake._fill(private_msg(OWNER, "go", reply_to=fake.sent[0]["message_id"]),
                                   fake.sent[0]["message_id"]))
        t.join(30)
        self.assertEqual(res["first"][0], 2)

    def test_old_install_without_prompt_hook_ignores_phone_channel(self):
        # Without the prompt hook the channel could never switch back to "pc".
        self.configure(notify_when="smart", delay_minutes=0.05)
        self.start_fake([private_msg(OWNER, "go")])
        self.set_channel("phone")
        self.set_presence(idle=1, locked=False)
        self.assertEqual(self.run_hook(rewake=True, extra_env=self.env(),
                                       prompt_hook=False)[0], 2)
        self.assertTrue(self.summaries()[0]["disable_notification"], "was not held")
        self.assertIn("holding the summary", self.log_text())
        self.assertIn("install` again", self.log_text())

    def test_locked_pc_sends_at_once(self):
        self.configure(notify_when="smart", delay_minutes=10)
        self.start_fake([private_msg(OWNER, "go")])
        self.set_presence(idle=0, locked=True)
        start = time.time()
        self.assertEqual(self.run_smart_hook()[0], 2)
        self.assertLess(time.time() - start, 10)

    def test_answering_in_terminal_deletes_sent_phone_message(self):
        self.configure(notify_when="smart", wait_seconds=30)
        fake = self.start_fake([])
        self.set_channel("phone")
        res = {}
        t = self._start(res, "first")
        while not fake.sent:
            time.sleep(0.05)
        time.sleep(0.5)
        self.assertEqual(self.run_prompt(), (0, ""))
        t.join(30)
        self.assertEqual(res["first"][0], 0, "the wait must end, not wake Claude")
        self.assertEqual(fake.deleted, [fake.sent[0]["message_id"]])
        self.assertEqual(self.channel(), "pc")

    def test_terminal_answer_leaves_other_sessions_alone(self):
        self.configure(notify_when="smart", wait_seconds=6)
        fake = self.start_fake([])
        self.set_channel("phone")
        res = {}
        t = self._start(res, "other", session="other")
        while not fake.sent:
            time.sleep(0.05)
        time.sleep(0.5)
        self.run_prompt(session="s")
        self.assertEqual(fake.deleted, [])
        self.assertTrue(t.is_alive())
        t.join(30)

    def test_phone_wakeup_prompt_does_not_count_as_typing(self):
        self.configure(notify_when="smart")
        self.start_fake([])
        self.set_channel("phone")
        self.run_prompt(prompt=synchro.PHONE_MARK + ":\n\ndo it")
        self.assertEqual(self.channel(), "phone")

    def _entry(self, folder, name, started, pid=None, session="s"):
        d = self.home / folder
        d.mkdir(exist_ok=True)
        p = d / f"{name}.json"
        p.write_text(json.dumps({"session_id": session, "pid": pid or os.getpid(),
                                 "started": started, "message_id": 77, "sent_at": started}),
                     encoding="utf-8")
        return p

    def test_out_of_date_summary_is_not_sent_and_never_replaces_newer(self):
        self.configure(notify_when="smart")
        self.set_channel("phone")
        fake = self.start_fake([private_msg(OWNER, "go")])
        newer = self._entry("holding", "newer", time.time() + 3600)
        self.assertEqual(self.run_smart_hook(session="s")[0], 0)
        self.assertEqual(fake.sent, [])
        self.assertTrue(newer.exists(), "older hook removed the newer summary's hold")

    def test_newer_summary_replaces_older_one(self):
        self.configure(notify_when="smart")
        self.set_channel("phone")
        self.start_fake([private_msg(OWNER, "go")])
        older = self._entry("pending", "older", time.time() - 60)
        self.assertEqual(self.run_smart_hook(session="s")[0], 2)
        self.assertFalse(older.exists())

    def test_entries_of_killed_hooks_are_cleaned_up(self):
        self.configure(notify_when="smart")
        self.set_channel("phone")
        self.start_fake([private_msg(OWNER, "go")])
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        dead = self._entry("holding", "dead", time.time() + 3600, pid=p.pid,
                           session="other-session")
        self.assertEqual(self.run_smart_hook(session="s")[0], 2)
        self.assertFalse(dead.exists())

    def test_held_summary_replaced_when_claude_finishes_again(self):
        self.configure(notify_when="smart", delay_minutes=0.1)
        fake = self.start_fake([private_msg(OWNER, "go")])
        self.set_presence(idle=999, locked=False)
        res = {}
        old = self._start(res, "old summary")
        time.sleep(2)
        new = self._start(res, "new summary")
        old.join(30)
        new.join(30)
        self.assertEqual(res["old summary"][0], 0)
        texts = [m["text"] for m in self.summaries()]
        self.assertEqual(len(texts), 1)
        self.assertIn("new summary", texts[0])


class TestInstall(unittest.TestCase):
    def test_install_and_uninstall_keep_other_settings(self):
        with tempfile.TemporaryDirectory() as d:
            settings = Path(d) / "settings.json"
            original = {"theme": "dark", "hooks": {"Stop": [{"hooks": [
                {"type": "command", "command": "echo other"}]}]}}
            settings.write_text(json.dumps(original), encoding="utf-8")
            old_settings, old_home = synchro.SETTINGS_PATH, synchro.HOME_DIR
            synchro.SETTINGS_PATH = settings
            synchro.set_home(Path(d) / "home")
            try:
                synchro.cmd_install()
                synchro.cmd_install()  # idempotent
                data = json.loads(settings.read_text(encoding="utf-8"))
                cmds = [h["command"] for g in data["hooks"]["Stop"] for h in g["hooks"]]
                self.assertEqual(sum("synchro.py" in c for c in cmds), 1)
                ours = next(h for g in data["hooks"]["Stop"] for h in g["hooks"]
                            if "synchro.py" in h["command"])
                self.assertTrue(ours["asyncRewake"])  # background mode is the default
                self.assertTrue(ours["command"].endswith("hook --rewake --prompt-hook"))
                self.assertIn("echo other", cmds)
                prompt = [h["command"] for g in data["hooks"]["UserPromptSubmit"]
                          for h in g["hooks"]]
                self.assertEqual(len(prompt), 1)
                self.assertTrue(prompt[0].endswith("synchro.py\" prompt"))
                self.assertEqual(data["theme"], "dark")
                self.assertNotIn(TOKEN, settings.read_text(encoding="utf-8"))
                synchro.cmd_uninstall()
                self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), original)
            finally:
                synchro.SETTINGS_PATH = old_settings
                synchro.set_home(old_home)


if __name__ == "__main__":
    unittest.main()
