# Jarvis / Jonny — the whole system, explained

This is the plain-English map of everything the assistant does today: what it
is, how the pieces fit, and where each capability lives in the code. For
step-by-step "how do I run it" instructions see [README.md](README.md); this
doc is the "how it all works" overview.

---

## 1. What it is, in one paragraph

A private voice assistant that **runs on your Mac mini** and answers you by
voice. Everyday questions run on a model in the cloud (Claude Haiku) for
snappy replies; hard questions and research use a stronger model (Claude
Sonnet 5); and if the internet ever drops, it falls back to a **free local
model** on the Mac (qwen3) automatically. It **remembers you** (an editable
profile plus facts it learns from conversations), **answers from your own
documents**, and can **research the web** into cited reports. You can talk to
it two ways — a terminal command on the Mac, or a **website (Jonny)** that is
just a remote face onto the same Mac brain.

**One brain, two faces.** There is only ever one "brain" — the code in this
repo running on your Mac. The website doesn't have its own intelligence; it
sends your voice to the Mac and plays back what the Mac produces.

```
   ┌─────────────────────────┐        ┌──────────────────────────────┐
   │  Mac terminal            │        │  Website (Jonny, on Vercel)  │
   │  `make voice`            │        │  jonnybot.xyz — orb you talk  │
   └───────────┬─────────────┘        └───────────────┬──────────────┘
               │                                       │ password-gated,
               │                                       │ over ngrok tunnel
               ▼                                       ▼
        ┌──────────────────────────────────────────────────────┐
        │           THE BRAIN  (this repo, on the Mac)          │
        │  speech-in → understand → think → tools → speak-out   │
        │  + memory + your documents + your profile + research  │
        └──────────────────────────────────────────────────────┘
```

---

## 2. The four faces

### Face A — the Mac (`make voice`)
Runs entirely on the Mac. Microphone → local Whisper → the brain → Kokoro
voice out. Has a wake word ("hey Jarvis") and interruption ("stop"). This is
`src/main.py`'s `voice_loop`.

### Face B — the native client (`make talk`) — fastest
A thin Python app (`clients/voice_cli.py`) that opens a WebSocket **straight
to the brain** — no browser, no Vercel, no ngrok. Over **Tailscale** from your
laptop/phone (`make talk`), or localhost at the Mac (`make talk LOCAL=1`,
lowest latency of all). It streams your mic up and plays the reply back; the
Mac does all the VAD/turn-taking. Measured ~2.4s to first word over Tailscale.
Auth: it mints the same short-lived ticket the website uses, from
`JARVIS_TOKEN`. This is the daily-driver face.

### Face C — the website (Jonny)
A small Next.js app deployed on **Vercel** (repo: `github.com/singafranci02/jonny`,
the whole Jarvis brain lives inside it under `jarvis/`). It is a **thin
client**: every request is forwarded to the Mac. It holds no AI itself.

- You open the site, enter a **password** (`lib/auth.ts`, `middleware.ts`).
- You click the glowing orb and talk. Your voice is recorded in the browser,
  sent to the Mac's Whisper, and the Mac's reply is streamed back and spoken
  **in the Mac's own voice**.
- It reaches the Mac through a **tunnel** (a permanent public URL that points
  at your Mac — see §7). The browser never sees the secret token; the Vercel
  server holds it (`lib/brain.ts`).
- Voice-first: no transcript on screen unless you press "show text".

The website's API routes (`app/api/*`) are pure proxies to the brain:
`chat-stream`, `stt`, `tts`, `profile`, `research`, `chat`.

### Face D — Siri on the iPhone (Action button or "Hey Siri, Jarvis")
One press of the Action button, or "Hey Siri, Jarvis", with no app to open.
It works on a locked phone, with AirPods, in the car and on the Watch.
- **How it works:** a Shortcut named Jarvis:
  1. dictates, and stops after a short pause,
  2. POSTs `{"text": …}` to `/siri` over the ngrok tunnel,
  3. fetches the reply's `audio` (an mp3, kept 10 minutes) and plays it.

  Then it stops. It only listens again when her reply ends with a question,
  because a reply without one carries `"end": "yes"`. "That's all", "stop",
  "thanks" and "bye" end it without reaching the model.
