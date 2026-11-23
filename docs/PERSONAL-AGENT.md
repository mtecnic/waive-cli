# Waive as a personal agent: the plan

Status: **draft for discussion**, 2026-11-23, branch `claude/epic-cannon-0i5awm`.

This plan turns waive-cli into the backend of a personal agent. People reach it from a desktop app
and from Discord. It is connected to their mail and calendar, and it does scheduled work for them.

It rests on two things, both done on 2026-11-23:

- **A read of this repository.**
- **Four research passes:** what users of OpenClaw, Hermes Agent and similar agents actually use;
  integrations and OAuth; Discord; and packaging.

The research read GitHub directly and most other sites through search summaries, because the session's
network policy blocked many pages. Re-check any figure before quoting it publicly. Figures marked
*unverified* could not be confirmed. Sources are at the end.

## 1. The product

Waive is a personal agent that runs on your own machine. It uses the models you choose: a server on your
desk or LAN, or an API key. It:

- reads your mail and calendar;
- briefs you every morning;
- researches things and watches what you ask it to watch;
- remembers what matters;
- does real work in files and code.

You talk to it in the desktop app, or from your phone through Discord. It never does anything it can't
undo without asking first, and it asks on whichever device you have in hand.

**What we compete on.** People leave OpenClaw and Hermes for the reasons in §3. This repository's habits
answer most of them:

- **It keeps working.** Breaking releases are the top complaint. Hermetic tests, the invariants and
  migrations with backups are part of the product here, not internal hygiene.
- **It is safe to leave running.** The harness enforces the guardrails, so the prompt doesn't have to.
  Drafts come before sends, archiving replaces deleting, and approvals reach your phone.
- **It is cheap to run.** Local models are first-class, LAN discovery finds them, a cheap role handles
  background work, and spend is visible.
- **It is yours.** Nothing listens beyond loopback, nothing leaves the machine unasked, and there is no
  telemetry unless you turn it on.

## 2. What people actually use

| # | Use | Evidence | What we ship |
|---|---|---|---|
| 1 | **Scheduled briefings and digests** | Setting aside channel names, "cron" is the commonest feature word in issue titles: OpenClaw 2,816, Hermes 1,508. OpenAI retired Pulse (June 2026) and pointed users to scheduled tasks for their daily brief | A morning brief in onboarding. Automations as a screen of their own |
| 2 | **Memory that persists and improves** | 4 of ClawHub's top 10 skills; self-improving-agent alone has 493K downloads. "memory" is the second commonest word. Hermes' most-commented issue is about memory | `memory`, `waive memory distill` and skill proposals already exist. Surface them as "what I learned: keep it?" |
| 3 | **Research and watching pages** | Multi Search skill: 166K downloads. Search-backend requests are among the most upvoted | Web tools plus a research-report skill. A "watch this page" automation |
| 4 | **Email triage, digests, drafts** | Gog (Gmail, Calendar, Drive): ~200K downloads. Also the biggest blast radius (§3) | Mail tools that draft by default and ask before sending |
| 5 | **Calendar, reminders, nudges** | Medium evidence | Agenda, free-slot finding, reminders delivered to Discord |
| 6 | **Coding and ops from chat** | GitHub skill: 205K downloads. Coding is the largest skill category | Waive's existing strength. Attach a project folder |
| 7 | **Reaching it from the phone** | Telegram appears in more OpenClaw issue titles (3,580) than any feature word. Discord follows at 1,868. Hermes: 1,464 and 631 | Discord first (§7F), Telegram next |
| 8 | **Voice** | Medium evidence | Later |

Low traction: shopping, travel, social posting and smart home ("you can do all of that with HA itself").
v1 doesn't build for them, and MCP covers the enthusiasts.

One more lesson: ChatGPT Agent reportedly lost about 75% of its weekly users, who "couldn't figure out
what to do with it". So ship concrete jobs, not a blank box. Onboarding ends with a real brief.

## 3. Why people leave, and our answer

| Reason | Evidence | Our answer | Already in waive-cli |
|---|---|---|---|
| **Releases that break things** | OpenClaw froze features ("a PR roughly every two minutes"). A release broke the UI. One update cost "an 8-hour failure recovery session". Users moved to Hermes over "the fast pace of breaking changes" | Stable and beta channels, a slow stable cadence, every gate green, migrations with backups | Hermetic randomised suite, `docs/INVARIANTS.md`, store migrations with backup |
| **Setup and ops friction** | OpenClaw's most-upvoted request ever was Linux and Windows apps. Hermes' top requests: "a thin desktop client for a remote gateway", and "remote brain, local hands" | Signed one-click installers, model discovery, guided account setup. A daemon that runs on the laptop or on a home server, with the app as its client | `waive setup` (LAN discovery and roles), `waive doctor` |
| **Cost shocks** | Anthropic stopped subscriptions from covering third-party harnesses (2026-04-04). Google suspended accounts using Gemini CLI OAuth through OpenClaw. One issue says workspace injection "wastes 93.5% of token budget" | API keys and local models only, never consumer-subscription logins. A cheap role for background work, spend caps per automation, spend on screen | Roles, fallback chains, server-reported windows, `waive usage` |
| **Unclear value** | ChatGPT Agent's drop. Pulse retired | Concrete jobs from day one. The first brief arrives during onboarding | Skills |
| **Destructive actions** | An agent deleted a researcher's inbox after compaction dropped "confirm before acting". Hermes' model-based auto-approval let through commands that closed an unsaved PowerPoint | Rules enforced outside the context window, reversible defaults, a kill switch on every surface | Permission manager; in `auto`, only catastrophic actions ask; checkpoints |
| **Security incidents** | 42,900 exposed instances (February). A one-click RCE through the local web UI (CVE-2026-25253). 341 malicious skills in one campaign (ClawHavoc) | Loopback only, token and Origin checks, no open marketplace in v1 | Trust gating, skill guard, sandbox, protected paths, redaction |

