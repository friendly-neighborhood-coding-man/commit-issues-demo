"""One Slack bot, signed thread events, and a worker for the staged PR."""

import hmac
import json
import re
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .debate import CAST, ORDER, make_turns, observe, safe_line
from .github import AppError, request_json
from .groq import GroqWriter
from .slack_state import SlackState

EVENT_PATH = "/slack/events"
MAX_EVENT_BYTES = 16_384
REPLY_LIMIT = 3
POST_INTERVAL = 1.2
TS = r"[0-9]{1,12}\.[0-9]{6}"


@dataclass(frozen=True)
class SlackScope:
    team: str
    channel: str
    user: str
    app: str
    bot: str

    @classmethod
    def from_env(cls, env):
        specs = (("TEAM_ID", "T"), ("CHANNEL_ID", "[CG]"), ("USER_ID", "[UW]"),
                 ("APP_ID", "A"), ("BOT_USER_ID", "[UW]"))
        values = []
        for name, prefix in specs:
            value = env.get(f"SLACK_{name}", "")
            if not re.fullmatch(prefix + r"[A-Z0-9]{2,31}", value):
                raise AppError(f"Set SLACK_{name} for the designated demo.")
            values.append(value)
        scope = cls(*values)
        if scope.user == scope.bot:
            raise AppError("Slack's authorized user must be different from the bot.")
        return scope


class SlackConnector:
    def __init__(self, gateway, scope, send=request_json):
        # A custom Fly Connector can hold the token of the same app that signs events.
        if not re.fullmatch(r"https://api\.sprites\.dev/v1/gateway/custom_api/[A-Za-z0-9_-]{1,128}/?", gateway):
            raise AppError("Set the Fly Custom API Connector URL for the approved Slack app.")
        self.gateway = gateway.rstrip("/")
        self.scope = scope
        self.send = send

    def call(self, method, body):
        response = self.send("POST", f"{self.gateway}/api/{method}", body=body,
                             headers={"Content-Type": "application/json", "User-Agent": "commit-issues-v0"},
                             max_bytes=32_000)
        if not isinstance(response, dict) or response.get("ok") is not True:
            raise AppError(f"Slack did not confirm {method} through the Connector.")
        return response

    def verify(self):
        auth = self.call("auth.test", {})
        if (auth.get("team_id"), auth.get("user_id")) != (self.scope.team, self.scope.bot) or not auth.get("bot_id"):
            raise AppError("The Slack Connector is authenticated as a different workspace or bot.")

    def post(self, text, thread=None):
        body = {"channel": self.scope.channel, "text": text, "mrkdwn": False, "parse": "none",
                "unfurl_links": False, "unfurl_media": False, "link_names": False}
        if thread is not None:
            body.update(thread_ts=thread, reply_broadcast=False)
        result = self.call("chat.postMessage", body)
        receipt = result.get("ts")
        if result.get("channel") != self.scope.channel or not isinstance(receipt, str) or not re.fullmatch(TS, receipt):
            raise AppError("Slack did not return a valid receipt for the designated channel.")
        return receipt


def event_response(raw, timestamp, signature, secret, scope, state, *, now=None):
    """Authenticate the exact body before inspecting or acknowledging a Slack event."""
    now = time.time() if now is None else now
    if (len(raw) > MAX_EVENT_BYTES or not re.fullmatch(r"[0-9]{1,12}", timestamp)
            or abs(now - int(timestamp)) > 300 or not re.fullmatch(r"v0=[a-f0-9]{64}", signature)):
        return 401, {}
    expected = "v0=" + hmac.digest(secret.encode(), b"v0:" + timestamp.encode() + b":" + raw, "sha256").hex()
    if not hmac.compare_digest(expected, signature):
        return 401, {}
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return 400, {}
    if not isinstance(body, dict):
        return 400, {}
    if body.get("type") == "url_verification":
        challenge = body.get("challenge")
        if not isinstance(challenge, str) or not 1 <= len(challenge) <= 256:
            return 400, {}
        return 200, {"challenge": challenge}
    if state is not None and body.get("type") == "event_callback":
        accept_mention(body, scope, state, secret)
    return 200, {}


def accept_mention(body, scope, state, secret):
    event, event_id = body.get("event"), body.get("event_id")
    if (body.get("team_id") != scope.team or body.get("api_app_id") != scope.app
            or body.get("is_ext_shared_channel") is True
            or not isinstance(event_id, str) or not re.fullmatch(r"Ev[A-Za-z0-9]{1,80}", event_id)
            or not isinstance(event, dict) or event.get("type") != "app_mention"
            or event.get("channel") != scope.channel or event.get("user") != scope.user
            or event.get("bot_id") or event.get("bot_profile") or event.get("app_id") or event.get("subtype")):
        return
    root, stamp, text = event.get("thread_ts"), event.get("ts"), event.get("text")
    if not all(isinstance(value, str) and re.fullmatch(TS, value) for value in (root, stamp)):
        return
    marker = f"<@{scope.bot}>"
    if not isinstance(text, str) or marker not in text:
        return
    text = text.replace(marker, "", 1).strip()
    command = text.lower() if text.lower() in ("stop", "resume") else None
    personas = tuple(CAST)
    match = re.match(r"^(joy|anger|sadness|fear|disgust|intent|intention):\s*", text, re.I)
    addressed, note = "", text
    if match:
        addressed, note = match[1].capitalize(), text[match.end():]
    if note and (len(note) > 160 or (secret and secret in note) or safe_line("Human note: " + note) is None):
        return
    kind = "intention" if addressed in ("Intent", "Intention") else "question"
    note = {"kind": kind, "text": note} if note else {"kind": "join", "text": "The human joined the argument."}
    start = personas.index(addressed) if addressed in personas else 0
    speakers = (personas[start:] + personas[:start])[:REPLY_LIMIT]
    state.event(root, event_id, int(stamp.replace(".", "")), command, note, speakers)