- **Her voice:** Kokoro `bf_emma`, a warm, mature British woman
  (`config.yaml` `siri.voice`; `tts.lang_code` must stay `b`). She's
  synthesised on the Mac. Siri's own voice is never used.
- **Her personality:** the Siri channel note (`LifeService._note`) makes her
  an older Englishwoman with dry wit, a little cheeky, with the odd "love".
  She answers in one short sentence and asks a question only when she
  can't act without his answer.
- **One conversation:** each turn is the same text conversation as Telegram
  (`LifeService.chat(text, "siri")`), so the history and memory are shared.
  Texting Jarvis on Telegram is the typed version of the same chat.
  `src/life/siri.py` strips any leftover emoji, bars and markdown before
  the reply is voiced.
- **Slow answers:** if a turn takes longer than 40 s (Siri gives up at about
  a minute), she says she's still working and the reply goes to Telegram.
- **Its own key:** `SIRI_TOKEN` in `.env` opens `/siri` and its audio and
  nothing else, so the main `JARVIS_TOKEN` never goes on the phone. To revoke
  it, change the value and rebuild the Shortcut.
- **The Shortcut:** it is generated on the Mac (plist), signed with
  `shortcuts sign --mode anyone`, and sent to the phone. Its actions are:
  - Repeat
  - Dictate Text (After Short Pause)
  - Get Contents of URL (POST JSON, `Authorization: Bearer <SIRI_TOKEN>`)
  - Get Dictionary Value `audio` → Get Contents of URL → Play Sound
  - Get Dictionary Value `end` → If it has any value → Stop

---

## 3. What happens in one voice turn (the pipeline)

This is the core loop, borrowing the streaming pattern from the fastest
open-source voice assistants (GLaDOS, RealtimeVoiceChat):

```
you speak
   │
   ▼
[1] STOP DETECTION   — it notices you went quiet (~0.6s of silence)
   │
   ▼
[2] TRANSCRIBE       — Whisper turns your audio into text  (~1s, on the Mac)
   │                    Mac face: large-v3-turbo | web face: distil-small.en
   ▼
[3] UNDERSTAND       — is this small talk? simple? hard? research?  (router)
   │                    → gathers profile + relevant memories + relevant notes
   ▼
[4] THINK            — the right model writes a reply, streaming word by word
   │                    simple → Haiku (cloud, fast) | hard → Sonnet 5
   │                    offline → qwen3 (local)   | + tools if needed
   ▼
[5] SPEAK            — each finished sentence is turned to speech (Kokoro)
                        and played WHILE the rest is still being written.
                        If nothing's ready within ~0.9s it says "one sec".
```

**Why it feels like a conversation:** steps 4 and 5 overlap. It starts
speaking the first sentence before the whole answer exists. Measured: a
greeting starts talking in **under 2 seconds**.

Code: the turn logic is `Session.turn` in `src/main.py`; the streaming
voice endpoint is `/chat_stream` in `src/server.py`.

---

## 4. The brain — how it decides & thinks

### The router (`src/llm/router.py`)
Every message is triaged cheaply, before any model runs:
- **Small talk** ("hey", "thanks") → answered directly, **no** notes or
  memories injected (this is what stopped it dragging your projects into
  every hello).
- **Simple** (short, no tool-words) → **fast path**: skips the tool
  machinery and trims history, so it answers quickest.
- **Hard** (code, analysis, long) → routed to Claude Sonnet 5.
- **Research** ("research X", "look into Y") → the research pipeline (§6).

### The model tiers (`config.yaml` → `llm.tiers`)
The assistant is **provider-agnostic** — each tier names a provider + model,
swappable by editing one file (`src/llm/__init__.py` dispatches):

| Tier | Runs on | Used for |
|---|---|---|
| `default` | Claude **Haiku 4.5** (cloud) | everyday turns — fast, cheap |
| `fallback_local` | **qwen3:8b** (local, free) | auto-used if the cloud fails / offline |
| `hard` | Claude **Sonnet 5** (cloud) | code, multi-step reasoning |
| `research` | Claude **Sonnet 5** (cloud) | writing cited reports |
| `summarize` | **qwen3:8b** (local, free) | distilling web pages during research |