## 4. Who it is for first

The beta is for **technical people**: those already running a local model or paying for an API key,
homelab and developer folk, people who live in Discord. They tolerate "bring your own bot token", and
they'll say clearly what breaks.

1.0 widens to anyone with an API key. That needs signed installers on all three systems and native
Windows first.

## 5. Scope by release

| | Preview (CLI + Discord) | Private beta (macOS, Linux) | 1.0 | Later |
|---|---|---|---|---|
| **Surfaces** | Discord DM and a private server. Setup from the terminal | + the desktop app | + Windows, + Telegram | Phone web UI over Tailscale, `waive tui` attached to the daemon, Slack, voice |
| **Accounts** | Google Calendar. Gmail by app password. Outlook/365. iCloud, Fastmail, any IMAP/CalDAV | + Gmail with your own Google client. Notion, Linear, Todoist, GitHub through MCP | + Gmail through Waive's verified client, if Google approves | Slack, Asana, Drive search, Home Assistant |
| **Jobs** | Morning brief, inbox digest, triage and drafts, agenda and reminders, research, watch a page | + coding in a project folder from the app | + triggers: matching mail, a meeting soon, a page changed | Teams of agents, a shared family agent |
| **Agents** | One, with a persona | One | One | Several named agents, one profile each |

**Not in v1, on purpose:**

- a public skill marketplace
- consumer-subscription logins
- GUI automation beyond the existing `browser` tool
- posting to social networks
- multi-user agents
- WhatsApp (relinking friction, and unofficial clients risk bans)

## 6. Architecture

```mermaid
flowchart TB
  subgraph devices["Your devices"]
    D["Desktop app<br/>shells/desktop + shells/ui"]
    P["Phone: Discord"]
  end
  subgraph daemon["waive daemon"]
    direction TB
    A["Approvals router"]
    C["Channels<br/>Discord · Telegram"]
    H["Session hub<br/>sessions outlive clients"]
    S["Scheduler"]
    R["Runtime: today's ramp<br/>loop · tools · sandbox · memory · skills"]
    K["Accounts + vault<br/>Google · Microsoft · IMAP/CalDAV · MCP"]
  end
  D <-->|"ACP + waive/*, local socket"| H
  P <--> C
  C --> H
  S --> H
  A <--> D
  A <--> C
  H --> R
  R --> K
```

Five decisions shape the design:

1. **One daemon per user owns everything long-lived:** sessions, the scheduler, channels and accounts.
   Clients come and go. That is what makes these possible:
   - work carries on when the window closes;
   - you approve from your phone;
   - the terminal, the app and Discord share sessions.

   It is also what Hermes users ask for. The daemon runs on the laptop, started by the app, or on a
   home server, installed as a user service, with the app connecting to it.
2. **One protocol for every client:** ACP for chat, plus `waive/*` methods for everything ACP lacks.
   Editors keep working unchanged. The desktop app, a later web UI and eventually `waive tui` all use
   the same protocol.
3. **Discord runs inside the daemon, not as another client.** It has to work with no window open,
   receive scheduled results and carry approvals. A channel is a daemon component with one adapter per
   platform, which makes Telegram an adapter rather than a project.
4. **Mail and calendar are native tools with one schema, not MCP servers.**
   - Google's official MCP servers are in developer preview and need your own OAuth client. Microsoft's
     need an organisation's tenant.
   - Mail is where the risk is. Sends, deletes and injected instructions all arrive here, so the
     policy (drafts, approvals, provenance) must live in code we own.
   - One schema across Gmail, Outlook and IMAP means a briefing skill works whatever account you have.

   MCP stays the route for everything else.
5. **A profile is an agent.** Profiles already isolate sessions, memory, skills and schedules
   (`ramp/config/profile.py`). The beta ships one. Several named agents later means several profiles.
   Hosting them in one process first needs the process-wide registries made runtime-owned, which is an
   open item in `docs/ROADMAP.md`. Until then it means one worker per profile.

### Layout

```
ramp/runtime.py     the composition root, moved out of cli/ (ROADMAP's cli<->tui cycle)
ramp/daemon/        session hub, transports, waive/* methods, approvals router, supervisor
ramp/assistant/     assistant identity, persona, home workspace, assistant toolset, job skills
ramp/connectors/    vault, OAuth, google, microsoft, imap, caldav, ics; the mail/calendar/contacts tools
ramp/channels/      channel base and the discord adapter; telegram later
shells/ui/          the app as a plain web UI: ES modules, no build step, no Electron APIs
shells/desktop/     Electron: daemon supervisor, bridge to ui/, tray, notifications, updater
```