class SlackDebate:
    def __init__(self, state, slack, github, target, facts, memories, model, key, *, pause=time.sleep):
        self.state, self.slack, self.github = state, slack, github
        self.target, self.facts, self.memories = target, facts, memories
        self.model, self.key, self.pause = model, key, pause

    def verify_revision(self):
        if self.github.target(self.target["number"], public_only=True) != self.target:
            raise AppError("The public PR revision changed. Slack discussion stopped.")

    def begin(self, scope):
        self.slack.verify()
        self.verify_revision()
        root = self.state.begin({"target": self.target, "slack": vars(scope), "model": self.model})
        if root is None:
            repo, number = self.target["repo"], self.target["number"]
            root = self.slack.post(f"Commit Issues · {repo} #{number}\nhttps://github.com/{repo}/pull/{number}\n"
                                   "Reply in this thread and mention the bot. Try Joy: …, intention: …, stop, or resume.")
            self.state.open_thread(root)

    def step(self):
        item = self.state.next_turn()
        if item is None:
            return False
        if item["status"] == "building":
            try:
                self.verify_revision()
            except AppError:
                self.state.release_build(item)
                raise
            if not self.state.active():
                self.state.release_build(item)
                return False
            writer = None
            if self.model != "mock":
                allowed = self.state.model_allowed(item)
                if not self.state.active():
                    self.state.release_build(item)
                    return False
                # One attempt at a time lets stop take effect between calls, including on HTTP 429.
                writer = GroqWriter(self.model, self.key, smoke=True) if allowed else lambda prompt, context: None
            turn, = make_turns(self.facts, self.memories, writer, speakers=(item["emotion"],),
                               history=item["history"], start=item["slot"], human_note=item["note"])
            self.state.ready(item, turn)
        else:
            turn = json.loads(item["payload"])
        self.pause(POST_INTERVAL)
        if not self.state.active():
            return False
        self.verify_revision()
        if not self.state.claim_send(item):
            return False
        if not self.state.active():
            self.state.release_send(item)
            return False
        name, emoji = CAST[turn["emotion"]]
        label = "model" if turn["source"] == "model" else "scripted"
        text = f"{emoji} {turn['emotion']} · {name} [{label}]\n{turn['line']}\nOn the diff · {turn['fact']}"
        self.state.sent(item, self.slack.post(text, item["root"]))
        return True


def serve(database, scope, secret, bind, port, *, github=None, number=None, gateway="", model="mock", key=None, memories=None):
    if not secret.strip():
        raise AppError("Set SLACK_SIGNING_SECRET for the approved Slack app.")
    stop = threading.Event()
    state, debate = None, None
    if github is not None:
        target = github.target(number, public_only=True)
        facts = observe(github.files(number), target["changed_files"])
        if github.target(number, public_only=True) != target:
            raise AppError("The public PR changed while collecting evidence.")
        state = SlackState(database, f"{target['repo']}#{number}")
        debate = SlackDebate(state, SlackConnector(gateway, scope), github, target, facts,
                             memories(target) if memories else {}, model, key)

    class Handler(BaseHTTPRequestHandler):
        timeout = 2

        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != EVENT_PATH:
                self.send_error(404)
                return
            length = self.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,5}", length) or not 0 < int(length) <= MAX_EVENT_BYTES:
                self.send_error(413)
                return
            self.connection.settimeout(2)
            try:
                status, response = event_response(self.rfile.read(int(length)),
                    self.headers.get("X-Slack-Request-Timestamp", ""), self.headers.get("X-Slack-Signature", ""),
                    secret, scope, state)
            except (OSError, sqlite3.Error):
                self.send_error(503)
                return
            payload = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    def worker():
        try:
            while not stop.is_set():
                if not debate.step():
                    stop.wait(0.25)
        except (AppError, sqlite3.Error):
            print("Slack debate halted. Inspect the selected PR, Connector and SQLite receipts before restarting.",
                  file=sys.stderr, flush=True)

    with ThreadingHTTPServer((bind, port), Handler) as server:
        if debate is not None:
            debate.begin(scope)
            threading.Thread(target=worker, daemon=True).start()
        print("Slack Events listener ready.", flush=True)
        try:
            server.serve_forever()
        finally:
            stop.set()