Backends: `anthropic_client.py`, `ollama_client.py`, `openai_compat.py`
(escape hatch for DeepSeek/Qwen-cloud/etc.), all behind one interface in
`base.py`.

### Tools — the agent loop (`src/tools/`)
When a question needs live facts, the model calls tools, and the loop feeds
results back until it can answer (max 5 rounds):
- `web_search` — DuckDuckGo, and it **auto-reads the top 2 pages** so it
  answers from real content, not just snippets (`tools/web.py`).
- `fetch_page` — read a specific URL.
- `get_datetime`, `calculate` — time and exact maths (`tools/local.py`).
- `search_memory`, `remember`, `search_knowledge` — its own stores
  (`tools/stores.py`).
- `deep_research` — kick off a background research job.

---

## 5. How it knows *you* (three separate stores)

This is the part that makes it not-generic. Three distinct things:

1. **Profile — "About Me"** (`src/profile.py`, `data/profile.md`)
   A short text *you hand-write and edit* (from the website's About page or
   the file). Bio, current projects, preferences, how you like to be spoken
   to. Injected into (almost) every turn. This is the steering **you
   control**. *Filling this in is the single biggest quality upgrade you can
   make.*

2. **Memory — facts it learns** (`src/memory/`, powered by Mem0)
   After each conversation, a cheap model quietly extracts durable facts
   ("sister's birthday is Oct 12") and stores them locally. Before a turn, it
   pulls back *only strongly-relevant* ones (weak matches are filtered out —
   that was the "why is it always about Mareluna" fix). Manage with
   `make memory ARGS="list"`.

3. **Knowledge — your documents** (`src/knowledge/`)
   Drop `.md`/`.txt`/`.pdf` files in `knowledge/`; they're chunked, embedded
   locally, and stored in a vector database. Relevant chunks are pulled into
   answers with the **source file named**. A file-watcher re-indexes
   automatically. Manage with `make ingest`.

Memory and knowledge embeddings run on **Ollama locally** (`nomic-embed-text`)
— free and private. Only the main chat/research calls go to the cloud.

---

## 6. Deep research (`src/research/pipeline.py`)

"Research the best X" triggers a multi-step job, designed to be cheap:

```
PLAN      Claude breaks the topic into 3-5 search angles
          (aimed at YOU — your profile + memories shape the plan)
   ▼
GATHER    for each: web search → open pages → a LOCAL model distills
          each page to notes  (this step is free — no cloud tokens)
   ▼
WRITE     Claude writes a cited markdown report from the notes
   ▼
SAVE      lands in knowledge/research/ → auto-indexed, so future
          questions can answer from it. You get a 2-3 sentence spoken summary.
```

In voice mode it runs in the background: it says "on it", you keep talking,
and it announces the summary when done. CLI: `make research ARGS='"topic"'`.

---

## 6b. Life HQ — Jarvis as the main agent (`src/life/`)

Jarvis is also the head of a personal organiser. Behind him sits one **area
agent** per part of life: Work, Projects, Fitness, Health and Life (defined
in `config.yaml` → `life.areas`). Each area agent has more context about its
area than Jarvis carries in every turn:

- **its folder** in the main folder, `iCloud Drive/Jarvis/<Area>/`. The
  workspace now lives in iCloud, so it is the same on every Mac. Its file
  tools are confined to that folder, which holds documents only: old
  versions go to the main folder's `_trash/<Area>/`, in the same subfolders
  as the file (Jarvis's own tools use the same layout, so all versions of a
  file end up side by side). Subfolders are named in Title Case by topic.
- **a `CONTEXT.md` brief**: goals, routines, people, dates. It is read before
  every task, and the agent adds what it learns.
- **that area's reminders, tasks, goals, notes and logs.**

```
you (Telegram / voice / website) ──► Jarvis ── delegate (parallel) ──► area agents
                                       │                                   │
                       life_* tools    ▼                                   ▼ files
                         data/life.db (SQLite)           iCloud Drive/Jarvis/Work, Projects, ...
```