**Packaging:** extras keep the core light. `ramp[discord]` pulls in discord.py, and
`ramp[connectors]` pulls in msal, imap-tools, caldav, keyring and cryptography.

**Where new commands go:** in modules of their own. `cli/main.py` is already over 4,000 lines.

## 7. Workstreams

**Sizes**, for one developer working with agents:

| Size | Effort |
|---|---|
| S | a few days |
| M | about a week |
| L | two to four weeks |

**Exit criteria** say when a workstream is done.

### A. Daemon and protocol

**What `waive serve` lacks today** (read on 2026-11-23):

- Sessions die with the connection.
- It listens on a Unix socket only, with no authentication.
- There are no management methods.
- Status, compaction, checkpoint, error and permission events are dropped before they reach the client.
- `ask_user` and plan approval aren't wired.
- Images are refused.
- Reopening a session replays its text only, not its tool calls.
- Cron runs in a separate process and delivers only to a log, a file or a command.

| # | Task | Size |
|---|---|---|
| A0 | **Move the composition root** (`Runtime`) out of `cli/`. The daemon, channels and the SDK all build on it, and the roadmap already lists this | S |
| A1 | **Session hub.** The daemon owns sessions, and clients subscribe and leave. Several clients see one session, and a replay buffer catches late joiners up. Idle actors stop and reload from the store on demand. `waive acp` and `waive serve` keep today's behaviour | L |
| A2 | **Transports and lifecycle.** A Unix socket (mode 0600) on macOS and Linux, a named pipe restricted to the user on Windows. One instance per profile. `waive daemon start/stop/status/logs`, and `waive daemon install` writes a launchd agent or systemd user unit for home servers. A loopback WebSocket with a token and an Origin check, off by default, for a later web UI | M |
| A3 | **`waive/*` methods** for: sessions (list, rename, archive, delete, search), automations, memory, skills and proposals, accounts, channels, models and providers (including the LAN scan), usage and settings. Capabilities are advertised in `initialize`. Documented in `docs/PROTOCOL.md`, with a wire test like `tests/test_wire_schema.py` | M |
| A4 | **Forward the dropped events:** status, compaction, checkpoint, error, permission, and `turn_complete`'s usage and context figures. Send the todo list as it changes, not only at the end | S |
| A5 | **Wire the interactive pieces.** `set_ask_handler` and `set_plan_handler` go to clients. Images in prompts, through `ramp/session/images.py`. Full history replay, tool calls included | S |
| A6 | **Approvals router** (G2) | M |
| A7 | **Scheduler inside the daemon.** It delivers to a session, a channel or a notification. `waive cron run --watch` stays for headless use | M |

**Exit:**
- A scripted client starts a long turn, disconnects, reconnects, and finds it finished.
- Two clients on one session see the same stream.
- A scheduled job posts into a session and notifies.
- Zed still works.

### B. Assistant mode

Today the runtime is a coding agent: the identity section says "a coding agent that works in a real
codebase", memory scopes are user and project, and checkpoints need a git tree.

