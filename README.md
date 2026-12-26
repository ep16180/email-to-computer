# Email Agent — You Autonomous AI Agents over Gmail

Turn a Gmail mailbox into a remote control for a local coding agent —
[Qwen Code](https://github.com/QwenLM/qwen-code) or [OpenCode](https://opencode.ai):
email a request from an allowlisted address, and a daemon running the agent on your machine
handles it and replies **in the same email thread**. No web UI — email *is* the interface.

```
you@anywhere ──email──▶ daemon mailbox (Gmail)
                            │  daemon polls every Ns (Gmail API)
                            │  per-thread agent session, attachments included
                            │  live action log (event stream)
you@anywhere ◀──reply───────┘  in-thread, from the daemon mailbox
```

## Features

- **Pluggable agent backend** — `"agent": "qwen"` or `"agent": "opencode"` in `config.json`.
  Same mailbox, same threading, same replies; the daemon just shells out to whichever CLI
  you configure.
- **Persistent per-thread conversations** — each Gmail thread maps to one agent session
  (`sessions.json`). Reply in a thread → the agent remembers the conversation. New email →
  fresh session.
- **Attachments** — downloaded and passed to the agent (`--attachment` for qwen, `--file`
  for opencode; images work: the agent can see them).
- **Strict sender allowlist** — only configured addresses can command the agent; everything
  else is ignored.
- **Live action logging** — both backends stream events (qwen `stream-json`, opencode
  `run --format json`); every tool call and text output is logged in real time.
- **Live progress updates** — optionally email the action stream into the thread as it
  happens (`progress_updates`: `off` | `tools` | `all` | `live`). `tools`/`all` batch events
  into TUI-style **digest emails** (a "redrawn screen" per flush); `live` sends one plain
  email per event.
- **TUI-style emails** — replies are `multipart/alternative`: a monospace, box-drawn HTML
  layout (session header bar, tool-call panels, token/cost + tok/s footers) that renders the
  agent's Markdown as styled HTML, with a plain-text fallback, built to survive Gmail's
  sanitizer (inline styles, hard-wrapped art, dark-mode opt-out). See
  [Gmail-native UI](#gmail-native-ui).
- **Rich agent output** — the agent can enrich its reply email: ```` ```email-html ````
  fences render raw HTML through a strict allowlist **sanitizer** (inline styles, tables,
  colored callouts — scripts, forms, event handlers and `javascript:` URLs can never
  survive), and ```` ```email-image ```` fences attach validated workspace images (charts,
  screenshots; png/jpeg/gif/webp, size-capped, magic-byte verified) as inline CID
  attachments in `multipart/related`. Kill switch: `email_images`. See
  [Rich email output](#rich-email-output).
- **Live project preview** — the admin panel serves the agent workspace through a
  **CSP-sandboxed** `/preview` endpoint: open any HTML project live in the dashboard,
  isolated origin — no cookies, no panel API access, no top navigation. See
  [Admin panel](#admin-panel).
- **Gmail-native UI** — the daemon maintains an `Agent` label hierarchy (`Agent/Active`,
  `Agent/Waiting`, `Agent/Done`, `Agent/Error`) in its own mailbox, and every summary reply
  carries in-Gmail navigation buttons (`from:`-based searches + a prefilled "New task"
  compose link) that work in any mailbox. No external links, nothing installed.
- **Reply commands** — `/status`, `/sessions`, `/open <n>`, `/tail [n]`, `/stop`, `/help`
  are answered locally by the daemon (no agent run, no quota).
- **Email approval gates** — two independent modes:
  - `agent_approval_mode: "strict"` (qwen backend) — dangerous agent tools
    (Bash/Write/Edit by default) pause and email you an approval request; reply YES/NO in
    the thread to allow or block (also `/yes`, `/no`, `/stop`). The triggering message is
    badged `Agent/Waiting` while a gate is open. No reply before `approval_timeout` → the
    call is blocked (fail-closed). (`"confirm"` is accepted as an alias of `"strict"`.)
  - `terminal_approval_mode: "strict"` (any backend) — every `/terminal` shell command
    emails an approval request and waits for your YES before executing; NO or timeout
    (window `terminal_approval_timeout`) means the command is **not executed**.
- **Proper threading** — replies carry `In-Reply-To`/`References`/`threadId`, so chains stay
  coherent in any mail client.
- **Retry-safe replies** — if sending a reply fails, the answer is cached and re-sent on later
  polls without re-running the agent; after repeated failures the message is labeled
  `QwenSendFailed` instead of silently dropping the reply.
- **Service installers** — macOS launchd and Linux systemd via one script.
- **Model-agnostic** — anything either CLI supports (Gemini free tier, OpenRouter, local
  models, ...). The daemon just shells out to the binary.

## Requirements

- macOS or Linux (Windows: see [Other platforms](#other-platforms))
- Python 3.9+
- **One agent CLI** installed and authenticated (`qwen` on `PATH` — run `qwen` once
  interactively to configure auth and model; or `opencode` on `PATH` — see
  [Agent backends](#agent-backends))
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
| `agent` | `"qwen"` | `"qwen"` \| `"opencode"` — which CLI backend runs the agent. See [Agent backends](#agent-backends). |
| `agent_enabled` | `true` | `false` disables AI agent execution — normal messages get a notice instead of an agent run (reply commands still work locally; terminal shell commands are governed separately by `terminal_enabled`). |
| `terminal_enabled` | `true` | `false` disables terminal mode entirely — `/terminal enter` is refused and terminal commands never run, even for threads already in terminal mode. |
| `agent_cwd` | `~/email-agent-workspace` | Working directory for agent runs. |
| `permission_mode` | `bypass_permissions` | qwen permission mode for headless runs. See [Security](#security). |
| `qwen_bin` | `qwen` | Path/name of the qwen binary (resolved via `PATH`). |
| `qwen_timeout` | `900` | Seconds before a stuck agent run is killed (error is emailed back). Also the default for `opencode_timeout`. |
| `max_messages_per_pass` | `20` | Cap on messages processed per poll. |
| `max_send_attempts` | `3` | Reply-send tries before a message is labeled `QwenSendFailed`. |
| `model` | `null` | Optional qwen model override (`-m`). |
| `qwen_args` | `[]` | Extra CLI args appended to every qwen invocation. |
| `opencode_bin` | `opencode` | Path/name of the opencode binary (resolved via `PATH`). |
| `opencode_model` | `null` | Optional model override in `provider/model` form (e.g. `anthropic/claude-sonnet-4-5`). |
| `opencode_args` | `[]` | Extra CLI args appended to every `opencode run` invocation. |
| `opencode_timeout` | `null` | Seconds before a stuck opencode run is killed. Defaults to `qwen_timeout`. Note: the opencode *server-side* run can continue after the client is killed — only the CLI process is terminated. |
| `opencode_auto_approve` | `true` | Pass `--auto` to opencode: auto-approve permissions not explicitly denied. See [Security](#security). |
| `terminal_timeout` | `120` | Seconds a `/terminal`-mode command may run before the whole process group is killed. |
| `command_token` | `null` | Optional shared secret: when set, every email must contain it in the subject or body (the `From:` header alone is spoofable). Messages without it are ignored. |
| `log_file` | `null` | Optional additional log file (stderr is always logged). |
| `progress_updates` | `"off"` | `"off"` \| `"tools"` \| `"all"` \| `"live"` — `tools`/`all` email batched TUI-style digests during a run; `live` emails every event individually. |
| `progress_batch_events` | `5` | Digest flush threshold: buffered events. |
| `progress_flush_seconds` | `25` | Digest flush threshold: elapsed seconds since the last digest. |
| `ui_labels` | `true` | Maintain the `Agent` label hierarchy + status badges in Gmail. |
| `ui_daemon_address` | `null` | Address the "New task" button composes to; defaults to `from_address`. |
| `update_check` | `true` | Check the GitHub releases feed for newer versions (throttled, best-effort, offline-safe). |
| `update_check_hours` | `24` | Minimum hours between release checks. |
| `update_repo` | `"ep16180/email-to-computer"` | Repo whose latest GitHub release is the update source. |
| `auto_update` | `false` | Apply updates in place between poll passes (see [Versioning & updates](#versioning--updates)). |
| `signature_suffix` | `[]` | Trailing sign-off lines (e.g. `["Sincerely,", "Your Name"]`) stripped from the request when a `/command` line chains it — case-insensitive, `*emphasis*` ignored. Regular messages are untouched. Keep personal suffixes in `config.json` (gitignored). |
| `agent_approval_mode` | `"off"` | `"off"` \| `"confirm"` \| `"strict"` — gate `approval_tools` on an email reply (qwen backend only; `"confirm"` = `"strict"`). Legacy key `approval_mode` still works as an alias. |
| `terminal_approval_mode` | `"off"` | `"off"` \| `"strict"` — every `/terminal` command needs an email YES before it runs (any backend; fail-closed on timeout). `"confirm"` is accepted as an alias of `"strict"`. |
| `terminal_approval_timeout` | `600` | Seconds a terminal command waits for an approval reply before it is blocked. |
| `approval_tools` | `["Bash", "Write", "Edit"]` | Tool names gated when `agent_approval_mode` is `"confirm"`/`"strict"`. |
| `approval_timeout` | `600` | Seconds a gated tool call waits for a YES/NO reply before being blocked. Must be lower than `qwen_timeout`. |
| `email_images` | `true` | Attach ```` ```email-image ````-referenced workspace images to summary replies as inline CID attachments. `false` is the kill switch (references degrade to a note). |
| `preview_root` | `""` | Directory the admin panel's `/preview` endpoint serves (sandboxed). Defaults to `agent_cwd` — the agent workspace. |
| `panel_url` | `""` | Optional `http(s)` URL linked from summary email footers ("open panel") — the live view of the daemon. Validated: anything but `http://`/`https://` is rejected at startup. |

## Agent backends

The daemon is backend-agnostic: `loop.py` resolves `agent` from `config.json` to a backend
module in `agents/`, and `agents/dispatch.py` owns all the email machinery around it.

| | qwen | opencode |
|---|---|---|
| CLI invocation | `qwen -p --output-format stream-json` | `opencode run --format json` |
| Per-thread session | `--session-id` / `--resume` (UUID) | `--session ses_…` (created on first use) |
| Attachments | `--attachment` | `--file` |
| Model override | `model` (`-m`) | `opencode_model` (`--model provider/model`) |
| Timeout | `qwen_timeout` | `opencode_timeout` (falls back to `qwen_timeout`) |
| Permission handling | `permission_mode` + email approval gates | `opencode_auto_approve` (`--auto`) |
| Email approval gates | yes (`agent_approval_mode: "strict"`) | no — use opencode's own [permissions](https://opencode.ai/docs/permissions/) config |

**OpenCode setup**: install OpenCode and authenticate at least one provider
(`opencode auth login` or `/connect` in the TUI). Then set `"agent": "opencode"` in
`config.json`. Everything else — allowlist, threading, attachments, progress updates,
service install — works identically. Each email thread gets its own opencode session;
replies in a thread continue that session's conversation.

The reply body is the agent's final answer text: text output produced *after* the last tool
call (narration before a tool call is treated as process noise and dropped).

## Gmail-native UI

The whole UI lives inside Gmail — no external links, nothing installed on the client
machine (a browser with webmail is the entire client). Three layers:

**1. Label board.** With `ui_labels` enabled the daemon creates and maintains, **in its
own mailbox**:

| Label | Meaning |
|---|---|
| `Agent` | every agent conversation — click it in the sidebar = session list |
| `Agent/Active` | a run is in progress right now |
| `Agent/Waiting` | an approval gate is open — needs your input (unread count = badge) |
| `Agent/Done` / `Agent/Error` | the last run finished / failed |

Gmail labels are per-account, and replies land in the *sender's* mailbox — so if you read
agent mail somewhere other than the daemon's mailbox (the normal setup), labels there are
impossible for the daemon to set. Two options: the nav buttons below use `from:` searches
that work in any mailbox with zero setup, or once, in your own Gmail, create a filter
*from: the daemon address → apply label `Agent`* (plus `Agent/Active`, `Agent/Waiting`…)
to get the same sidebar board.

**2. TUI-style emails.** Final replies and progress digests are `multipart/alternative`:
the HTML part renders a monospace terminal-flavoured layout (session header bar, tool-call
panels with output tails, token/cost footer **and read/write tok/s averages**). The agent's
Markdown answers are rendered as styled HTML — headings, bold/italic, lists, inline code,
fenced code blocks, links — with every style inline; the plain part carries the raw
Markdown source in ASCII, so non-HTML clients degrade gracefully. Rendering follows
Gmail's official CSS constraints: critical styles are inlined (the clipped-message view
drops `<style>` blocks), box art is hard-wrapped at 72 columns (`<pre>` becomes `pre-wrap`),
and a `color-scheme: light only` meta tag keeps mobile dark-mode from inverting colors.

**3. In-Gmail buttons.** Every summary reply ends with navigation that stays inside Gmail
and works in *any* mailbox (the daemon's labels only exist in the daemon's own):
**Agent mail** (`from:<daemon>` search = your session list), **Approvals** (finds open
approval requests), and **New task** (opens Gmail's own composer prefilled for the daemon,
`ui_daemon_address`). All are `#search/`-fragment or compose URLs that never leave Gmail,
and the raw URLs are also rendered as visible text so navigation survives any Gmail
URL-scheme change.

### Reply commands

| Command | Effect |
|---|---|
| `/status` | this thread's run state (session, tools, tokens, last events) |
| `/sessions` | list agent sessions, most recent first |
| `/open <n>` | details for session #n from `/sessions` |
| `/tail [n]` | last n recorded events (default 10) |
| `/stop` | request stop of the current run (opencode backend) |
| `/opencode [n]` | list the opencode server's sessions (TUI + email), newest first |
| `/resume <n\|id> [-s]` | attach this thread to an existing opencode session; `-s` auto-summarizes it right after (confirmation + summary replies) |
| `/delete <n\|id>` | permanently delete an opencode session (and its child sessions); Gmail threads attached to it are detached |
| `/new` | detach this thread; next email starts a fresh session |
| `/agents [n]` (alias `/agent`) | list available agents (switchable primary modes + subagents, current marked); `/agents now` reports the current active agent, `/agents n` switches this thread's agent, `/agents default` resets |
| `/models [n]` (alias `/model`) | list all available models (current marked); `/models now` reports the current active model, `/models n` switches this thread's model, `/models default` resets |
| `/terminal [enter\|exit\|status] [-nc]` | terminal mode: every message in this thread runs **directly as a shell command** (no AI in the loop); `-nc` = bare interception (only `/terminal` + `/stop` stay commands) |
| `/help` | the command list |

Commands are answered locally — no agent run, no quota. The daemon processes one message at
a time, so a command sent during a run is answered after that run finishes; `/stop` during
an approval wait is handled immediately by the approvals manager (it counts as `NO`). While
a gate is open, `/yes`, `/no` and `/stop` count as decisions; other `/`-commands fall
through to the main loop.

**Chaining commands with a request.** Command lines come first, then your request below
them — both are processed in one email:

```
/resume 14

summarize what has been done in this session
```

attaches the thread to session #14, answers the resume confirmation, then runs the request
*in that session* — each command plus the agent's answer arrives as its own reply in the
thread. `"/resume 14 -s"` is shorthand for attaching *and* asking for a summary: it replies
with the confirmation and then an automatic "what has been done in this session" summary
(an explicit request below the command always takes precedence over `-s`). Several command
lines may be chained (`/opencode` + `/resume 3` + question works, because the listing is
cached before the resume reads it). Quoted text below your request
is ignored as usual, and a message with no non-command remainder behaves exactly like a
plain command.

**Mail-client footers on chained requests.** If your client appends a signature (or a legal
disclaimer) below the request, chained-command messages strip it automatically: a
standalone `--` line ends the request (RFC 3676 — everything after it is boilerplate), and
trailing sign-off lines listed in `signature_suffix` (config) are removed around it —
whether the signature sits above or below the `--`. If nothing but footer remains, the
request is empty (so `/resume 14 -s` + signature still auto-summarizes). Regular,
non-command emails are never touched. Edge case: a genuine request containing a standalone
`--` line would be truncated — keep such text in a non-command email.

**Resuming TUI sessions.** The opencode server's session store is global: sessions started
directly in the opencode TUI — from any directory — can be continued over email.
`/opencode` lists them (id, title, time, with a `← this thread` marker for whatever is
already attached); `/resume <n>` or `/resume ses_…` attaches this Gmail thread to one, and
every later email in the thread continues that conversation (`opencode run --session`).
`/delete <n>` or `/delete ses_…` permanently deletes one (and its child sessions) from the
opencode server, detaching any Gmail threads that pointed at it so their next email starts
fresh. Number targets use the same listing the user last saw, so a reorder between commands
cannot delete the wrong session. `/new` detaches back to a fresh session. Resumed runs use
the email workspace as working directory; the session's original project directory on disk
is unchanged. Resume/delete ids are validated against the live listing (an unknown id is
rejected — `--session` would silently create it). Requires the opencode backend.

**Agent and model switching.** `/agents` (alias `/agent`) lists the opencode server's available agents:
switchable primary modes (numbered — e.g. `build`, `plan`) with descriptions and the current
selection, plus visible subagents (informational — subagents run inside an agent, not as a
primary mode). `/models` (alias `/model`) lists every model from `opencode models` (numbered, current
marked). Both listings resolve and mark the **current active** value: the thread override if
set, otherwise opencode's default (`build` for agents; `opencode_model` from `config.json`,
else `opencode`'s own configured default model, read from `opencode debug config`).
`/agents now` and `/models now` report just the current active agent/model and whether it is
a thread override or the opencode default. `/agents <n>` and `/models <n>` switch **this
Gmail thread** to the nth item of the list the user last saw (the same snapshot binding as
`/resume`, re-validated against the live listing); `/agents default` / `/models default`
clear the override. Selections are
stored in the thread's `sessions.json` entry and passed to each run as `--agent` /
`--model` (the model override also beats `opencode_model` in config). They survive `/new`
and `/resume` in the same thread and are dropped when the thread mapping is deleted. Both
commands list only with the opencode backend.

**Terminal mode.** `/terminal` (or `/terminal enter`, `/terminal enter -yc`) switches the
thread to terminal mode: every subsequent message is executed **directly in the shell — no
AI in the loop** — and the reply is the raw output with the exit code. Two interception
flavors:
- **non-strict** (the default, also `/terminal enter -yc`): daemon commands (`/status`,
  `/help`, …) keep working; everything else goes to the shell.
- **bare** (`/terminal -nc`, `/terminal enter -nc`): only `/terminal` and `/stop` stay
  intercepted; every other line — `/commands` included — is shell input, so `/usr/bin/env`
  and friends work like in a real terminal.

`/terminal status` reports the current mode; `/terminal exit` returns to agent-assisted
mode. Chaining works as usual: `/terminal enter` + a command in one email enters *and* runs it —
under `terminal_approval_mode: "strict"` the command first waits for your YES, and with
`terminal_enabled: false` entering is refused. Every reply states the mode in its footer (`[agent mode]`, `[terminal mode]`,
`[terminal mode (bare)]`), and `/status` shows it too.

Details: each message gets a **fresh** `/bin/bash` shell in the agent workspace
(`agent_cwd`) — `cd` does not persist between messages; stdout+stderr are merged and
capped at 64 KB (head+tail kept, captured with bounded memory); commands are killed after
`terminal_timeout` seconds (default 120) — the whole process group. Background jobs that
inherit the output pipe keep the wait alive until they exit or the timeout kills the
group. A trailing signature
(`signature_suffix`) is stripped from terminal bodies; attachments are ignored in
terminal mode. Terminal mode works on either backend and survives `/new` in the thread
(it is dropped when the thread mapping is deleted, e.g. by `/delete`). With
`terminal_approval_mode: "strict"`, each command first emails an approval request and only
runs after your YES — NO or a timeout (`terminal_approval_timeout`) means it is **not
executed** (fail-closed).

Run state (`/status`, `/tail`, digests) is in-memory: rebuilt per run, lost on daemon
restart — the mailbox stays the source of truth.

## Versioning & updates

Every build carries a version: the `VERSION` file at the repo root (bumped in each release
commit), with `git describe --tags` as fallback. **Every reply footer is stamped with it**
(`v1.2.0 · tokens … /status …`), and `/status` shows it too.

When the daemon starts and on each poll pass (throttled to `update_check_hours`), it checks
the repo's **latest GitHub release** (drafts/prereleases excluded). If a newer version
exists, it:

1. **emails the allowlisted senders once** — "email-agent update available: vX.Y.Z" with
   manual and automatic update instructions;
2. **adds a reminder to every reply footer** (`⬆ update: vX.Y.Z (running vA.B.C)`) until
   the update lands;
3. **optionally updates itself** when `auto_update: true`: at the idle point between poll
   passes it verifies the working tree is clean (gitignored runtime state is fine), runs
   `git pull --ff-only`, reinstalls `requirements.txt`, and exits — the supervisor
   (launchd `KeepAlive` / systemd `Restart=always`, installed by
   `services/install-service.sh`) restarts it on the new code. Any guard failure (dirty
   tree, merge needed, pip error) leaves the daemon running with reminders instead.
   **`auto_update` requires the service install** — a tmux/foreground run would just exit.
    **Trust model**: the origin remote is the trust root — anyone who can push to the
    watched repo's default branch can execute code on the agent machine (dependencies are
    reinstalled from the pulled tree). Only enable `auto_update` on repos you control.

Release checklist: bump `VERSION` in the release commit, tag `vX.Y.Z`, publish the GitHub
release. The checks never raise into the poll loop and are skipped entirely with
`update_check: false`.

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

- The daemon shells out to your configured backend; **model and auth are whatever that CLI
  install is configured with**. For qwen: switch models via `/model` or set `model` in
  `config.json`. For opencode: `/models` in the TUI or `opencode auth login`, plus the
  optional `opencode_model` override in `config.json`.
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
- **Terminal mode is the allowlisted sender's shell.** `/terminal` turns the thread into a
  remote console: the sender can run any command your user account can, with no AI filter
  in between — the same trust level as the agent backends' `--auto` defaults, reachable
  without prompting the agent. Only `/terminal exit` (or a deleted thread mapping) ends it.
  With `terminal_approval_mode: "strict"` every command instead waits for an email YES
  first (fail-closed on timeout). Terminal output capture is bounded in memory
  (head+tail, 64 KB kept); a command can still detach children with `setsid`, which
  escape the timeout's process-group kill.
- **Optional shared secret against From-spoofing.** The allowlist trusts the `From:`
  header, which Gmail returns verbatim (and the poll query's `in:anywhere` includes
  Spam). Set `command_token` in `config.json` and every email must contain that secret
  in its subject or body — messages without it are ignored after a notice explaining
  what is missing (commands, agent prompts, terminal commands, and approval decisions
  alike). The token is removed from the message before it reaches the agent, terminal
  commands, or logs; put it in the **subject** for HTML-only emails (which have no
  readable body).
- **Write isolation is a deliberate choice.** With qwen's default `bypass_permissions` — or
  opencode's default `opencode_auto_approve: true` (`--auto`) — the agent can do anything
  your user account can; `agent_cwd` is a convention, **not a sandbox** (the daemon logs a
  startup warning when either is active). Options, in rough order of isolation:

  | Option | Isolation | Cost |
  |---|---|---|
  | `agent_approval_mode: "strict"` (qwen backend) | human-in-the-loop for gated tools | each gated tool call waits for an email YES/NO; blocked on timeout |
  | `terminal_approval_mode: "strict"` (any backend) | human-in-the-loop for shell commands | each terminal command waits for an email YES/NO; not executed on deny/timeout |
  | opencode `permissions` config | human-in-the-loop via opencode's own rules | headless runs can't answer prompts, so gated tools fail unless auto-approved |
  | `bypass_permissions` / `--auto` (defaults) | none beyond the user account | none; fully capable agent |
  | `permission_mode: "accept_edits"` (qwen) | auto-approves file edits, still asks for shell/etc. | in `-p` mode nothing can answer prompts, so tool-using tasks will stall/fail |
  | Daemon on a dedicated machine / VM / remote host | full OS boundary | the agent runs *there*, not on your main machine; point `qwen_bin`/`opencode_bin`/`agent_cwd` at it |
  | Container (Docker) around the whole daemon+agent setup | filesystem/process boundary | most setup work; mount only the workspace you want the agent to see |

  The daemon itself is tiny — for the last two options, install it where you want the agent
  to run, not where you keep your data.
- **Trusted roots are pinned at startup.** The workspace root (inline-image
  containment) and the panel's preview root are established as *directory fds* at
  process start — component-safe walk + inode verification — and every later open is
  anchored to that pinned inode (`dir_fd` + `O_NOFOLLOW` per path component). A directory
  swapped/renamed/replaced after startup cannot redirect image reads or preview serving;
  a missing or unpinnable root fails closed (images skipped, `/preview` disabled) until an
  explicit re-init or restart.
- **Agent-authored HTML is untrusted — everything passes the sanitizer.** The agent's reply
  is shaped by the prompt, the files it reads, and anything it fetched; a prompt-injected
  reply could carry phishing markup. Nothing agent-authored reaches an email without a
  rebuild through `core/sanitize.py` (allowlist tags/attributes, property-filtered inline
  styles, `http/https/mailto`+`cid:` URLs only, escape-before-insert, depth/size caps).
  Inline images must additionally pass workspace containment (no `..`, no absolute paths,
  no symlink escapes), an extension allowlist, size budgets, and a magic-byte check. The
  panel's `/preview` endpoint serves workspace files under a `Content-Security-Policy:
  sandbox allow-scripts` header (opaque origin: no cookies, no panel API access) and every
  mutating panel POST requires a per-session CSRF token (`X-CSRF-Token`).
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

## Admin panel

A local, read-mostly web dashboard for the daemon's state — config flags,
kill switches, approval modes, sessions, pending approvals, and a log tail.
Stdlib only (no dependencies): it reads `config.json` / `sessions.json` /
`approvals/` / the log directly and never touches Gmail or the agent.

```bash
python admin/panel.py                 # http://127.0.0.1:8760 (loopback)
python admin/panel.py --tailscale     # bind to this machine's Tailscale IP
python admin/panel.py --root <dir>    # serve a different install's data
python admin/panel.py --port 9000     # change the port
```

- **Password gate:** set `panel_password` in `config.json` (gitignored). The
  panel **refuses to start** without it, and every page/API call requires a
  session: sign-in at `/login` sets an HttpOnly, SameSite=Lax cookie (24 h,
  in-memory — restarting the panel signs everyone out). Failed sign-ins are
  throttled per IP (8 → 60 s cooldown). The password is redacted in the
  settings table like `command_token`. The daemon ignores the key (it logs a
  harmless "unknown config key" warning).
- **Never touches mail or the agent itself.** Its actions are limited to:
  writing whitelisted flags to `config.json` (0600, effective on the next
  daemon start); **starting / stopping / restarting the daemon** via launchd
  (or a detached `loop.py` when no service plist is installed); and applying
  a **git update** (`git pull --ff-only` + `pip install -r requirements.txt`,
  then restart to run the new code).
- **Secrets are redacted:** `command_token` is shown as a mask + length hint
  (`•••••••••• (N chars)`), never raw, in the API and the UI.
- **Tailnet-only binding:** `--tailscale` binds to the Tailscale IP so only
  your tailnet can reach it (WireGuard-encrypted); the LAN is not exposed.
  Daemon state is detected from the process list + launchd, so the panel
  works with the daemon stopped.
- **CSRF protection:** every session carries a CSRF token; all mutating POSTs
  (`/api/flags`, `/api/daemon/*`, `/api/update`) must echo it in an
  `X-CSRF-Token` header (the dashboard fetches it from `/api/csrf` on load).
- **Project preview:** the *Project preview* card serves the agent workspace
  (`preview_root`, else `agent_cwd`) through `/preview` — browse the directory
  listing or open a path directly in the built-in iframe. Every response carries
  `Content-Security-Policy: sandbox allow-scripts`: previewed HTML runs scripts
  in an isolated origin — no cookies, no panel API access (credentialed fetches
  fail), no top navigation, no form posts. Path containment is enforced after
  symlink resolution; the endpoint is read-only (no upload/write/delete).

The daemon-control and update buttons are confirm-guarded in the UI; the
underlying actions are dry-runnable (`run_daemon_action(..., dry_run=True)` /
`run_update(..., dry_run=True)`) for testing.

## Rich email output

The agent's reply email can carry more than Markdown. Two fences, both
sanitized/validated by the daemon before anything is sent:

- **```` ```email-html ````** — raw HTML for a rich section: tables, colored
  callouts, layout. The content is rebuilt through `core/sanitize.py`'s
  allowlist sanitizer: inline styles only (property allowlist, no `url()`),
  links `http/https/mailto` only, no scripts/forms/iframes/event handlers,
  everything escaped before insertion. An unsafe section degrades to a muted
  note, never to raw markup.
- **```` ```email-image ````** — one workspace-relative path per line, for
  images the agent created while working (a chart, a screenshot, a render).
  Each path passes workspace containment (no `..`, no absolute paths, no
  symlink escapes), an extension allowlist (png/jpeg/gif/webp), per-image
  (3 MB) and per-reply (12 MB, 8 images) budgets, and a magic-byte check —
  then it is attached as an inline CID image (`multipart/related`), referenced
  from the HTML as `cid:...`. Rejected references degrade to a note explaining
  why. `email_images: false` is the kill switch.

The agent is told about both fences in its prompt (see `build_prompt`). To
draw a chart, it can write a small script that outputs one of the supported
formats and reference the file. The plain-text part of every reply keeps the
raw fence source, so non-HTML clients lose nothing but styling.

## Project layout

```
email-agent/
├── loop.py            # thin orchestrator (poll → dispatch → reply)
├── core/              # generic email machinery — no agent knowledge
│   ├── config.py      #   config.json loading, runtime paths, constants
│   ├── auth.py        #   one-time OAuth bootstrap → token.json
│   ├── gmail.py       #   Gmail API: labels, fetch, in-thread send (plain+HTML+CID images), marking
│   ├── parse.py       #   MIME parsing: body, attachments, quote stripping, commands
│   ├── sanitize.py    #   allowlist HTML sanitizer + image validation helpers
│   ├── runstate.py    #   in-memory per-thread run state (events, tools, tokens)
│   ├── sessions.py    #   thread→session persistence (atomic writes, metadata)
│   └── pending.py     #   generated-but-undelivered replies (retry store)
├── agents/            # agent-facing layer — one module per capability
│   ├── dispatch.py    #   backend-agnostic message handling (allowlist, sessions, replies)
│   ├── qwen.py        #   qwen backend: headless qwen runs
│   ├── opencode.py    #   opencode backend: headless opencode run invocations
│   ├── tui.py         #   TUI-style email renderers (plain + Gmail-safe HTML)
│   ├── md.py          #   Markdown → Gmail-safe HTML (+ email-html/email-image fences)
│   ├── ui.py          #   Gmail-native UI: label board, in-Gmail navigation buttons
│   ├── progress.py    #   batched progress digests during runs
│   ├── commands.py    #   reply commands (/status /sessions /open /tail /stop /help)
│   ├── approval_gate.py  # PreToolUse hook: writes a request, waits for a decision
│   └── approvals.py   #   bridges approval requests/decisions to the email thread
├── admin/             # local admin dashboard: panel.py + index.html + login.html + browser.svg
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
`loop.py`. New agent CLIs are new backend modules in `agents/` exposing
`new_session_id()` + `run_agent()` (see `agents/dispatch.py`). Backend modules
never touch Gmail internals or another backend's code.

Runtime artifacts (all gitignored): `credentials.json`, `token.json`, `config.json`,
`sessions.json` (thread→session map), `send_pending.json` (undelivered replies awaiting
retry), `agent.log`, `attachments/`.

## Disclaimer

This method allows your agent to autonomously control your computer, and enables all bash/read/write/mcp commands your agent may request, automatically.
This may lead to undesirable results, including the loss of personal files.
Please be careful using this product, and make sure to sandbox your agent!

## License

MIT — see [LICENSE](LICENSE).