- **Delegation** (`src/life/agents.py`): Jarvis's `delegate` tool runs an
  area agent, its own Messages-API tool loop on Opus 5.5 (tier `area`, the same model as Jarvis),
  and returns its report. Several delegations in one turn run in parallel.
  Each run is logged with its cost in `data/life_agents.log`.
- **Projects: folder, brief, tracker.** A board project (kind `project`) can
  have a tracker: tasks whose `parent_id` is the project (`life_add_item` with
  `project`), shown on its Telegram card, where a tap ticks one off. Delegating
  with `project` gives the area agent that project's own folder
  (`<Area>/<Project>/`, created with a `CONTEXT.md` brief the first time), its
  brief and its tracker, and the agent works there and keeps them current.
- **The coach** (`src/life/coach.py`): a program to follow, not just a
  log. Six taps (🏋 Train) set goal, lifting days, runs, equipment,
  experience and session length; it picks a split (full body, upper/lower,
  push/pull/legs) and places runs around it. 4-week blocks (reps in reserve
  3/2/1, then a deload week). Lifts progress by double progression per
  exercise (✓ hit / ⤴ easy / ↓ missed taps, ⚖ sets the weight, Finish
  applies it). Run time builds 10%/week from his real Strava average, with
  paces from his own runs. Readiness (last night's sleep, mood,
  7-day vs 28-day load ratio) swaps or trims sessions. The weekly review
  compares his weight trend with the goal's rate and moves the calorie
  adjustment `fuel_targets` uses. Tables `coach_sessions`, `coach_lifts`.
  **His own program** (`coach_program`, profile `program`): days of
  library exercises with sets, a one-line note (supersets, the short
  version), on his weekdays (`lift_weekdays`) with his runs (`run_kinds`);
  templates `c0`, `c1`... replace the built-in split, and progression,
  blocks and readiness work the same. Re-running the 6-tap setup keeps it
  while the number of days still fits.
- **The lean goal** (`src/life/lean.py`): one % for how far he is toward
  a target body fat (default 11%), and one for how well the day served it.
  A body scan (InBody, DEXA; `body_scan_add`, settings `body_scans`) anchors
  it: goal % = fat lost since the first scan over the fat to lose while
  keeping his lean mass. Between scans the fat is estimated from the 7-day
  average weight (85% of a loss counts as fat) blended with the waist (the
  change in relative fat mass, 64 - 20 x height / waist, applied to the
  scan). Day % = protein 30, eating 30, training 20, sleep 10, salt and
  alcohol 10. Input is about 30 seconds a day inside messages he already
  gets: the morning brief (`buttons: weigh-in`) carries one-tap weight
  buttons around his last weight (Sundays a waist row) and today's
  targets; the evening check-in (`buttons: daily-log`) carries five rows
  whose taps update the score line in place (`ln:` callbacks). Meals he
  texts, says or photographs are estimated by Jarvis and logged with
  `meal_log` (`protein_g`, `kcal` logs) and pre-tick the evening rows.
  Calorie targets come from the scan's BMR (x 1.4 on a rest day, 500
  under on a cut, +300/+500 on training/hard days, plus the coach's
  adjustment); protein 2.6 g per kg of lean mass. `fuel_targets` uses the
  same scan. No model calls. The bar he sees is **Physique %**: Lean (the
  goal %) 50%, Strength 30% (his chest and arm lifts' estimated 1-rep max,
  Epley, from `coach_lifts` history, against +10%), Engine 20% (longest run
  in 3 weeks against 75 min), averaged over the parts with data and drawn
  as ▓▓▓░░░░░░░. **Usual meals** (settings `usual_meals`, tool `usual_meal`):
  his routine meals; `assume` ones (his weekday breakfast) count on their
  days without being logged, unless he logs that slot (`meal_log` slot,
  stored as a `[slot]` prefix on the note). Tools: `lean_status`,
  `meal_log`, `usual_meal`, `body_scan_add`, `lean_goal` (Jarvis and the
  Fitness agent).