| # | Task | Size |
|---|---|---|
| B1 | **Assistant identity** (`agent.kind: assistant`). Written for local 20–30B models, in the style of `ramp/context/prompt.py`: concrete rules, the untrusted-content rules kept, and ask before anything irreversible. The persona comes from the profile's `SOUL.md`; wAIve Desktop's setup wizard ports over. What it knows about you is user-scope memory | M |
| B2 | **Home workspace.** `~/Waive` by default, holding notes, reports, drafts and downloads. Run `git init` on first use, so every change has a checkpoint, a diff and an undo, as wAIve Desktop's revision history did | S |
| B3 | **Toolsets by mode.** Assistant tools by default: mail, calendar, contacts, web, files, memory, schedule, notify, delegate. Coding tools (code_intel, diagnostics, LSP, worktrees) load only when a project folder is attached. Fewer schemas means fewer tokens, and token waste is a top complaint | S |
| B4 | **Provenance.** Results from mail, the web, calendar invites and MCP carry a source tag. Memory entries and skill edits that come from a turn which read untrusted content go to review, not straight in | M |
| B5 | **Jobs as skills:** morning-brief, inbox-digest, inbox-triage, meeting-prep, research-report (wAIve Desktop's research mode, ported), watch-page, follow-up. Each with an eval (I1) | M |
| B6 | **Small tools:** weather (Open-Meteo, no key), RSS and Atom feeds, `notify` (message the owner on their channels), `schedule` (the agent proposes and manages its own automations; creating one asks) | M |
| B7 | **Terminal onboarding for the Preview.** `waive assistant setup` walks you through: model (today's `waive setup`), persona, accounts, Discord, and a first brief. It uses the same daemon methods as the app's onboarding (C6), so that flow is tested before the app needs it | M |

**Exit:** a fresh profile in assistant mode builds a useful morning brief from a calendar, an inbox and
the weather, on a 27B local model.

### C. Desktop app

Why Electron:

- **It is the fastest route.** It is also what Hermes Desktop and the Codex app use.
- **There is code to reuse.** wAIve Desktop's canvas viewers, file browser, markdown and code
  rendering, tray and notifications.

`shells/ui` uses no Electron APIs, so the same files can be served to a browser later. It is plain ES
modules with a small component helper and no bundler, so wAIve Desktop's code drops in. Revisit that
if the UI outgrows it.

| # | Task | Size |
|---|---|---|
| C1 | **Main process.** Start and supervise the daemon (health check, restart with backoff, logs), or attach to one already running. Single instance. A tray with status, pause and quit. Notifications and start at login. The renderer is locked down: context isolation, sandbox, no Node integration, a strict CSP and a narrow preload bridge | M |
| C2 | **Chat.** Streaming text and thinking, tool cards with diffs, the approval dialog, the agent's questions, plan approval, cancel, messages queued mid-turn, pasting or dropping images | L |
| C3 | **Navigation.** **Sessions**: search, rename, archive. **Automations**: run now, pause, last result, spend. **Waiting for you**: approvals, drafts ready to send, memory and skill proposals, failed runs | M |
| C4 | **Settings:** models and providers (LAN scan, API keys), accounts, Discord, the permission mode, spend caps, the data folder, privacy | M |
| C5 | **Canvas.** Port wAIve Desktop's viewers. Open what the agent touched. History and diffs from the home workspace's checkpoints | L |
| C6 | **Onboarding**, in five steps: (1) pick a brain: servers found on your network, or paste a key; (2) name your agent and pick a persona; (3) connect your day: Google, Microsoft, iCloud or other; (4) where to reach you: Discord; (5) your first brief, now, then "every weekday at…?". Target: something useful within ten minutes of installing | M |
| C7 | **Tests.** Playwright's Electron driver against a scripted daemon, and a CI job beside the Python gates | M |

**Exit:** someone who has never seen Waive installs it on a Mac, connects a calendar, gets a brief and
schedules it, without opening the docs.

### D. Accounts

**Routes**, chosen from the research:

| Account | Beta route | Later |
|---|---|---|
| **Google Calendar** | Waive's own Google OAuth client. Calendar is a *sensitive* scope, reviewed in days. Your own client until the review passes | |
| **Gmail** | IMAP/SMTP with an app password, for personal accounts with 2-Step Verification. A guided bring-your-own Google client, for Workspace and the full API | Waive's verified client, once Google approves the *restricted* scopes (§9) |
| **Outlook / Microsoft 365** | Waive's publisher-verified public client, through MSAL. Docs for admins whose tenants require consent | Graph webhooks |
| **iCloud** | IMAP, CalDAV and CardDAV with an app-specific password | Apple's OAuth program, if it opens |
| **Fastmail, other IMAP** | IMAP/SMTP and CalDAV. A JMAP API token for Fastmail | |
| **Read-only calendars** | An ICS feed URL | |
| **Notion, Linear, Todoist, Stripe** | Remote MCP with OAuth: today's `waive mcp login`, plus client ID metadata documents (D6) | |
| **GitHub** | MCP with a fine-grained personal access token | A GitHub App |
| **Slack, Asana** | Not in the beta. Both need a registered app, and Slack reportedly also a Marketplace listing (*unverified*) | Through a hosted callback |

| # | Task | Size |
|---|---|---|
| D1 | **Vault.** A random key held in the OS keychain encrypts a token store on disk. Tokens can't go in the keychain directly, because Windows caps a credential at 2,560 bytes. On Linux without a Secret Service, say so and fall back to a 0600 file. On macOS, any script run by the same Python interpreter can read keychain items unprompted, so ship a dedicated, signed interpreter that only Waive runs | M |
| D2 | **One schema:** `mail_search`, `mail_read`, `mail_thread`, `mail_draft`, `mail_send` (takes a draft id; always asks), `mail_move` (archive, label or trash, never a permanent delete), `calendar_agenda`, `calendar_free`, `calendar_create/update/cancel` (these ask), `contacts_search`. Several accounts from the start; Hermes users ask for it | M |
| D3 | **IMAP/SMTP, CalDAV/CardDAV and ICS**, using imap-tools and caldav's async client | M |
| D4 | **Google.** Loopback redirect with PKCE, using Waive's client or your own. Gmail and Calendar REST over httpx, with no heavy client library. Handle the quota tiers, and the limit of 100 refresh tokens per account per client | L |
| D5 | **Microsoft Graph**, through MSAL's public client and msal-extensions | M |
| D6 | **MCP catalogue.** Client ID metadata documents: the spec's preferred way to register, now that a July 2026 draft deprecates dynamic registration. Served as a static file from waive.online. Also pre-registered clients, and a curated list of one-click entries | M |
| D7 | **`waive connect` (Preview) and the Accounts screen (beta)**, both on the same daemon methods. Connection tests, and "what can Waive see?" for each account | M |

**Exit:** a personal Gmail on an app password, Google Calendar, an Outlook account and iCloud all work in
one profile, and the brief draws on all of them.

### E. Automations

| # | Task | Size |
|---|---|---|
| E1 | **Automations in the daemon**, made from templates (Morning brief, Inbox digest, Weekly review, Watch a page, Remind me) or plain language ("weekdays at 8"). Each has its own model (the cheap role by default), a spend cap, and its last run and result | M |
| E2 | **Delivery:** Discord, a desktop notification, the session, or an email to yourself | S |
| E3 | **Approvals while you are away.** A scheduled job's question goes to your phone and waits, 30 minutes by default. Today it is refused outright. On timeout it is denied and the job carries on | S |
| E4 | **Triggers** (1.0): new mail matching a filter (IMAP IDLE or polling), a meeting starting soon ("leave now"), a page changing | M |
| E5 | **Heartbeat**, opt-in: a periodic "anything I should tell you?" on the cheap role. Off by default, because that is where surprise bills come from | S |

### F. Discord

OpenClaw and Hermes both ship Discord, and their changelogs show what goes wrong. The design:

- **Library:** discord.py 2.7, behind a thin adapter; Hermes runs it. Pycord is the fallback if
  discord.py releases stall.
- **Bring your own bot.** Each person creates a Discord application, and the setup wizard does the rest:
  1. Paste the token.
  2. `GET /applications/@me` validates it, shows which intents are on, and warns if *Public Bot* is on.
     It also returns the owner's user ID, so the owner is allowlisted without hunting through
     Developer Mode.
  3. The wizard prints the invite URL with exact permissions.
  4. It walks you through creating a private server.

  A shared official bot needs a hosted relay that sees everyone's traffic. That is a decision for after
  1.0 (§11).
- **No privileged intent needed.**
  - DMs and mentions arrive with their content even without the Message Content intent.
  - Asking for an intent the portal hasn't enabled makes Discord close the connection (code 4014).
    That is the commonest "my bot is offline" report.
  - Ask for Message Content only when someone wants threads that don't need a mention.
- **Sessions.**
  - Your DM with the bot is the main session; `/new` starts over.
  - In the private server, each message in `#agent` opens a thread, and each thread is a session.
  - Scheduled results go to the DM or an `#inbox` channel, one thread per run.
- **Replies.**
  - No token-by-token edits: Hermes turned those off for Discord because they flicker.
  - One status message shows the steps and tools, edited at most every ~1.5 s.
  - The final answer arrives as new messages, so the phone notifies.
  - Long answers split at 2,000 characters on paragraph and code-fence boundaries. More than eight
    parts becomes an attached `.md`.
  - Link previews and mention pings are off.
- **Approvals.**
  - Owner-only buttons (Once · This session · Deny), sent to the owner's DM.
  - The approval id travels in the button's `custom_id`, so buttons survive a restart.
  - Single-use, with `/approve <id>` as a text fallback.
  - Denied when the timeout passes.
- **Commands:** `/new`, `/status`, `/stop`, `/model`, `/mode`, `/automations`, `/approve`, and `/pause`,
  which pauses everything.
- **Files.** Attachments you send land in the home workspace; the default limit is 20 MiB per file.
  Reports come back as files.
- **Security defaults.**
  - Owner only, DM only.
  - Other bots and webhooks are ignored.
  - Anyone else needs a pairing code: 8 characters, valid for an hour, approved in the app or the CLI.
  - Server mode needs an explicit server and channel allowlist, plus a mention.
  - Only allowlisted senders reach the model, and their messages are still untrusted content.
- **Reliability.**
  - Inbound message ids are deduplicated.
  - A durable outbound queue means a final reply survives a reconnect.
  - A watchdog reconnects a dead gateway.
  - Every message gets a reply or an error. Silent non-replies are among OpenClaw's most-discussed
    bugs, and "bot offline or silent" leads its Discord fixes.

| # | Task | Size |
|---|---|---|
| F1 | **Channel base:** inbound message to session, outbound rendering, approvals, files, deliveries. Shaped so that Telegram is just another adapter | M |
| F2 | **Discord adapter**, as designed above | L |
| F3 | **Setup wizard:** `waive channels add discord` for the preview, and the same flow in the app | S |
| F4 | **Hermetic tests:** a fake gateway and REST API beneath discord.py's parser, the rule `tests/scripted.py` already follows | M |
| F5 | **Telegram adapter** (1.0). The most-used channel in both projects' issue trackers | M |

**Deferred:** voice channels (DAVE encryption, Opus), spoken replies, user-install mode, the shared relay
bot, roles and multiple users, forum channels.

### G. Safety and trust

| # | Task | Size |
|---|---|---|
| G1 | **New actions in the permission manager:** `send` (mail, and messages to anyone but the owner), `mail_modify`, `calendar_write`, `schedule_create`. Defaults: a send always asks, and "always allow" exists only per recipient, in your own config. Mail goes to trash rather than being deleted, and calendar writes ask. These are enforced in code, so compaction can't drop them | M |
| G2 | **Approvals router.** Every question gets an id. It goes to each surface where the owner is attached, plus their DM. The first answer wins, and the other surfaces show where it was answered. Interactive turns wait; unattended ones time out. A card has two parts: a harness-owned title from a closed set (invariant 18), and a fenced, escaped preview of what the agent wrote (recipient, subject, body). On Discord, mentions are disabled | M |
| G3 | **Kill switch.** `/pause`, or a tray item, stops every turn and suspends every automation, from any surface | S |
| G4 | **Network.** Nothing listens beyond loopback. A WebSocket needs a token and a matching Origin. The UI never connects to an address taken from a URL, the pattern behind CVE-2026-25253. Remote use goes through Tailscale or SSH, and is documented | S |
| G5 | **Injection evals.** Mail, web pages, calendar invites and Discord messages that try to make the agent send, forward, delete or change a rule. The suite fails on any unapproved outbound action. Runs in CI with scripted models, and live against a local model before each release | M |
| G6 | **Skills and plugins.** No open marketplace in v1. An official pack, installed through the existing skill guard, with an install card that says what each skill can do | S |
| G7 | **Privacy.** Say up front that web search goes to the Sorted instance at `web.url`; Hermes users treated silent routing of search as a red flag. Telemetry is off by default and numbers only, through the existing seam. Export or delete everything from Settings | S |

### H. Distribution

| # | Task | Size |
|---|---|---|
| H1 | **Python inside the app.** python-build-standalone (stripped) in the app's resources. uv builds the environment in user data from `uv.lock`, and rebuilds it when the runtime changes. Nothing is written inside the signed bundle; this is Hermes Desktop's layout | M |
| H2 | **macOS.** Developer ID, the hardened runtime and notarization. Library validation is relaxed only for the bundled Python, so wheels installed at runtime still load. arm64 and x64 builds | M |
| H3 | **Linux.** AppImage and `.deb`. The `.deb` installs an AppArmor profile, because Ubuntu 24.04 otherwise blocks Electron's sandbox in AppImages, and it depends on bubblewrap | S |
| H4 | **Updates.** electron-updater from GitHub Releases, with stable and beta channels. The Python environment migrates with the app | M |
| H5 | **Windows** (1.0). Not WSL: it needs an admin prompt and a reboot.<br>• A native PowerShell terminal backend, already a roadmap item.<br>• Until a sandbox exists, the shell asks in every mode.<br>• Named-pipe transport and a per-user NSIS installer.<br>• Artifact Signing on every exe, DLL and `.pyd` shipped, uv and Python included. Smart App Control blocks unsigned files, and uv.exe draws antivirus false positives.<br>• A restricted-token or low-integrity sandbox after 1.0 | L |
| H6 | **Home server.** `waive daemon install`, plus a guide to running the brain on an always-on machine with the app somewhere else | S |
| H7 | **Website and docs.** An install page, the docs, a privacy policy and terms (Google's review needs both), and the client ID metadata document | M |

**Running cost:** about $220 a year ($99 for Apple, about $120 for Artifact Signing's basic tier). An OV
certificate, if needed instead, puts it at roughly $400–600.

### I. Quality

| # | Task | Size |
|---|---|---|
| I1 | **Assistant evals:** brief quality against a rubric, judged by a fleet model. Triage accuracy on a synthetic mailbox. Scheduling correctness. Each run records its provenance as the existing evals do | M |
| I2 | **Release discipline.** Stable and beta channels, a freeze before each stable release, migrations with backups. A new invariant: every inbound message gets an answer or an error | S |
| I3 | **Crash reports.** Local logs and a "send report" button. Nothing is sent automatically | S |

## 8. Order of work

```
M0  Foundations          A0–A5, B1–B3                                              ~5–6 weeks
      ├── Track 1: the loop     A6, A7, B4–B7, D1–D3, D4 (Calendar), D5,           ──► Preview
      │                         D7 (waive connect), E1–E3, F1–F4, G1–G3
      └── Track 2: the app      C1–C7, D7 (Accounts screen), H1–H4                 (runs alongside)
M2  Private beta (mac, Linux)   both tracks + D4 (Gmail, your own client), D6, G4–G7, H6, H7, I1–I3
M3  1.0                         H5 Windows, F5 Telegram, Gmail verified client, E4, E5
```

**Why this order:**

- **The daemon comes first** because everything sits on it.
- **The Preview reaches people first.** It is Discord plus terminal setup, for a few dozen people from a
  Waive Discord community, and it is the quickest way to learn whether the core loop earns its place:
  - Is the brief worth reading?
  - Does triage work on local models?

  The people the beta is for are comfortable with terminal setup, and the Preview installs with
  today's `scripts/install.sh`, so it needs none of the packaging work.
- **The app is built alongside, on the same protocol.** Setup, accounts, approvals and the canvas are
  the bulk of its work. When the beta opens, it lands on methods the Preview has already exercised.
- **Accounts and Discord travel together.** The brief needs both: one with no calendar in it, or one
  nobody sees on their phone, is the "unclear value" failure.

**Timing:** at the pace this repository has kept (0.1.0 on 6 September 2026 to 0.4.0 on 18 November),
with the tracks run in parallel sessions after M0:

| Milestone | Estimate |
|---|---|
| Preview | about three months out |
| Private beta | four to five months out |
| 1.0 | about two months after the beta |

Run alone, one task after another, the beta is closer to a year. These are estimates from the task sizes,
not commitments.

## 9. Start now: the long lead times

1. **A Google Cloud project for Waive.**
   - Set up the consent screen, the homepage and privacy policy on waive.online, and domain
     verification.
   - Submit the Calendar scopes for sensitive-scope verification now.
   - Decide about Gmail's restricted scopes. Their review may require a CASA security assessment:
     vendors quote about $500–4,500 for the lower tier (*unverified*), and whether a client that keeps
     everything on the device is exempt is unconfirmed.
   - Until verification passes, an unverified app is capped at 100 users for the project's lifetime,
     and refresh tokens expire after 7 days while the app is in Testing status. The beta must not
     depend on it.
2. **Microsoft:** an Entra app registration, and publisher verification (free; needs a Partner Center
   account).
3. **Apple Developer Program:** $99 a year. An organisation needs a D-U-N-S number.
4. **Windows signing:** check eligibility for Artifact Signing. It is open to individuals in the US and
   Canada, and to organisations in the US, Canada, the EU and the UK.
5. **Discord:** a Waive application for development, and a community server, which is also where
   Preview users come from.
6. **Names:** the PyPI name (already an open item in `docs/ROADMAP.md`), the app's name, and the pages
   on the domain.

## 10. How we will know it works

Telemetry is opt-in and numbers only, so also ask the Preview and beta groups directly.

| Measure | Target |
|---|---|
| **Activation** | Share of installs that reach a first useful brief within 15 minutes |
| **Retention** | Share of people with an automation still running at day 7 and day 30. The brief is the habit |
| **Reliability** | Failed automation runs per week. Messages that got no reply: zero. Crash-free days |
| **Safety** | Zero unapproved outbound actions, in the injection suite and in the beta |
| **Cost** | Median tokens per brief. Share of background work on the cheap or local role |

## 11. Decisions for you

1. **Beta audience:** technical people first (recommended), or everyone from the start?
2. **Preview first:** Discord plus terminal setup before the app (recommended), or wait for the app?
3. **Windows:** in 1.0 (recommended), or in the beta?
4. **Who holds the accounts:** the legal entity for Google, Microsoft, Apple and signing shapes every item
   in §9.
5. **wAIve Desktop:** does the new app replace it? Recommended, with an importer for its workspace,
   `SOUL.md`, `MEMORY.md` and schedules.
6. **Telegram straight after Discord?** The research says it is the most-used channel by a wide margin
   (recommended).
7. **A hosted service, ever?** Gmail push, a shared Discord bot, a Slack app and remote access through a
   relay all need one. Recommended: not before 1.0, and never holding mail tokens.
8. **The web search default:** keep the public Sorted instance for everyone, or ask for a key or your
   own instance?
9. **The licence for `shells/`:** MIT, like the rest of waive-cli (recommended)?

## 12. Risks

| Risk | Mitigation |
|---|---|
| Gmail verification takes months or needs a paid assessment | Neither the Preview nor the beta depends on it: app passwords, your own client, Outlook and IMAP cover it |
| A provider changes its terms overnight, as Anthropic and Google did | API keys and local models only. No consumer-subscription logins |
| Prompt injection through mail or Discord | G1, G2, B4 and G5. What reads untrusted content and what acts are separated in the permission manager, not in the prompt |
| Packaging trouble on Windows (signing, antivirus) | Windows comes after the beta. Sign everything, and report false positives early |
| Discord changes its limits or intent rules | A thin adapter. DM mode needs no privileged intent. Telegram is next |
| Scope creep and breakage, OpenClaw's story | This scope table, a freeze before each stable release, the gates, a slow stable cadence |
| One maintainer | A narrow v1, parallel agent sessions per track, and the exit criteria as the definition of done |

## Next steps

1. Answer §11. Items 2, 4 and 5 change the most.
2. Start the §9 accounts, because Google and Apple take weeks.
3. Start M0 on this branch: A0 (the composition root), then A1 (the session hub), with the tests first.

## Sources

The research ran on 2026-11-23. GitHub figures come from GitHub's API on that date. Issue numbers below
are written `oc#N` for openclaw/openclaw and `he#N` for NousResearch/hermes-agent.

**Usage and churn**

- OpenClaw: https://github.com/openclaw/openclaw
- Hermes Agent: https://github.com/NousResearch/hermes-agent
- Issue-title keyword counts, by search: https://github.com/openclaw/openclaw/issues?q=is%3Aissue+in%3Atitle+telegram
  (and the equivalent query for each keyword)
- ClawHub skill downloads (snapshot of 2026-11-16): https://github.com/shufanli/AI-Product-Compass/issues/74
- Real-world use cases: https://github.com/hesamsheikh/awesome-openclaw-usecases
- Pulse retired: https://www.digit.in/news/general/openai-is-retiring-chatgpt-pulse-and-replacing-it-with-scheduled-tasks-here-is-why.html
- ChatGPT Agent's user drop: https://the-decoder.com/chatgpt-agent-reportedly-lost-75-of-its-users-because-nobody-knew-what-it-was-actually-for/
- "You can do all of that with HA itself": https://news.ycombinator.com/item?id=47629807
- "The fast pace of breaking changes": https://news.ycombinator.com/item?id=48586005
- Subscription change: https://www.theregister.com/2026/04/06/anthropic_closes_door_on_subscription/
- Google suspensions: https://venturebeat.com/ai/google-clamps-down-on-antigravity-malicious-usage-cutting-off-openclaw-users
- The inbox incident: https://techcrunch.com/2026/02/23/a-meta-ai-security-researcher-said-an-openclaw-agent-ran-amok-on-her-inbox
- Issues cited in §3:
  - oc#5799 (feature freeze)
  - oc#52808 (a release that broke the UI)
  - oc#153257 (the 8-hour recovery)
  - oc#75 (Linux and Windows apps)
  - oc#9157 (workspace injection)
  - oc#116277 (silent non-replies)
  - he#38602 (thin desktop client)
  - he#18715 ("remote brain, local hands")
  - he#141346 (auto-approval)

**Security**

- Exposed instances: https://censys.com/blog/openclaw-in-the-wild-mapping-the-public-exposure-of-a-viral-ai-assistant/
- Exposure figures explained: https://blog.cyberdesserts.com/openclaw-exposure-numbers-explained/
- CVE-2026-25253: https://nvd.nist.gov/vuln/detail/CVE-2026-25253
- ClawHavoc malicious skills: https://thehackernews.com/2026/02/researchers-find-341-malicious-clawhub.html
- Supply-chain risk: https://unit42.paloaltonetworks.com/openclaw-ai-supply-chain-risk/
- Prompt injection: https://www.giskard.ai/knowledge/openclaw-security-vulnerabilities-include-data-leakage-and-prompt-injection-risks

**Accounts and OAuth**

- Google, unverified apps: https://support.google.com/cloud/answer/7454865
- Google, Testing status and 7-day expiry: https://support.google.com/cloud/answer/15549945
- Google, restricted scopes: https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification
- Google, CASA: https://support.google.com/cloud/answer/13465431
- Google, Workspace MCP preview: https://developers.google.com/workspace/guides/configure-mcp-servers
- Google, CalDAV: https://developers.google.com/workspace/calendar/caldav/v2/guide
- Microsoft, MSAL tokens: https://learn.microsoft.com/entra/msal/python/getting-started/acquiring-tokens
- Microsoft, publisher verification: https://learn.microsoft.com/en-us/entra/identity-platform/publisher-verification-overview
- Apple, app-specific passwords: https://support.apple.com/102654
- Fastmail, app passwords: https://www.fastmail.help/hc/en-us/articles/360058752854
- MCP authorization: https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization
- MCP draft changelog: https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/docs/specification/2026-07-28/changelog.mdx
- Notion MCP clients: https://developers.notion.com/guides/mcp/build-mcp-client
- Linear MCP: https://linear.app/docs/mcp
- GitHub MCP host integration: https://github.com/github/github-mcp-server/blob/main/docs/host-integration.md
- Slack MCP: https://docs.slack.dev/ai/slack-mcp-server/
- keyring: https://github.com/jaraco/keyring
- Electron safeStorage: https://github.com/electron/electron/blob/main/docs/api/safe-storage.md
- imap-tools: https://github.com/ikvk/imap_tools
- caldav: https://github.com/python-caldav/caldav

**Discord**

- Changelog (intents, upload limits): https://docs.discord.com/developers/change-log
- Message Content intent: https://docs.discord.com/developers/events/gateway#message-content-intent
- Rate limits: https://docs.discord.com/developers/topics/rate-limits
- Messages: https://docs.discord.com/developers/resources/message
- Components: https://docs.discord.com/developers/components/reference
- Receiving interactions: https://docs.discord.com/developers/interactions/receiving-and-responding
- OpenClaw, setup: https://docs.openclaw.ai/channels/discord/setup
- OpenClaw, messaging: https://docs.openclaw.ai/channels/discord/messaging
- OpenClaw, pairing: https://docs.openclaw.ai/channels/pairing
- Hermes, Discord guide: https://hermes-agent.nousresearch.com/docs/user-guide/messaging/discord
- Hermes, relay: https://hermes-agent.nousresearch.com/docs/user-guide/messaging/relay
- Hermes onboarding code: https://github.com/NousResearch/hermes-agent/blob/main/plugins/platforms/discord/onboarding.py
- discord.py: https://github.com/Rapptz/discord.py/tags

**Packaging**

- python-build-standalone: https://astral.sh/blog/python-build-standalone
- Hermes on native Windows: https://hermes-agent.nousresearch.com/docs/user-guide/windows-native
- Hermes package management: https://hermes-agent.nousresearch.com/docs/reference/package-management
- ComfyUI Desktop: https://raw.githubusercontent.com/Comfy-Org/desktop/main/README.md
- Apple notarization: https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution
- Artifact Signing quickstart: https://learn.microsoft.com/azure/artifact-signing/quickstart
- Artifact Signing pricing: https://www.devclass.com/security/2026/01/14/code-signing-windows-apps-may-be-easier-and-more-secure-with-new-azure-artifact-service/4079554
- SmartScreen reputation: https://learn.microsoft.com/windows/apps/package-and-deploy/smartscreen-reputation
- electron-updater: https://www.electron.build/docs/features/auto-update
- The Codex Windows sandbox: https://openai.com/index/building-codex-windows-sandbox/
- Installing WSL: https://learn.microsoft.com/windows/wsl/install
