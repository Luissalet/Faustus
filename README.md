<p align="center">
  <img src="assets/branding/faustus-wordmark.png" alt="Faustus" width="300">
</p>

<p align="center">A self-hosted AI workstation for local models, cloud providers and agent teams.</p>

<p align="center">
  <a href="README.es.md">Español</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#what-you-can-do">Capabilities</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="website/setup.md">Setup guide</a>
</p>

![Faustus Studio](assets/screens/studio.png)

## What Faustus is

Faustus brings chat, coding agents, research, writing, image and video workflows, voice, and project knowledge into one workspace. It is a personal [Odysseus](https://github.com/odysseus-dev/odysseus) fork, with a Python/FastAPI backend and a React/TypeScript interface (Studio).

Use local models through Ollama, llama.cpp and other OpenAI-compatible servers, or connect cloud APIs. Configure an orchestrator and its specialist agents inside a conversation. Keep work, sources, generated files and project context together, and see what is running rather than guessing whether a model has frozen.

Local-first means you choose where inference happens. Cloud APIs and authenticated official clients use their provider's billing or subscription quota; local inference uses your own hardware. Selecting a remote provider sends it the context needed for that request.

This page is the overview. [FAUSTUS.md](FAUSTUS.md) describes capabilities in detail, and the API and design documents live under [docs/](docs/).

## Quick start

Install Docker and Docker Compose, then:

```bash
git clone https://github.com/Luissalet/Faustus.git
cd Faustus
cp .env.example .env
docker compose up -d --build
```

On PowerShell, use `Copy-Item .env.example .env` instead of `cp`.

Open **http://localhost:7000**. Set `APP_BIND` and `APP_PORT` in `.env` to change the Compose host address or port. On first setup, set `ODYSSEUS_ADMIN_PASSWORD` in `.env` or find the generated password in `docker compose logs odysseus`. Compose includes the search and vector-store services. Connect a language model separately.

1. Connect your model server in Settings or Cookbook. For Ollama running on the Docker host, configure its reachable address using the [setup guide](website/setup.md).
2. Create a project and attach the files, documents or sources it should know.
3. Start a conversation. Choose **Chat** for conversation or **Agent** for tools and actions.
4. Use **Activity** to follow running conversations, workflows, renders and approvals.
5. Add image/video engines, voice services or external agent clients when you need them.

On Windows without Docker, `Start-Faustus-Desktop.bat` opens the desktop app and `Start-Faustus.bat` starts the server and opens Studio in a browser. Both prepare missing dependencies on first run, default to port `7000` and accept `-Port` to change it. The web launcher also accepts `-NoBrowser`. See the [setup guide](website/setup.md) for native installation, GPU setup, HTTPS and environment configuration. Back up the data directory before upgrades. In a source checkout it defaults to `data/`. Set `APP_DATA_DIR` for Compose or `ODYSSEUS_DATA_DIR` for native runs to move it.

## What you can do

### Chat and a persistent workbench

- Open connected apps and live project canvases in the App tab beside a conversation, work on the same canvas as the agent and undo its source edits. The `app_dock` MCP server offers `app_open`, `app_view` and `app_act`.
- Ask for a small app with a sentence: a laundry counter, a wheel with your recipes, a scoreboard for tonight's game. Faustus makes it, tries it and gives it to you working in the conversation. Saved, it opens in its own window, on the Desk of the Hub and on the phone, keeps its data, also without a network, and reads and writes in your other apps. Changing it is asking for it, with versions and a way back, and «note a coloured wash» writes in it without opening it. See [mini apps](docs/api/miniapps.md).
- Switch between local and API models per conversation; connect cloud providers through a guided setup that tests the connection. **Free models only** in the picker keeps what costs nothing per token (`GET /api/models?free_only=true`).
- Paste screenshots, upload attachments and reference workspace files with `@`.
- What Faustus touches opens beside the conversation in its side panel: data as a table, a page or a picture as it looks, code with what changes, a 3D piece you can turn. Changes come with their reason and are kept, discarded or undone one by one, those the apps propose included. See [beside the talk](docs/ui/beside.md).
- Annotate a plan, a Markdown or HTML file, a document or a local page served live from `localhost`, and send every note to the agent as one message (`/anotar`). Review uncommitted changes or a branch diff with notes per line and a reading order in chapters (`/revisar`).
- Leave a conversation while the server keeps its turn running, with its queue position, tool use and approvals in sight, and with a turn that waits for the model told from one that works; after a disconnect Studio reconnects and replays what it missed.
- Stop an answer with Esc and go on later from where it stopped. While Faustus works, steer it with Enter or queue the next message with Alt+Enter, where you can edit it, take it out or send it at once.
- Branch a side thread from any passage and wire references, documents and notes into a turn.
- Go on with a long conversation without your model server reading it again: what a chat has in front stays the same from turn to turn, and a chat the server had let go of is read while you start to write.
- Read a long answer or tool output at five levels of detail with a slider or the keys 1-5, and open the original of any fragment (`text_fold` MCP server).
- Search and navigate with **Ctrl+K**. English and Spanish, themes, density, adjustable text and reduced motion. Mermaid diagrams are drawn in the reply.
- Dictate by holding `Ctrl+Space` and letting go to transcribe. A short press keeps recording until the next one, and Esc discards it.
- Talk to every app of the family with **Ctrl+Alt+H**, or with «Talk to the apps» in the search: say it or write it, see which app each step goes to and what it will do, say yes to what changes something and undo it.
- Decide a waiting change from the keyboard: with the focus on it, J and K move, A keeps, X discards and Z undoes.
- Install Studio on a phone as a PWA with push notifications. Conversations, documents, notes and the calendar you have opened can be read without a network, and what you write there goes out when it is back. A link to a thing of another app goes to it when the computer is open to the phone (the Hub, System → Travel). On Windows, a floating quick-question window opens from any program.
- Work nobody typed stops when it keeps failing: a request of an app, a scheduled task or an unattended job with the same failure three times in a row gets an immediate answer instead of a model run, and runs again once its cause is fixed. Studio lists what stopped, why and what to do (`GET /api/stalled`, `stalled_requests`).
- Chats opened by apps, tasks and jobs are listed apart from yours and counted per app (`GET /api/sessions?origin=mine`, `GET /api/sessions/origins`). All of yours are listed after a restart; of theirs, the last hundred.

### Coding, tools and agent teams

- Define an orchestrator and its workers from the chat, choosing models, roles and tool restrictions. Delegate to child conversations with file ownership, progress, cancellation and steering, and give each way of delegating a name the coordinator can pick.
- Import instructions, memories, MCP servers, skills and agent definitions from Claude Code, Codex CLI and Cursor, with a preview and a re-sync.
- Use Council for blind first rounds, critique and synthesis across several models, with a designated executor for actions.
- Use skills, MCP servers, files, shell, browser and desktop control under the configured permissions. On Windows, desktop control works the controls of a window in the background when they allow it.
- Install procedures from a bundled skill library for engineering, research, planning, writing, marketing and interface design, with their licences credited. The `web_guidance` tool searches a local copy of the Chrome team's modern web guidance, and `explain-with-diagram` answers "how does X work" with a diagram inside the reply.
- Build a personal benchmark from rated conversations, compare models on frozen cases, and optimise prompt sections or skills with measured, reversible edits. See [improvement cycles](docs/api/improvement_cycles.md).
- In the [Dojo](docs/DOJO.md), run fixed exams with local models, review the attempts, teach lasting lessons and track grades by station. [Practical exams](docs/DOJO-PRACTICALS.md) give Faustus an errand in a practice house and mark what is left in its apps.
- Ask for something about your papers, accounts, people, recipes, house or presentations without naming the app: the turn starts with the tools of the apps the request is about, and an errand that crosses several is read back in each before the answer.
- Send [test users](docs/api/test_users.md) to your apps: somebody who has never seen one tries an errand in a throwaway copy. You get a short video of where they got stuck, a list of measurable faults and, when a tried change helps, a branch with it.
- Connect official command-line coding agents as workers, choosing subscription or API for each. Change the agent that works a conversation mid-thread, or pass it one task with "Hand off to…" and get the result back in the same thread. A thread can own a git worktree with its diff, commit, push and pull request (`thread_agents` MCP server).
- Watch each running turn as a loop of plan, act and observe, with the tool in flight, the steps taken, time and tokens, and a checklist for the kind of work.
- Drive Faustus from any AG-UI 1.0 client through `POST /api/agui`, or run unattended tasks in a container with [integrations/harbor](integrations/harbor/).
- Inspect tool evidence, syntax checks, project tests and review results. Shadow-git checkpoints give diffs and restoration without touching the project's own repository.
- Work with repositories from the Git panel, and track typed issues on a project board that agents can read and update.
- A model router picks a local or remote model per turn from measured speed and history, and never moves to a paid route without an explicit allowance. See the [router API](docs/api/model_router.md).
- Compare two saved MCP tool catalogues in **Settings → Tools → Tool footprint**: what was added or removed, schema changes and estimated tokens.

### Project knowledge and memory

- Projects hold files, documents, sources, objectives and instructions. The context engine retrieves, ranks and budgets material from them, the history and the memory, and shows what each turn was built from. **What was compacted** shows what a summary kept of the conversation. Compacting never deletes a message: the summary unfolds into the messages it covers, and search, export and forks still have them.
- The second brain is a markdown vault of notes and typed entities with wiki links, backlinks, dated relations and graph and galaxy views, synced both ways with the filesystem. What you ratify wins over what agents filed, and a review lists contradictions and expired content. Other agents use the same store through the `brain` MCP server. See the [brain API](docs/api/brain.md).
- Preview [grouped facts](docs/api/memory-pack-groups.md) from the learned rules, and [test memory retrieval](docs/api/bench.md#memoria-entre-sesiones) with fictional conversations.
- Past fixes (`recall_fixes`) are ranked by relevance and by how well they held.
- Search past chats by words, by meaning or both, with dates and people (`search_chats`), and the imported history of other assistants.
- Library → Family searches passages across the family, opens any `hoard://` address and saves a passage with its origin. It also lists the procedure examples other apps send, which can be compared, resumed and continued in a chat.
- The agent can search the family's central memory (`family_memory_search`) and cites it with links that open the owning app at the exact place. Each read of the brain, documents, memories and concepts can stay local, compare in the background with the central memory (`shadow`) or, for memories and concepts, be answered by it (`mopple`) with the local read as fallback.
- Keep a multi-step request as an assignment: every step has an expected result and its checks, it goes on after a cut without repeating a step, and a finished one can be the starting point of another.

### Research, documents and everyday work

- Research with source tracking, citation checks and report export; answers show source links beside their claims. [Read a dynamic page](docs/api/reach-browser.md) in one visit and check what changed.
- Work with Faustus on the same spreadsheet: formulas that fill the cells they need, filters by list, drop-downs, summaries that follow their data and charts, to and from `.xlsx`.
- Write and edit documents and export them as source files, HTML, PDF or DOCX. Research reports also export to Markdown, text and JSON.
- What it writes does not sound like a machine: before giving you a document or sending an email it looks for stock phrases and corrects them, twice at most, and if you have worked out your voice in the Hub it writes with it.
- Notes, tasks and calendars; email through IMAP/SMTP and calendars through CalDAV. Meeting notes from a recording, with decisions and action items.
- The night turn: at night Faustus picks up to three things you left half done, finishes them apart from your data, checks each piece and shows them in the morning to keep, discard or carry on. Say «do it tonight» about anything, also «turn it into slides, audio or video». Once a day it suggests joining two things. It gives way when you use Faustus and is switched off in **Settings**. See [the night turn](docs/api/night_shift.md).
- Agents read what you usually keep and discard in each place before changing it, learned by the Hub from your decisions.
- Scheduled tasks with time zones, run windows and a history of every run. See [scheduled tasks](docs/api/scheduled_tasks.md).
- Talk to Faustus from Telegram or from your own direct-message chat on X, and read and send in team chat services. See [channel connections](docs/api/channel_connections.md). Other agents read and write conversations through the `conversations` MCP server.
- Spotify playback, queue, search and library through your own developer app.

### Images, video and audio

- Plan and run approved ComfyUI recipes for images, reference editing and short video, and edit an attached image by describing the change. With several engines, renders are placed by availability, queue and capacity.
- Generated artifacts keep their recipe, seed, model licence and input digest. The server collects renders even with no chat open.
- Convert and resize images, extract audio, transcribe and subtitle local video.

ComfyUI is a separate service; model weights, custom nodes and their licences are not bundled. See [media recipes](config/media_workflows/) and the [workers documentation](website/fable-workers.md).

### Durable workflows

Compose triggers, conditions, waits, human approvals, media steps, script steps and stored reports on a canvas. The server advances started workflows and wakes timed steps, and a late result cannot overwrite a cancellation or a newer attempt. Script steps run in Docker with permissions bound to the exact code and command. See [script skill setup](docs/design/workflow-script-skills.md).

### Teaching a task

Do a task once and Faustus learns to repeat it. In **Teach a task**, or by saying «watch this» in the chat, Baird opens the page and watches you do it. Faustus then separates the data of that case from what is fixed, replaces the clicks with the app's own tool when there is one, and rehearses it with another case without saving anything. If it is right, you give it a name and ask for it in the chat or schedule it. Passwords are not kept. It also works in your own Windows programs, with **Displays on this PC** turned on in Baird. See [teaching](docs/api/teach.md).

### Procedures

What is solved three times the same way becomes a program with a check in every step. From then on a request that fits it is answered without a model, also from an app's panel, on a schedule or while the model is unloaded. If a step does not hold, the model goes on from there and what it does becomes the next version, tested against the earlier cases. The Procedures screen shows the steps in words, the tokens saved and the versions; you can edit, rehearse, turn off or go back. See [procedures](docs/api/procedures.md).

### Choosing the tools

With every app connected there are thousands of tools and a turn takes a handful. A small model chooses them in milliseconds, on the CPU, from the request, the messages before it, the app in front and what solved similar requests. The repository does not include it: Pygmalion trains it, and without one tools are chosen by words and descriptions. Settings → Tools shows it and lets you try a request. See [choosing the tools](docs/api/tool_router.md).

### Voice

A voice session with English and Spanish recognition, spoken replies, interruption and a reactive sphere, through the same conversation and permissions as typed input. Choose a browser, system or local voice, or the [shared voice service](docs/api/shared-voice.md). Natural dictation cleans fillers and spoken corrections and keeps the original text; on the Windows desktop app a global hotkey dictates into any program. [Voice notes](docs/ui/voice-notes.md) record or open audio from the chat and survive a disconnect. Boltagon recognises speech for the whole family; without it, Faustus uses local recognition, which can require [`requirements-voice.txt`](requirements-voice.txt). See the [voice guide](docs/design/voice-jarvis.md) and the [local voice API](FAUSTUS.md#api-de-voz-local).

### Agora

Projects have a shared space where agents take tasks, discuss, review work and record decisions, with roles and a task board. Each agent has a page for its activity, instructions, memory, routines and usage, and the changes it proposes to its own instructions wait for you. Follow, close or archive threads, pin messages and link to Brain pages with `[[Page]]`. Keep or discard production work in **Your pending decisions**; when sign-in is enabled that needs a current administrator session. See the [Agora API](docs/api/agora.md).

### Hoard apps

Faustus connects through plugins and MCP to a family of separate local apps (the Hoards): finance, links, people, data, design, model benchmarking, GPU clusters and others, each in its own repository. In Connectors, download one with a button or link a folder; the Hoard Hub starts apps on demand. An installed app gets its connector on its own: its tools stay listed while it is closed, and calling one opens it. When an app moves into another, its tools are listed once under the new home and the old names keep working. The App tab beside a chat pins apps and finds them by name or purpose.

Each app's skills are offered to the agent when that app is in play, and the [agent flows catalogue](docs/AGENT-FLOWS.md) lists their procedures. The presets in [plugins](plugins/) are copies of the apps' manifests; refresh them with `python scripts/sync_family_plugins.py --apps-dir <folder> --write`. How the panel inside an app edits, retries and gives up is in the [panel integration API](docs/api/hoard_copilot.md). Set `FAUSTUS_APP_DISCOVERY=0` to turn off app and cluster discovery in an isolated profile.

### Running on other machines

Faustus can use DGX Spark machines as its model backend. In **Settings → Sparks**, set the service address, make Sparks the default for new chats and choose a recipe. Administrators can start or stop a recipe through `POST /api/sparks/deploy`.

With the family's queue in front of the model, a turn you start goes in at once and the work nobody is waiting for is paused half way and goes on without losing a word. When a turn has to wait, the conversation says its place and time; with the model unloaded, it says so at once. A message from your phone counts as you.

The Hoard Hub can move the Faustus server from the PC to a DGX Spark and back, so it can be used from a phone or laptop with the PC switched off.

## Architecture

| Area | Code |
| --- | --- |
| HTTP application and persistence | [app.py](app.py), [routes](routes/), [core](core/) |
| Studio interface and state | [studio/src](studio/src/) |
| Desktop app | [desktop](desktop/) |
| Model transport and routing | [llm_core.py](src/llm_core.py), [model_router.py](src/model_router.py) |
| Context engine and second brain | [context_engine](src/context_engine/), [brain](src/brain/) |
| Worker dispatch and process supervision | [dispatch.py](src/dispatch.py), [external_worker.py](src/external_worker.py) |
| Council | [council](src/council/) |
| Durable workflows | [workflows](src/workflows/) |
| Media engines | [media_runs.py](src/media_runs.py) |
| Artifacts | [artifact_store.py](src/artifact_store.py) |
| Built-in MCP servers and plugins | [mcp_servers](mcp_servers/), [plugins](plugins/) |
| Regression and interface checks | [tests](tests/), [studio/checks](studio/checks/) |

Internal names such as `odysseus`, `ODYSSEUS_*`, existing API paths and storage keys are retained for compatibility. The product name is Faustus.

## Development and verification

Run these checks from the repository root with the project's Python environment and development dependencies described in [tests/README.md](tests/README.md).

```bash
python -m pytest
npm ci
npx tsc --noEmit
npm run build
python -m src.doctor
```

The suite covers owner isolation, persistence, concurrency, cancellation, migration, HTTP integration and headless interface checks. Hardware engines and account integrations need checks in their configured environment.

## Screens

<details>
<summary>Context wires, requirements and workflows</summary>

![Context wires panel over a conversation](assets/screens/studio-wires.png)

![Versioned requirements with evidence](assets/screens/requirements.png)

![Workflow canvas in structural simulation](assets/screens/workflows.png)

</details>

<details>
<summary>Activity, agents and automations</summary>

![Activity: task status and results](assets/screens/activity.png)

![Agents: worker setup](assets/screens/agents.png)

![Automations: active and paused tasks](assets/screens/automations.png)

</details>

## Security and data

Keep `AUTH_ENABLED=true` for any network-accessible deployment.
Keep `LOCALHOST_BYPASS=false` outside local development.

The managed Windows launchers bind to localhost and default to single-user operation without a login. Do not expose unauthenticated model, ComfyUI or internal service ports publicly. Keep credentials and private `data/` files out of Git.

Settings mask stored provider credentials. Protect `.app_key` in the data directory, which holds the key used to encrypt stored secrets.

Tool permissions, per-agent restrictions, approval gates, sandbox settings and process supervision are separate controls. External content can be marked untrusted. Faustus scans third-party MCP servers and imported skills as part of the approval flow.

See the [threat model](THREAT_MODEL.md), [security policy](SECURITY.md) and [setup security notes](website/setup.md#security-notes).

## Credits and licence

Faustus builds on [Odysseus](https://github.com/odysseus-dev/odysseus). See [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md) for additional credits, [CONTRIBUTING.md](CONTRIBUTING.md) for contribution guidance and [LICENSE](LICENSE) for **AGPL-3.0-or-later**.
