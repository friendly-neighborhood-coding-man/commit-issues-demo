import hmac
import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stderr
from pathlib import Path
from unittest.mock import patch

from commit_issues.__main__ import main
from commit_issues.debate import FIXTURE_FILES, FIXTURE_TARGET, ORDER, observe
from commit_issues.github import AppError, GitHub
from commit_issues.slack import SlackConnector, SlackDebate, SlackScope, event_response
from commit_issues.slack_state import SlackState
from commit_issues.storage import MAX_MODEL_CALLS, Store
from commit_issues.workflow import prepare

SCOPE = SlackScope("TDEMO", "CDEMO", "UOWNER", "ADEMO", "UBOT")
SECRET = "offline-slack-test-secret"
NOW = 1_795_630_000
ROOT = f"{NOW}.000001"
GATEWAY = "https://api.sprites.dev/v1/gateway/custom_api/conn_demo"


class FakeGithub:
    def __init__(self):
        self.head = FIXTURE_TARGET["head"]

    def target(self, number, *, public_only):
        assert public_only is True
        return {**FIXTURE_TARGET, "head": self.head}


class SlackTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "state.sqlite3"
        with closing(Store(self.db)):
            pass
        self.state = SlackState(self.db, "demo/leftovers#42")
        self.github = FakeGithub()
        self.sent = []
        self.fail_post = False
        self.team = SCOPE.team
        self.slack = SlackConnector(GATEWAY, SCOPE, self.send)
        self.run = self.debate()

    def send(self, method, url, *, body, headers, max_bytes):
        self.assertEqual(method, "POST")
        self.assertNotIn("Authorization", headers)
        if url == GATEWAY + "/api/auth.test":
            return {"ok": True, "team_id": self.team, "user_id": SCOPE.bot, "bot_id": "BDEMO"}
        self.assertEqual(url, GATEWAY + "/api/chat.postMessage")
        self.sent.append(body)
        if self.fail_post:
            raise AppError("Uncertain write")
        return {"ok": True, "channel": SCOPE.channel, "ts": f"{NOW}.{len(self.sent):06d}"}

    def debate(self, model="mock"):
        return SlackDebate(self.state, self.slack, self.github, FIXTURE_TARGET, observe(FIXTURE_FILES, 2),
                           {}, model, None, pause=lambda _: None)

    def callback(self, seq, text, **event_overrides):
        event = {"type": "app_mention", "text": f"<@{SCOPE.bot}> {text}", "user": SCOPE.user,
                 "channel": SCOPE.channel, "thread_ts": ROOT, "ts": f"{NOW}.{seq + 100:06d}"}
        return {"type": "event_callback", "team_id": SCOPE.team, "api_app_id": SCOPE.app,
                "event_id": f"Ev{seq}", "event": {**event, **event_overrides}}

    def deliver(self, body, *, secret=SECRET, timestamp=NOW):
        raw = json.dumps(body).encode()
        signature = "v0=" + hmac.digest(secret.encode(), f"v0:{timestamp}:".encode() + raw, "sha256").hex()
        return event_response(raw, str(timestamp), signature, SECRET, SCOPE, self.state, now=NOW)

    def drain(self, debate):
        count = 0
        while debate.step():
            count += 1
            self.assertLessEqual(count, 21)
        return count

    def test_one_root_and_seven_ordered_turns_survive_restart(self):
        self.run.begin(SCOPE)
        self.assertTrue(self.run.step())
        self.state = SlackState(self.db, "demo/leftovers#42")
        resumed = self.debate()
        resumed.begin(SCOPE)
        self.assertEqual(self.drain(resumed), 6)
        self.assertEqual(len(self.sent), 8)
        self.assertNotIn("thread_ts", self.sent[0])
        for emotion, body in zip(ORDER, self.sent[1:]):
            self.assertIn(f"{emotion} ·", body["text"])
            self.assertIn("[scripted]", body["text"])
            self.assertEqual(body["thread_ts"], ROOT)
            self.assertFalse(body["mrkdwn"])
            self.assertFalse(body["unfurl_links"])
            self.assertFalse(body["reply_broadcast"])

    def test_signed_challenge_replay_and_signature(self):
        challenge = {"type": "url_verification", "challenge": "check"}
        self.assertEqual(self.deliver(challenge), (200, {"challenge": "check"}))
        self.assertEqual(self.deliver(challenge, secret="wrong"), (401, {}))
        self.assertEqual(self.deliver(challenge, timestamp=NOW - 301), (401, {}))

    def test_dedupes_events_and_human_note_uses_evidence_separately(self):
        live = self.debate("qwen/qwen3.8-27b")
        live.begin(SCOPE)
        case = self.callback(1, "Anger: Why did this cause panic?")
        self.deliver(case)
        self.deliver(case)
        self.deliver({**case, "event_id": "EvDuplicate"})
        context_seen = []

        def finish(prompt, context):
            context_seen.append((prompt, context))
            return "I am still mad about those brackets!"

        with patch("commit_issues.slack.GroqWriter", return_value=finish) as writer:
            self.assertEqual(self.drain(live), 10)
        self.assertEqual(writer.call_count, 10)
        self.assertTrue(all(call.kwargs["smoke"] for call in writer.call_args_list))
        self.assertEqual([body["text"].split(" · ")[0].split()[-1] for body in self.sent[1:4]],
                         ["Anger", "Sadness", "Fear"])
        for prompt, context in context_seen[:3]:
            self.assertIn("unverified dialogue", prompt)
            self.assertEqual(context["human_note"], {"kind": "question", "text": "Why did this cause panic?"})
            self.assertNotIn("human", context["fact"].lower())
            self.assertNotIn("leftovers.py", json.dumps(context))
        self.assertNotIn("human_note", context_seen[3][1])
        self.assertEqual(context_seen[1][1]["previous_two_turns"][0][0], "Anger")
        self.assertIn("[model]", self.sent[1]["text"])

    def test_intention_and_join_each_get_only_three_replies(self):
        self.run.begin(SCOPE)
        self.assertEqual(self.drain(self.run), 7)
        self.deliver(self.callback(1, "intention: The empty list means no guests."))
        self.assertEqual(self.drain(self.run), 3)
        self.deliver(self.callback(2, ""))
        self.assertEqual(self.drain(self.run), 3)
        with self.state.connection() as db:
            note, = db.execute("SELECT note FROM slack_jobs WHERE event='Ev1'").fetchone()
        self.assertEqual(json.loads(note)["kind"], "intention")

    def test_stop_during_generation_holds_the_turn_and_resume_uses_it_once(self):
        live = self.debate("qwen/qwen3.8-27b")
        live.begin(SCOPE)

        def stop_during_call(prompt, context):
            self.deliver(self.callback(10, "stop"))
            return "These brackets are my entire weekend!"

        with patch("commit_issues.slack.GroqWriter", return_value=stop_during_call) as writer:
            self.assertFalse(live.step())
            self.assertFalse(live.step())
            self.deliver(self.callback(11, "Joy: Change my mind."))
            self.assertFalse(live.step())
            writer.assert_called_once()
            self.assertEqual(len(self.sent), 1)
            self.deliver(self.callback(12, "resume"))
            self.deliver(self.callback(9, "stop"))
            self.assertTrue(live.step())
            self.assertIn("my entire weekend", self.sent[1]["text"])
            writer.assert_called_once()

    def test_scope_and_bot_filters(self):
        self.run.begin(SCOPE)
        for body in ({**self.callback(1, ""), "team_id": "TOTHER"},
                     {**self.callback(2, ""), "api_app_id": "AOTHER"},
                     self.callback(3, "", user="UOTHER"), self.callback(4, "", bot_id="BOTHER"),
                     self.callback(5, "", user=SCOPE.bot), self.callback(6, "", channel="COTHER"),
                     self.callback(7, "", thread_ts=f"{NOW}.000009"), self.callback(8, "", thread_ts=None),
                     self.callback(9, f"intention: {SECRET}"), self.callback(10, "Look at https://example.com")):
            self.assertEqual(self.deliver(body), (200, {}))
        self.assertEqual(self.drain(self.run), 7)
        self.assertEqual(len(self.sent), 8)

    def test_stale_target_and_wrong_outbound_identity_do_not_post(self):
        self.team = "TOTHER"
        with self.assertRaisesRegex(AppError, "different workspace"):
            self.run.begin(SCOPE)
        self.assertEqual(self.sent, [])
        self.team = SCOPE.team
        self.run.begin(SCOPE)
        self.github.head = "d" * 40
        with self.assertRaisesRegex(AppError, "public PR revision changed"):
            self.run.step()
        self.assertEqual(len(self.sent), 1)

    def test_ambiguous_post_is_never_retried(self):
        self.run.begin(SCOPE)
        self.fail_post = True
        with self.assertRaises(AppError):
            self.run.step()
        self.fail_post = False
        reopened = self.debate()
        reopened.begin(SCOPE)
        with self.assertRaisesRegex(AppError, "in progress or unresolved"):
            reopened.step()
        self.assertEqual(len(self.sent), 2)

    def test_groq_respects_shared_budget(self):
        with closing(Store(self.db)) as store, store.db:
            store.db.execute("INSERT INTO model_reservations VALUES ('earlier', ?)", (MAX_MODEL_CALLS - 1,))
        live = self.debate("qwen/qwen3.8-27b")
        live.begin(SCOPE)
        with patch("commit_issues.slack.GroqWriter", return_value=lambda *_: "Joy is yelling about pie!") as writer:
            self.assertEqual(self.drain(live), 7)
        writer.assert_called_once()
        self.assertEqual(sum("[scripted]" in body["text"] for body in self.sent), 6)

    def test_public_only_pr_requires_explicit_public_evidence(self):
        repo = {"full_name": "demo/leftovers", "private": False}
        payload = {"number": 42, "state": "open", "draft": False, "changed_files": 2,
                   "head": {"repo": {**repo, "private": True}, "sha": "a" * 40},
                   "base": {"repo": repo, "sha": "b" * 40}, "labels": [{"name": "commit-issues-demo"}],
                   "user": {"login": "demouser", "type": "User"}}
        gh = GitHub("demo/leftovers", send=lambda *args, **kwargs: payload)
        with self.assertRaisesRegex(AppError, "public PR"):
            gh.target(42, public_only=True)
        payload["head"]["repo"]["private"] = False
        self.assertEqual(gh.target(42, public_only=True)["repo"], "demo/leftovers")

    def test_cli_gates_live_slack_and_disables_github_comments_by_default(self):
        with redirect_stderr(io.StringIO()) as output, patch("commit_issues.__main__.serve") as handler:
            self.assertEqual(main(["--db", str(self.db), "slack", "--pr", "42"]), 1)
            self.assertIn("--approve-slack-posting", output.getvalue())
            handler.assert_not_called()
        class FakeConnector(FakeGithub):
            def target(self, number, *, public_only=False):
                return super().target(number, public_only=True)

            def files(self, number):
                return FIXTURE_FILES

        with closing(Store(self.db)) as store:
            digest, _ = prepare(store, 42, FakeConnector(), "mock", None)
        with redirect_stderr(io.StringIO()) as output, patch("commit_issues.__main__.publish") as publish:
            self.assertEqual(main(["--db", str(self.db), "publish", "--approve-comments", digest]), 1)
            self.assertIn("--enable-github-comments", output.getvalue())
            publish.assert_not_called()