- **The Train app** (`src/life/trainapp.py`, page `app/train/page.tsx` on
  the website): a Telegram Mini App for the gym. 📝 Log in the app on the
  🏋 Train card (a `web_app` button, config `life.train_app_url`) and the
  chat's menu button (`setChatMenuButton` at start) open
  jonnybot.xyz/train inside Telegram. He types the weight and reps per set;
  `outcome()` turns them into what the ✓/⤴/↓ buttons give (every set at the
  target: hit; all two or more over: easy; any set under: missed; fewer
  sets than planned: no change), and a different weight becomes the lift's
  weight (not in a deload week), so progression is unchanged. Sets are kept
  in `coach_sets`. Finish (Telegram's main button) runs `coach.finish` and
  posts the summary in the chat. The page also shows the week (tap a day to
  log it late), his lifts, the Physique bar and takes a weigh-in. Auth: the
  page isn't behind the site password; the website's `/api/train/*` proxy
  forwards Telegram's signed `initData`, which the Mac verifies against the
  bot token (`verify_init_data`) and the owner's account, on top of the
  usual bearer token.
- **His plan as PDFs** (`src/life/plandoc.py`): "Workout plan.pdf" and
  "Eating plan.pdf" at the top of the coach's area folder (Fitness), so the
  Files app on his phone has them next to `Body Scans/`. Each is printed
  by headless Chrome (a throwaway profile, never his own) from the plan
  document he and Jarvis edit (`Training/program.md`,
  `Nutrition/eating-plan.md`) plus a shaded live section: where he is
  against the lean goal and this week's sessions (with his working weights
  once there are any), or his targets for each kind of day. A PDF is
  rewritten only when its content hash (settings `plan_docs`) changes;
  the scheduler checks nightly after 3am (`plan_docs_last`). `/plan` or
  📄 Plan in 🏋 Train (`cp` callback) sends both plus the newest scan
  (`send_document`, multipart). Lists keep his own numbering ("2. Bench ⟷
  3. Row", then "4."), so "short on time: 1-4" stays right. Never edit the
  PDFs; edit the .md files.
- **Strava** (`src/life/strava.py`, ported from MacroClaw): `/strava` on
  Telegram links an account (OAuth to a localhost address that is pasted
  back); activities then sync every 30 minutes into Fitness `workout` logs,
  once each (`logs.ref`). `training_load` (per-day minutes, distance,
  0-10 intensity, long runs, week-on-week trend) and `fuel_targets`
  (calories and macros by training day) go to Jarvis and the Fitness agent.
  Only activity summaries are fetched. Tokens are in `data/strava.json`, outside
  `life.db`, so they stay out of the iCloud backups.
- **His other projects** (`src/life/sources.py`): a private list in
  `data/project_sources.yaml` (gitignored; format in
  `project_sources.example.yaml`) names his project folders and GitHub repos.
  `project_list`, `project_activity` and `project_read` read them, never
  write: Jarvis sees all, each area agent only its own area's. Spreadsheets,
  PDFs and Word files come back as text. `.env` files, keys and credential
  files are refused, and key-like strings in any text are masked. GitHub goes
  through the `gh` CLI's own login.
- **Where things are: the index** (`src/life/index.py`). One index covers
  everything Jarvis and the agents can read: the Jarvis folder and every
  project folder and repo, including the text inside documents,
  spreadsheets, PDFs, slides, notes and code. It exists because agents used to
  hunt folder by folder. One question about a contract spent all its tool
  rounds opening one folder, then the folder inside it, then the next, and
  never answered. There are three tools:
  - `find` searches all of it in one call, plus the board, reminders, logs,
    past agent reports and, for Jarvis only, the chat. It returns the best
    files, the matching lines, and the exact `project_read` or
    `ws_read_file` call to open each, including which part of a long file.
  - `map` gives an outline of a place: folders, file counts, dates, titles and
    notes. Each area agent also gets **WHERE THINGS ARE** with every task: its
    own folder, one line per project it can read, and the full map of any
    project the task names.
  - `map_note` lets an agent leave one line on a file or folder its name
    doesn't explain. Find searches notes and map shows them. A note is
    flagged when the file changes after it, and dropped when the file goes.

  Each agent sees only its own area. Wrong paths in `project_read` come back
  with the closest real ones.

  The index makes no model calls. It lives in `data/index.db` (SQLite FTS5,
  porter stemming), which can be rebuilt at any time, is never backed up and
  is never in git. Refreshes are incremental: a file is read again only
  when its size or date changes.
  - The first build runs on start (about 40s for 15 places and 1,800 files).
  - After that, the scheduler refreshes it every 10 minutes.
  - The Jarvis folder is re-checked before a search if it is over a minute
    old.
  - GitHub-only repos are re-checked every 6 hours. Only their file list and
    their docs (README and nearby .md files) are indexed, not their code's
    text.

  Secret files are never read, and key-like strings are masked. Document
  reading (`src/tools/documents.py`) is shared, so a hit's "part 2" is the
  same part 2 the reader shows.
- **Mac jobs: Claude Code does the work on the Mac** (`src/life/mac.py`).
  Jarvis can read files, but can't change code or run things. `mac_task`
  hands that kind of work to Claude Code, the CLI on the Mac mini. It runs
  unattended in the project's folder, then reports back on Telegram:
  - **Folders it can work in:** any project in the sources list that has a
    local folder, plus `jarvis` (this code), `folder` (the iCloud folder) and
    `mac` (the home folder).
  - **Starting:** a job Jarvis proposes waits for a ▶ Start tap, unless his
    message asked for it outright. `/mac project: task` starts one at once,
    and `/mac` lists the jobs.
  - **While it runs:** one card shows the live steps and a ■ Stop button.
    When the job ends, the summary arrives as a reply to that card.
  - **Follow-ups:** replying to the card or the summary continues the same
    Claude Code session. Each job is an ordinary Claude Code session, so
    `claude --resume <id>` in its folder opens it on the Mac too.
  - **Limits:** auto permission mode with nobody to answer prompts. A deny
    list blocks git push, `make push`/`install-*`, launchctl, sudo,
    osascript and more, and a brief says to leave changes local and
    uncommitted. One job runs per folder (two at most overall), and a job is
    stopped after 60 minutes.
  - **Account:** the CLI uses his Claude sign-in, never Jarvis's API key,
    and the job's environment carries none of Jarvis's keys.
  - **Restarts:** jobs are detached from the server, so a restart doesn't
    stop them. The new server picks them up again from `life.db` and
    `data/mac_jobs/<id>.jsonl`.
- **Gmail, Calendar and Drive, for any number of Google accounts**
  (`src/life/google.py`). One Google sign-in per account covers all three.
  - **Setup:** a Google Cloud OAuth client of type Desktop app goes in
    `.env` as `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`. The app must be
    published ("In production"); in Testing, Google ends every sign-in
    after 7 days.
  - **Adding accounts:** `/google` sends a Connect link. He signs in, then
    pastes back the address of the page that won't load
    (`http://localhost/?…code=…`), the same as for Strava. Each account is
    added the same way, and `/google remove <account>` takes one off.
  - **Storage:** tokens are kept in `data/google.json` (owner-only), never
    in `life.db` or the backups. The code calls Google's REST APIs over
    httpx, with no Google libraries.
  - **Tools (Jarvis only):** `gmail_search`, `gmail_read`, `gmail_draft`
    (drafts only: nothing is ever sent), `gmail_update` (archive, read,
    star), `calendar_events`, `calendar_add`, `drive_search` and
    `drive_read`. Searches cover every account unless one is named, and
    every result says which account it came from.
  - **Lost sign-ins:** if one account's sign-in ends, its results say so and
    the other accounts still answer.
  - **Morning brief:** it adds today's events and up to 3 emails that need
    him.
- **Voice notes, photos and files on Telegram** (`src/life/media.py`):
  - A voice note is transcribed on the Mac with the same faster-whisper
    model as `/stt`, then handled exactly as if he'd typed it.
  - A photo or file is first saved to `Inbox/Telegram/` in the Jarvis
    folder.
  - A photo goes through one vision call on the `hard` tier, which says
    what it is and copies out its text. HEIC or oversized images are
    converted with macOS `sips` first.
  - A file's text is read with `documents.py`.
  - Jarvis then gets the photo description or file text, with his caption,
    and acts on it: a reminder, a calendar event, a log entry, or moving
    the file to the right area folder.
- **Memory that survives restarts** (ideas from LangGraph, without the
  library): each area agent's runs are recorded in `agent_runs` as they
  happen (task, every verified change, report), and the agent sees its last
  3 with each new task, so follow-ups continue its earlier work. A run cut off
  by a restart shows as cut off, with what it had already changed. The
  Telegram chat thread is rebuilt from the `messages` table on start. A reply
  or check-in that a restart cut off is run again once on start (within 20
  minutes for a reply, the check-in's catch-up window for a check-in).
- **Data** (`src/life/store.py`): reminders, tasks/goals/notes and logs live in
  `data/life.db`, a local SQLite file. It is never put in iCloud, because a
  synced live database corrupts; a nightly copy goes to `Jarvis/_backups/`.
  The `life_*` tools (`src/life/tools.py`) read and write it; area agents get
  copies locked to their area.
- **Telegram + scheduler** (`src/life/service.py`, inside `make serve`): the
  Mac long-polls the bot, so no webhook is involved, and only the owner's
  chat id is answered. It does three things:
  - Text turns use their own conversation and the `coordinator` tier (Opus 5.5).
  - Due reminders are sent every 20s with Done / +1h / Tomorrow buttons.
  - Check-ins run at 07:30, 21:00 and Sunday 19:00; the Sunday review
    delegates to every area agent.
- **Website** (`src/life/api.py` → `/life/*`): the Jonny dashboard and Setup
  page read and edit this data through the same token and tunnel.
- **Ops:** `make life` (status), `make life ARGS=folders|today|test-telegram|backup|python-path`,
  and `make test`. iCloud Drive is privacy-protected: the background service
  needs Full Disk Access for its `Python.app` (`make life ARGS=python-path`
  prints it). Without it Jarvis still starts, and only the file tools report
  the problem. Run the server with the Telegram token on one machine only,
  because a second poller backs off with a "conflict" status.

---

## 7. Where it lives & how it stays on (hosting)

Everything runs on the **Mac mini**, which is always on. Three background
services start themselves at login (macOS LaunchAgents in `scripts/`):

| Service | What it is | Install |
|---|---|---|
| `jarvis-web` | the brain as an HTTP server (`src/server.py`, port 8765) | `make install-web` |
| `jarvis-tunnel` | ngrok — the permanent public URL to the Mac | `make install-tunnel NGROK_URL=…` |
| `jarvis-watchdog` | restarts the brain within ~60s if it wedges (`src/ops/watchdog.py`) | `make install-watchdog` |
| `jarvis` (optional) | always-on `make voice` mic loop | `make install-agent` |

**Never silently dies.** Each LaunchAgent has `KeepAlive` (SuccessfulExit
false) so launchd restarts a crash immediately — verified: a `kill -9` on the
brain recovered in 16s. The watchdog is a second layer for a process that's
alive but wedged. For the Mac itself, `sudo ./scripts/mac-liveness.sh` stops
it sleeping and makes it power back on after an outage (plus one manual
Energy-settings click the script explains). Check everything with
**`make doctor`** (green/red per component) and **`make status`** (where to
reach it). The health endpoint (`GET /health`) reports brain/ollama/models/
uptime and feeds both.

**The tunnel:** Vercel (cloud) can't reach into your Mac directly, so ngrok
gives the Mac a fixed public address (`…ngrok-free.dev`). Vercel is
configured **once** with that URL + the shared token, then never again.
Audio is sent as compressed MP3 so bandwidth stays tiny (~30KB/reply).

> **Note:** these LaunchAgents run with `ProcessType=Interactive` — this
> matters. Without it macOS throttles the brain's CPU as a "background" job
> and turns take 5-10× longer. That single flag was the biggest speed fix.

**Security:** the website is password-gated; the Mac's HTTP server requires a
secret bearer token (`JARVIS_TOKEN`, in `.env`, matched on Vercel). The
browser never sees the token — only Vercel's server does.

---

## 8. Speed — where the time goes

Measured warm, on the 16GB Mac:

| Stage | Time |
|---|---|
| you stop → it notices | ~0.6s |
| transcribe your speech | ~1s |
| think → first spoken word (simple, Haiku) | ~1.5–3s |
| **total: you stop → it talks** | **~3–4.5s** (ack bridges at ~0.9s) |

Key tricks in place: model kept warm in memory (cold load is ~30s, avoided),
the CPU-throttle flag above, streaming sentence-by-sentence, a fast path that
skips tools, terse replies that finish sooner, and pre-made "one sec" clips.

**The next big speed step (researched, not yet built):** stream the
microphone over a websocket so transcription happens *while you talk* instead
of after you stop — the ~500ms approach from
[RealtimeVoiceChat](https://github.com/KoljaB/RealtimeVoiceChat). That would
remove most of the remaining ~1.5s.

---

## 9. What it costs

Everything is free except the cloud chat calls:
- Speech-in, speech-out, memory, knowledge, embeddings, research page-reading,
  the local fallback model — **all $0**, run on the Mac.
- Cloud model (Haiku for everyday, Sonnet 5 for hard/research) — roughly
  **$2–4/month** at heavy personal use.
- Tunnel + website hosting (ngrok free + Vercel free) — **$0**.

Want it fully free? Point the `default` tier back at `ollama / qwen3:8b` in
`config.yaml` — everything keeps working, replies are just a couple seconds
slower.

---

## 10. File map (quick reference)

```
Jarvis/  (the brain)
  config.yaml            EVERYTHING tunable — models, voice, timing, thresholds
  prompts/system.md      the persona (terse, British, straight to the point)
  src/
    main.py              the turn loop + Mac voice loop + warmup
    server.py            HTTP brain for the website (/chat_stream, /stt, /tts…)
    llm/                 tiered models (haiku/sonnet/qwen), router, tools loop
    tools/               web_search, fetch_page, datetime, calculate, memory…,
                         documents.py (PDF/Word/sheet/slides as text, in parts)
    stt/                 speech-in (faster-whisper) + mic-test diagnostic
    tts/                 speech-out (Kokoro voice, macOS `say` fallback) + streamer
    memory/              Mem0 store + CLI (facts it learns)
    knowledge/           your documents → vector DB + file-watcher
    profile.py           the editable "About Me"
    research/            plan → gather → cite → save pipeline
    life/                Life HQ: area agents + delegate, reminders/tasks/logs (SQLite),
                         Telegram polling, scheduler + check-ins, /life/* API, `make life`,
                         index.py (find/map/map_note: where everything is)
                         mac.py (mac_task: Claude Code jobs on the Mac, from Telegram)
                         google.py (Gmail/Calendar/Drive, several accounts), media.py (voice/photos/files)
                         lean.py (the lean goal: body scans, goal % and day %, meal_log)
                         plandoc.py (workout and eating plan PDFs in the Fitness folder, /plan)
                         trainapp.py (the Train app: a Telegram Mini App to type in sets, /life/train)
                         siri.py ("Hey Siri, Jarvis": spoken turns of the Telegram chat, /siri)
  tests/                 `make test` (no network): the life organiser + turn-loop hooks
    context.py           assembles profile + memories + knowledge into the prompt
    wakeword/            "hey jarvis" gate + conversation window
    audio/echo.py        stops it hearing its own voice
  clients/voice_cli.py   native voice client (make talk) — fastest face
  src/ops/               watchdog + doctor/status
  scripts/               LaunchAgent files, ngrok tunnel, mac-liveness.sh

jonny/  (the website — same repo, deployed on Vercel)
  app/page.tsx           Life HQ dashboard (reminders, tasks, areas, Ask Jarvis)
  app/talk/page.tsx      the orb + voice-first UI
  app/setup/page.tsx     what's connected: Mac, iCloud folder, Telegram, check-ins
  lib/life.ts            client for the Mac's /life/* API
  app/about/page.tsx     edit your profile
  app/api/*              thin proxies to the Mac brain
  lib/brain.ts           holds the token, forwards to the Mac
  lib/auth.ts            password gate
```

---

## 11. Everyday commands

```sh
make voice        # talk to it on the Mac
make chat         # type to it
make research ARGS='"best e-ink tablets"'
make memory ARGS="list"          # see what it remembers
make ingest                      # re-index your documents
make mic-test                    # diagnose the microphone
make install-web                 # brain auto-starts on login (for the website)
```

That's the whole system as it stands.
