# Email Agent — Qwen Code over Gmail

Turn a Gmail mailbox into a remote control for [Qwen Code](https://github.com/QwenLM/qwen-code):
email a request from an allowlisted address, and a daemon running Qwen Code on your machine
handles it and replies **in the same email thread**. No web UI — email *is* the interface.

```
you@anywhere ──email──▶ daemon mailbox (Gmail)
                            │  daemon polls every Ns (Gmail API)
                            │  per-thread qwen session, attachments included
                            │  live action log (stream-json)
you@anywhere ◀──reply───────┘  in-thread, from the daemon mailbox
```

## Features

- **Persistent per-thread conversations** — each Gmail thread maps to one qwen session
  (`sessions.json`). Reply in a thread → the agent remembers the conversation. New email →
  fresh session.
- **Attachments** — downloaded and passed to qwen with `--attachment` (images work: the agent
  can see them).
- **Strict sender allowlist** — only configured addresses can command the agent; everything
  else is ignored.
- **Live action logging** — qwen runs with `--output-format stream-json`; every tool call and
  text output streams to the log in real time (reasoning/thoughts are not logged).
- **Live progress updates** — optionally email the action stream into the thread as it
  happens (`progress_updates`: `off` | `tools` | `all`).
- **Email approval gates** — with `approval_mode: "confirm"`, dangerous tools (Bash/Write/Edit
  by default) pause and email you an approval request; reply YES/NO in the thread to allow or
  block. No reply before `approval_timeout` → the call is blocked (fail-closed).
- **Proper threading** — replies carry `In-Reply-To`/`References`/`threadId`, so chains stay
  coherent in any mail client.
- **Retry-safe replies** — if sending a reply fails, the answer is cached and re-sent on later
  polls without re-running the agent; after repeated failures the message is labeled
  `QwenSendFailed` instead of silently dropping the reply.
- **Service installers** — macOS launchd and Linux systemd via one script.
- **Model-agnostic** — anything Qwen Code supports (Gemini free tier, OpenRouter, local
  models, ...). The daemon just shells out to `qwen`.

## Requirements

- macOS or Linux (Windows: see [Other platforms](#other-platforms))
- Python 3.9+
- **Qwen Code CLI** installed and authenticated (`qwen` on `PATH`; run `qwen` once
  interactively to configure auth and model)
- A Google account for the **daemon mailbox** (the address the agent sends from) and any
  Google Cloud project (free)

## Setup

### 1. Google Cloud (one-time, ~5 minutes)

1. Create/select a project at <https://console.cloud.google.com>.
2. **APIs & Services → Library** → enable **Gmail API**.
3. **OAuth consent screen** (under *Google Auth Platform*):
   - App name: anything (e.g. `EmailAgent`); names containing "Google"/"Gmail" are rejected.
   - **Data Access → scopes**: add `.../auth/gmail.modify`.
   - **Audience**: keep *Testing*; add the **daemon mailbox** as a test user.
4. **Credentials → Create Credentials → OAuth client ID** → type **Desktop app** →
   download the JSON and save it in this directory as **`credentials.json`**.

> Testing mode is fine for personal use. The refresh token expires every 7 days *if the
> daemon has been dead that long* — while it runs, it renews automatically. Click
> "Publish app" to remove the expiry entirely (no review needed for this scope with your
> account as the only user).

### 2. Install

```sh
./setup.sh
```

Creates `.venv`, installs dependencies, and scaffolds `config.json`.
Manual alternative:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.json config.json
```

### 3. Configure

Edit **`config.json`** (gitignored; `config.example.json` is the template):

| Key | Default | Meaning |
|---|---|---|
| `allowed_senders` | `[]` **required** | Addresses allowed to command the agent. Empty → daemon refuses to start. This is the security gate. |
| `from_address` | `null` | Optional explicit `From:` header. Leave `null` and Gmail uses the authenticated mailbox. |
| `poll_seconds` | `10` | Poll interval. Even 5s is negligible against Gmail API quota (see below). |
| `agent_cwd` | `~/email-agent-workspace` | Working directory for agent runs. |
| `permission_mode` | `bypass_permissions` | qwen permission mode for headless runs. See [Security](#security). |
| `qwen_bin` | `qwen` | Path/name of the qwen binary (resolved via `PATH`). |
| `qwen_timeout` | `900` | Seconds before a stuck agent run is killed (error is emailed back). |
| `max_messages_per_pass` | `20` | Cap on messages processed per poll. |
| `max_send_attempts` | `3` | Reply-send tries before a message is labeled `QwenSendFailed`. |
| `model` | `null` | Optional qwen model override (`-m`). |
| `qwen_args` | `[]` | Extra CLI args appended to every qwen invocation. |
| `log_file` | `null` | Optional additional log file (stderr is always logged). |
| `progress_updates` | `"off"` | `"off"` \| `"tools"` \| `"all"` — email live run updates into the thread. |
| `approval_mode` | `"off"` | `"off"` \| `"confirm"` — gate `approval_tools` on an email reply. |
| `approval_tools` | `["Bash", "Write", "Edit"]` | Tool names gated when `approval_mode` is `"confirm"`. |
| `approval_timeout` | `600` | Seconds a gated tool call waits for a YES/NO reply before being blocked. Must be lower than `qwen_timeout`. |

### 4. Authenticate

```sh
.venv/bin/python core/auth.py
```

A browser opens — sign in as the **daemon mailbox** (not your everyday sender address) and
approve. The token is cached in `token.json` (gitignored, chmod 600).

### 5. Test

```sh
.venv/bin/python loop.py --once    # single poll pass
```

Email something simple from an allowlisted address (e.g. *"What is 17 * 23?"*). Within one
poll interval you should get a reply in-thread. Then run the daemon:

```sh
.venv/bin/python loop.py           # foreground
# or, to watch it live:
tmux new-session -d -s email-agent '.venv/bin/python loop.py 2>&1 | tee -a agent.log'
tmux attach -t email-agent         # Ctrl-b d to detach
```

### 6. Run as a service (optional)

```sh
./services/install-service.sh              # install (launchd on macOS, systemd user unit on Linux)
./services/install-service.sh uninstall    # remove
```

The script generates the unit file with your absolute paths baked in, starts it, and points
logs at `agent.log`. Both platforms restart the daemon on crash (`KeepAlive` with a 10s
throttle on launchd, `Restart=always` with a 5s delay under systemd) and start it at login,
so it survives reboots.

**Double-poll guard:** if a manually started `loop.py` (terminal, tmux, screen) is already
running, the installer **refuses to proceed** — two daemons would poll the same mailbox and
send duplicate replies. Stop the manual instance first (e.g.
`tmux kill-session -t email-agent`), or re-run with `FORCE=1` if you know what you are doing.

On Linux headless servers, user services survive logout if lingering is enabled:
`sudo loginctl enable-linger $USER`.

## Models & rate limits

- The daemon shells out to `qwen`; **model and auth are whatever your qwen install is
  configured with**. Switch models via qwen's `/model` command or set `model` in
  `config.json`.
- **AI quota**: only agent runs consume model requests — polling consumes *zero* AI quota.
  On free tiers this is the binding constraint (e.g. Gemini free tier has been measured at
  roughly ~20 requests/day for main Flash models and ~500/day for Flash-Lite-class models as
  of late 2026; Google no longer publishes exact figures). Each email costs one agent run,
  which may involve several internal model calls if the agent uses tools.
- **Gmail API quota**: negligible. Since the May 2026 quota update, limits are unit-based
  (6,000 units/min per user per project); `messages.list` costs 5 units, so even 1-second
  polling (300 units/min) uses ~5% of the cap. There is no daily cap on REST usage for
  Standard Tier.
- Gmail **Testing-mode tokens** renew automatically while the daemon runs. If it has been
  stopped >7 days, just re-run `core/auth.py`.

## Security

- **The allowlist is the only gate.** Anyone you list in `allowed_senders` can make your
  machine run an agent. List only yourself.
- **Write isolation is a deliberate choice, made via `permission_mode`.** With the default
  `bypass_permissions`, the agent can do anything your user account can — `agent_cwd` is a
  convention, **not a sandbox** (the daemon logs a startup warning when this mode is active).
  Options, in rough order of isolation:

  | Option | Isolation | Cost |
  |---|---|---|
  | `approval_mode: "confirm"` (with any permission mode) | human-in-the-loop for gated tools | each gated tool call waits for an email YES/NO; blocked on timeout |
  | `bypass_permissions` (default) | none beyond the user account | none; fully capable agent |
  | `permission_mode: "accept_edits"` | auto-approves file edits, still asks for shell/etc. | in `-p` mode nothing can answer prompts, so tool-using tasks will stall/fail |
  | Daemon on a dedicated machine / VM / remote host | full OS boundary | the agent runs *there*, not on your main machine; point `qwen_bin`/`agent_cwd` at it |
  | Container (Docker) around the whole daemon+agent setup | filesystem/process boundary | most setup work; mount only the workspace you want the agent to see |

  The daemon itself is tiny — for the last two options, install it where you want the agent
  to run, not where you keep your data.
- Never commit `credentials.json`, `token.json`, or `config.json` — all gitignored.
- Errors are emailed back to the sender, so a broken run never fails silently.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `403: access_denied` at auth | Add the signing-in account as a **test user**; confirm the `gmail.modify` scope is under Data Access; make sure the browser is signed in as the *daemon* mailbox (incognito helps). |
| App name rejected in Console | Avoid "Google"/"Gmail"/trademarks, URLs, and heavy punctuation. |
| Email never picked up | Check the daemon's **spam folder** behavior is handled (`in:anywhere` is used); verify the sender is in `allowed_senders`; check `agent.log`. The `QwenProcessed` label marks handled mail — remove it from a message to reprocess it. |
| No reply arrived | If sending failed repeatedly the message carries a `QwenSendFailed` label and the answer is in the log. Remove the label to force a fresh retry; failed replies are cached in `send_pending.json` and re-sent automatically (up to `max_send_attempts`). |
| Two instances / duplicate replies | Stop manual runs before installing the service (`tmux kill-session -t email-agent`); the installer refuses to install while a `loop.py` is running unless `FORCE=1`. |
| Agent answer unrelated to my email | The message was processed in an old thread's session (Gmail groups by subject too). Use a **fresh subject** for a fresh conversation, or delete that thread's entry in `sessions.json`. |
| Reply contains process narration | Prompt hygiene handles most cases; if a model still rambles, try a different `model` or add instructions in `qwen_args`. |
| Daemon dead >7 days → auth errors | Re-run `core/auth.py`. |
| `403 userRateLimitExceeded` | Rare at these rates; the daemon logs and retries on the next pass. |

## Other platforms

- **Windows**: the Python daemon itself is portable, but the service installers are
  macOS/Linux only. Run `loop.py` in a terminal or Task Scheduler; `qwen` subprocess
  invocation on Windows is untested (may require `shell=True` tweaks).
- **Headless servers**: everything works over SSH; run the daemon in tmux or via the systemd
  path. `core/auth.py` needs a browser once — use its printed URL on any machine, or run it on
  your desktop and copy `token.json` + `credentials.json` to the server.

## Project layout

```
email-agent/
├── loop.py            # thin orchestrator (poll → dispatch → reply)
├── core/              # generic email machinery — no agent knowledge
│   ├── config.py      #   config.json loading, runtime paths, constants
│   ├── auth.py        #   one-time OAuth bootstrap → token.json
│   ├── gmail.py       #   Gmail API: labels, fetch, in-thread send, marking
│   ├── parse.py       #   MIME parsing: body, attachments, quote stripping
│   ├── sessions.py    #   thread→session persistence (atomic writes)
│   └── pending.py     #   generated-but-undelivered replies (retry store)
├── agents/            # agent-facing layer — one module per capability
│   ├── qwen.py        #   prompt building, headless qwen runs, message handling
│   ├── approval_gate.py  # PreToolUse hook: writes a request, waits for a decision
│   └── approvals.py   #   bridges approval requests/decisions to the email thread
├── tests/
│   └── test_email_agent.py   # offline test suite (no network, no mailbox)
├── setup.sh           # venv + deps + config scaffold
├── services/
│   └── install-service.sh   # launchd / systemd install & uninstall
├── config.example.json      # template → copy to config.json (gitignored)
├── requirements.txt
└── LICENSE (MIT)
```

New features (file access, notes, media, …) are new modules in `agents/`:
they import `core` for parsing/sessions/sending and get routing from
`loop.py`. They never touch Gmail internals or another agent's code.

Runtime artifacts (all gitignored): `credentials.json`, `token.json`, `config.json`,
`sessions.json` (thread→session map), `send_pending.json` (undelivered replies awaiting
retry), `agent.log`, `attachments/`.

## Disclaimer

This method allows your agent to autonomously control your computer, and enables all bash/read/write/mcp commands your agent may request, automatically.
This may lead to undesirable results, including the loss of personal files.
Please be careful using this product, and make sure to sandbox your agent!

## License

MIT — see [LICENSE](LICENSE).
