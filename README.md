# Commit Issues

One pull request changed `None` to `[]`. Five emotions took it personally.

Commit Issues is an interactive Slack comedy bot built for Fly.io Hacksgiving 2026. Joy, Anger, Sadness, Fear, and Disgust have their own voices, remember the argument, and can carry a grudge into another episode. A real diff gives them something to fight about. You can ask a character a question, pause the thread, and decide when the argument continues.

[Live demo transcript](docs/live-demo.md) · [The pull request that started it](https://github.com/friendly-neighborhood-coding-man/commit-issues-demo/pull/1)

## Try it offline

Requires Python 3.10 or newer. Run these from the source directory. The fixture uses scripted dialogue and needs neither an account nor an API key.

```sh
python -m pip install -r requirements.txt
python -B -m commit_issues preview --fixture --model mock --html .commit-issues/preview.html
python -B -m unittest discover -s tests -v
```

Open `.commit-issues/preview.html` to see the offline version. The live demo transcript linked above contains the actual model replies.

## The cast and the rules

| Emotion | Character |
| --- | --- |
| Joy | Confetti Jenkins |
| Anger | Bracket Union |
| Sadness | The Deprecation Widow |
| Fear | Siren on Probation |
| Disgust | The Lint Sommelier |

Each episode starts with seven turns. A reply from the authorized user can add up to three more. The five Markdown prompts give the characters consistent voices. SQLite keeps the thread, delivery receipts, pause state, recent turns, and material for callbacks. The `On the diff` line comes from a bounded observation in the PR. The lines above it are a comedy performance.

Use Slack’s **Reply in thread** with a real bot mention:

- `@Commit Issues Joy: Why does returning an empty list matter?` addresses Joy.
- `@Commit Issues intention: I wanted the empty case to be iterable.` adds operator context.
- `@Commit Issues stop` pauses generation and delivery. A question received during the pause queues zero turns.
- `@Commit Issues resume` clears the pause. Send a fresh question to start a new exchange. A generation or delivery already in flight cannot be recalled.

## How the live demo runs

One Fly.io Sprite runs the Python process. A Fly Custom API Connector reads a designated public GitHub PR and its files using a fine-grained credential with read-only Pull requests access. A second Fly Custom API Connector sends messages through one Slack bot. The demo used Qwen 3.8 27B on Groq in non-thinking mode, with one attempt per turn, a short context, and a 512-token completion ceiling. Slack identifies each reply as `[model]` or `[scripted]`.

For a separate deployment, configure the two connectors, then install a Slack app with `chat:write` and `app_mentions:read` and invite it into the demo channel. Subscribe to `app_mention` at the Sprite’s HTTPS `/slack/events` path. Use a same-repo, open public PR with the `commit-issues-demo` label. Scope each connector to the Sprite and the intended paths. The Slack connector needs `/api/auth.test` and `/api/chat.postMessage`. The GitHub connector needs the exact PR path and the same path ending in `/files`.

Set `COMMIT_ISSUES_REPO`, `COMMIT_ISSUES_GITHUB_GATEWAY`, `COMMIT_ISSUES_SLACK_GATEWAY`, `SLACK_TEAM_ID`, `SLACK_APP_ID`, `SLACK_BOT_USER_ID`, `SLACK_CHANNEL_ID`, and `SLACK_USER_ID` for the deployment. Supply `SLACK_SIGNING_SECRET` and `GROQ_API_KEY` through your runtime’s secure environment. Keep the database on the Sprite’s persistent filesystem. Run a challenge-only listener for Slack’s URL verification:

```sh
python -B -m commit_issues --db "$COMMIT_ISSUES_DB" slack --bind 0.0.0.0 --port 8080
```

After operator approval for model use and Slack posting, stop the challenge listener and launch the debate with the approved PR number:

```sh
python -B -m commit_issues --db "$COMMIT_ISSUES_DB" slack --bind 0.0.0.0 --port 8080 \
  --pr 1 --model qwen/qwen3.8-27b --approve-paid-model --approve-slack-posting
```

Set `COMMIT_ISSUES_DB` to the absolute path of the persistent SQLite database before running either command. The launcher used for Hacksgiving additionally lowered the inference budget to ten attempts for the approved demo. [Fly Sprites Connectors](https://docs.fly.io/sprites/concepts/connectors.md) · [Slack Events API](https://docs.slack.dev/apis/events-api/using-http-request-urls/) · [Groq model card](https://console.groq.com/docs/model/qwen/qwen3.8-27b)
