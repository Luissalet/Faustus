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

- Open connected apps and live project canvases in the App tab beside a conversation. Use the same canvas with the agent, and undo its source edits from the tab when available. The `app_dock` MCP server offers `app_open`, `app_view` and `app_act`.
- Ask for a small app with a sentence: a laundry counter, a wheel with your recipes, a scoreboard for tonight's game. Faustus makes it, tries it and gives it to you working in the conversation. Saved, it opens in its own window, on the Desk of the Hub and on the phone, keeps its data, also without a network, and reads and writes in your other apps. Changing it is asking for it, with versions and a way back. See [mini apps](docs/api/miniapps.md).
- Switch between local and API models per conversation; connect cloud providers through guided setup with connection testing. **Free models only** in the model picker keeps what costs nothing per token: every model served on this machine or network, and the `:free` variants of cloud gateways. Agents get the same list from `GET /api/models?free_only=true`.
- Paste screenshots, upload attachments and reference workspace files with `@`.
- What Faustus touches opens beside the conversation in its own shape: a chapter as a page, data as a table, code with what changes, a 3D piece turning. Proposed changes sit in their place with the reason in the margin, and are kept or discarded one by one from the keyboard (J, K, A, X, Z), those the apps propose included. See [beside the talk](docs/ui/beside.md).
- Keep files, outputs, sources, project context, agent activity and browser captures in a resizable side panel.
- Annotate the agent's plan, a Markdown or HTML file, a document or a local web page served live from `localhost` (hot reload included): select text or pick an element, leave comments, suggested changes, deletions and questions, and send them all back to the agent as one message (`/anotar`). Review uncommitted changes or a branch diff with notes per line and a guided reading order in chapters (`/revisar`).
- Leave a conversation while the server keeps its turn running. See queue position, current activity, tool use and approval requests. When a running turn is still available after a disconnect, Studio can reconnect and replay events after its last cursor. Stop and steering can target a specific turn.
- Stop an answer with Esc and go on later from where it stopped. While Faustus works, steer it with Enter or queue the next message with Alt+Enter, where you can edit it, take it out or send it at once.
- Branch a side thread from any passage and wire references, documents and notes into a turn explicitly.
- Go on with a long conversation without your own model server reading it again: what a chat has in front stays the same from turn to turn, what changes goes at the end, and when you start to write in a chat the server had let go of, it is read during those seconds instead of after you send.
- Read a long answer or tool output at five levels of detail (full, key sentences, key idea, one line per section, topics) with a slider or the keys 1-5, and open the original of any fragment. The `text_fold` MCP server offers `fold_text` and `fold_read`.
- Search and navigate with **Ctrl+K**. English and Spanish, themes, density, adjustable text and reduced motion.
- Install Studio on a phone as a PWA with push notifications, or open a floating quick-question window from any Windows app. On the phone, a link to a thing of another app goes to it when the computer is open to the phone (the Hub, System → Travel).
- Read Mermaid diagrams drawn in the reply, in the colours of the theme: copy or download the SVG, see the source, or open it full screen with zoom.
- Hold `Ctrl+K`, or the microphone of the top bar, and talk to the whole family: keep or discard what waits, note something, open an app, ask what is due. You see what was understood before anything changes, and one press takes it back. What is for Faustus lands in the composer.
- Dictate by holding `Ctrl+Space` (or the microphone) and letting go to transcribe. A short press keeps recording until the next one, and Esc discards it.

### Coding, tools and agent teams

- Define an orchestrator and its workers from the chat, choosing models, roles and tool restrictions.
- Delegate to child conversations with file ownership, progress, cancellation and steering. Named delegation routes (a name and a one-line description over a model, endpoint, effort, agent profile, tool category and skills) let the coordinator pick how each worker runs without seeing model ids.
- Import instructions, memories, MCP servers, skills and agent definitions from Claude Code, Codex CLI and Cursor, with a per-item preview and a re-sync that brings in what changed there.
- Use Council for blind first rounds, critique and synthesis across several models, with a designated executor for actions.
- Use skills, MCP servers, filesystem tools, shell execution, browser control and desktop control under the configured permissions. On Windows, desktop control reads a window by its title and works its controls in the background, without moving the pointer or changing the focused window when the control allows it.
- Install procedures from a bundled skill library for engineering, research, planning, writing, marketing and interface design, with their licences credited. Eleven skills form a startup fundraising sequence. Interface skills cover a UI behaviour library and anime, cartoon and pixel-art control styles. Faustus uses the accessibility skill for tasks that build interfaces and bundles a local copy of the Chrome team's modern web guidance. The `explain-with-diagram` skill answers "how does X work" or "compare these" with an inline SVG diagram, a short HTML page or a `chart` block inside the reply. Use the `web_guidance` tool, the built-in MCP server or `GET /api/web-guidance/search` to find guidance by capability. `scripts/update_web_guidance.py` refreshes the local copy.
- Build a personal text benchmark from rated conversations, compare models on frozen cases, and optimize prompt sections or skills with reversible, measured edits. Each cycle freezes its battery and rubric with a fingerprint and labels every failed attempt by origin (timeout, wrong tools, missing content, harness text, another model answering…), so a candidate shows what it fixed and what it broke. See [improvement cycles](docs/api/improvement_cycles.md).
- In the [Dojo](docs/DOJO.md), run fixed exams with local models, review the recorded attempts, teach persistent lessons and track grades by station. [Practical exams](docs/DOJO-PRACTICALS.md) give Faustus an errand in a practice house and mark what is left in its apps.
- Ask for something about your papers, accounts, people, recipes, house or presentations without naming the app: the turn starts with the tools of the apps the request is about, and an errand that crosses several is read back in each before the answer.
- Send [test users](docs/api/test_users.md) to your apps: somebody who has never seen one tries an errand in a throwaway copy, seeing only the screen. You get a short video of where they got stuck, a list of measurable faults and, when a tried change helps, a branch with it.
- Connect official command-line coding agents as workers through the runner and dispatch system, with an explicit subscription or API choice for each.
- Change the agent that works a conversation mid-thread, between Faustus's own model and a command-line agent such as Claude Code or Codex, which then receives the composer's messages with the thread context and resumes its own session on later turns. "Hand off to…" passes one task to another agent, Faustus itself included (a subagent on the thread's model or another one), with a summary of the thread and returns the result to the same thread. When Faustus runs on a Spark, the command-line agents installed on the PC run there through the Hub, and the agent list says where each one lives. A thread can own a git worktree on its own branch, with its diff, commit, push and pull request. The same controls are available as the `thread_agents` MCP server.
- Watch each running turn as a live agent loop: a ring with plan, act and observe lit by the turn's own events (model text, tool call, tool result), with the tool in flight, lap, time and tokens, the steps taken with each tool's readable name and a short summary of its arguments, and a checklist of work practices for the turn's kind of work (code, research, files or operations). Faustus marks the checklist using the tool activity and the agent's answer. Plain conversations have no checklist. Sub-agent cards carry the same ring and the `thread_agents` MCP server exposes it with `thread_loop`.
- Drive Faustus from any AG-UI 1.0 client through `POST /api/agui` (capabilities at `GET /api/agui/capabilities`). Each thread is a Faustus chat; text, reasoning and tool calls arrive as AG-UI events, approvals become interrupts resumed with `resume`, and malformed input is rejected with 422. Client-side tools and shared state are not supported yet.
- Run unattended tasks in a container with `integrations/harbor/serve_headless.py` and `scripts/faustus_run.py --unattended`; `integrations/harbor/build_bundle.py` packs a relocatable bundle that is ready in seconds. A run nobody watches keeps its reasoning across the rounds of a turn, speaks through the channel the request directs, and closes with one audit of what it changed, establishing the facts it can instead of asking for them. The rules and what each one rests on are in [FAUSTUS.md](FAUSTUS.md).
- Work nobody typed stops when it keeps failing: the same request of an app, a scheduled task or an unattended job with the same failure three times in a row gets an immediate answer instead of a model run, waits longer each time and runs again by itself once its cause is fixed. Studio lists what stopped, why and what to do, with a button to try it now; `GET /api/stalled` and the `stalled_requests` MCP tool give the same.
- Chats opened by apps, tasks and jobs are marked as theirs: `GET /api/sessions?origin=mine` leaves them out and `GET /api/sessions/origins` counts them per app.
- Inspect tool evidence, syntax checks, project tests and review results. Shadow-git checkpoints give diffs and restoration without touching the project's own repository. `project_origin` reads a file's later published history.
- Work with repositories from the Git panel, and track typed issues on a project board that agents can read and update.
- A model router picks a local or remote model per turn from measured speed and history, and never moves to a paid route without an explicit allowance. See the [router API](docs/api/model_router.md).
- In **Settings → Tools → Tool footprint**, choose **Compare saved catalogues** and select two complete MCP `tools/list` JSON responses. The comparison shows added and removed tools, input schema and description changes, changes to required parameters, name collisions, UTF-8 bytes and estimated token cost. Repeated names keep their counts without guessing which definitions match. The administrator API `POST /api/tools/footprint/compare` takes `before` and `after`. The harness MCP tool `tool_footprint` takes the same pair under `compare`. Each snapshot accepts a JSON-RPC response, a result object or an array of up to 2000 tools. The comparison neither connects to the listed servers nor saves the definitions.

### Project knowledge and memory

- In Memory → Learned rules → View pack → Try a question, [preview grouped facts](docs/api/memory-pack-groups.md) without saving changes.

- In Cookbook → Optimize, [test memory retrieval](docs/api/bench.md#memoria-entre-sesiones) across six fictional conversations. Inspect which dated facts are missing from the first results without loading a model or reading personal memories.
- Projects hold files, documents, sources, objectives and instructions independently of the sidebar folder name.
- Past fixes (`recall_fixes`, `GET /api/fix-memory`) are ranked by relevance times standing: the fix's outcome sets its starting confidence and it decays per week on the same curve as learned instincts.
- The context engine retrieves, ranks and budgets material from project sources, history and memory, and shows what a turn was built from. Persistent storage extends what can be retrieved, not the model's native context window.
- Every compaction records what it kept: instructions, citations (URLs and identifiers, including tool-call arguments) and tool call/result pairs before and after, orphaned halves, tokens and time. **What was compacted** in a message shows it and **Measure what a compaction keeps** runs the deterministic fold on the chat without changing it (`GET /api/session/{id}/compaction/measure`, MCP `context_compaction_measure`).
- The second brain is a markdown vault of notes and typed entities with wiki links, backlinks, time-windowed relations and a graph view, synced both ways with the filesystem. Facts, entities and notes can be ratified by their owner, which makes them win over what agents filed; a review lists contradictions and expired content with one-click actions; and a galaxy view shows projects, chats, agents, outputs and entities as navigable point clouds. The same store is readable and writable from other agents through the `brain` MCP server. See the [brain API](docs/api/brain.md).
- Optional shadow comparison with the family's central memory app: set `brain_backend`, `rag_backend`, `memory_backend` or `context_backend` (default `local`) to `shadow` and note, document, memory and project-concept reads keep answering locally while the same read is compared in the background; results are summarised under `mopple_lanes` in `GET /api/brain/status` and shown, lane by lane with its mode selector, in the Brain screen's vault settings (Central memory). Set `memory_backend` or `context_backend` to `mopple` and memory recall and project concepts are answered by the central memory for real, within a short deadline (`mopple_read_timeout_ms`, 800 ms), only from the owner's own memories or the project's own concepts, with the local read as the fallback on error, delay, an empty answer or the hub down, and a circuit breaker; note and document reads keep `mopple` as shadow for now.
- Library → Family also lists procedure examples received from other applications. Each keeps its run, criteria and output links. Preview numbered lines from the archived file or a shared output at its recorded revision before preparing a reading excerpt. A failed transfer can resume and returns the verified file revision.
- From an archived example, compare another procedure revision with the original cases and checks. Select a project file and its first and last lines to prepare a reading excerpt from its recorded revision. The action remembers the result so it can be reopened after reloading the library. An example has a direct family address that also opens older examples. Continue the example in a chat with its origin, confirmed output and outstanding action. The agent can recover the original criteria and read the current procedure from the central skill bank.
- Keep a multi-step request as an assignment: every step has an expected result and its checks. It goes on from the last confirmed result after a cut, never sends a step twice on a guess, and a finished one can be the starting point of a similar request with other inputs.
- Library → Family searches passages in the active sphere without a model call. A passage can be opened as an editable chat draft with its exact address. Paste a family address to check where it opens. The memory MCP server offers both operations through `family_library`. A vault note has a shareable family address that Studio and `brain_read_note` can reopen. Sources and pasted addresses show their linked family items on demand. A source in the library or a reply can be saved as a passage in central memory with its original address. The same quotation in the same scope reopens the existing clipping.
- The agent can search the family's central memory as a source (`family_memory_search`, on while the Hub and the memory answer; `agent_family_memory`): the chat's project or the active sphere sets the scope, results are held to a token budget and cited as `hoard://` links that Studio opens in the owning app at the exact place (asking before starting a stopped app; «home page» when there is no deep link).
- Search imported history from other assistants alongside local knowledge.
- Search past chats by words, by meaning or both: the agent's `search_chats` takes a date window, a `person` (only conversations that name them) and a `mode`; by default it adds messages that say the same in other words when the words find little. The meaning lane embeds messages with the family's shared embedding model, or Faustus's own when the family's is not available, one index per model, and fills it as it is used (`GET /api/search/semantic`, `POST /api/search/semantic/index`).

### Research, documents and everyday work

- In Research → Web, [read a dynamic page](docs/api/reach-browser.md) in one visit, wait for a CSS selector and check what changed. The same operation is available through Reach and MCP `browse_and_extract`.

- Research with source tracking, citation checks and report export; answers show source links beside their claims.
- Work with Faustus on the same spreadsheet: formulas that fill the cells they need, filters by list, drop-downs, summaries that follow their data and charts, to and from `.xlsx`.
- Write and edit documents and export them as source files, HTML, PDF or DOCX. Research reports also export to Markdown, text and JSON.
- Notes, tasks and calendars; email through IMAP/SMTP and calendars through CalDAV.
- Messaging connections for reading and sending in team chat services. See [channel connections](docs/api/channel_connections.md).
- Talk to Faustus from Telegram, or from your own direct-message chat with yourself on X (requires X Chat XDK and an encryption identity for end-to-end encryption). In a Telegram group every message reaches the agent with its author and what the group asked to remember about that person (`/remember`, `/about`, `/forget`); agents read the same people and notes with the `telegram_people` MCP tool.
- Other coding agents can list and read Faustus and WhatsApp conversations, check or wait for events and send messages through the `conversations` MCP server. Get the client configuration at `GET /api/conversations-mcp/config`.
- Spotify playback, devices, queue, search, playlists, albums and library through your own Spotify developer app.
- Meeting notes from a recording: summary, decisions, action items and the timestamped transcript.
- What it writes does not sound like a machine: before giving you a document or sending an email it looks for stock phrases and corrects them, twice at most, and if you have worked out your voice in the Hub it writes with it.
- The night turn: at night Faustus picks up to three things you left half done (a document with empty sections, a request nobody answered, a stopped assignment, a chapter in an app), finishes them apart from your data, checks each piece and shows them in the morning to keep, discard or carry on. Say «do it tonight» about anything, also «turn it into slides, audio or video». Once a day it suggests joining two things, such as a recording and Friday's presentation. It gives way when you use Faustus, stops at its hour or budget, and is switched off in **Settings**. See [the night turn](docs/api/night_shift.md).
- Agents read what you usually keep and discard in each place before changing it, learned by the Hub from your decisions.
- Scheduled tasks with time zones, run windows and a history of every run. See [scheduled tasks](docs/api/scheduled_tasks.md).

### Images, video and audio

- Plan and run approved ComfyUI recipes for images, reference editing and short video, and edit an attached image by describing the change.
- With several engines configured, renders are placed by availability, queue and capacity.
- Generated artifacts keep their recipe, seed, model licence and input digest. Renders are collected by the server even with no chat open.
- Convert and resize images, extract audio, transcribe and subtitle local video.

ComfyUI is a separate service; model weights, custom nodes and their licences are not bundled. See [media recipes](config/media_workflows/) and the [workers documentation](website/fable-workers.md).

### Durable workflows

Compose triggers, conditions, waits, human approvals, media steps, script steps and stored reports on a canvas. The server advances started workflows and wakes timed steps; attempts hold leases so a late result cannot overwrite a cancellation or a newer attempt. Script steps run in Docker with permissions bound to the exact code and command. See [script skill setup](docs/design/workflow-script-skills.md).

### Teaching a task

Do a task once and Faustus learns to repeat it. In **Teach a task**, or by saying «watch this» in the chat, Baird opens the page and watches you do it; you can say what changes and what is always the same. When you finish, Faustus separates the data of that case from what is fixed, replaces the clicks with the app's own tool when there is one, and rehearses it with another case without saving anything. It shows what you did beside what it would do. If it is right, you give it a name and ask for it in the chat or schedule it. Passwords are not kept. Details in [docs/api/teach.md](docs/api/teach.md). It also works in your own programs: leave the page empty and press the Windows shortcut Baird shows, with **Displays on this PC** turned on in its settings.

### Procedures

What is solved three times the same way becomes a program with a check in every step. From then on a request that fits it is answered without a model, also from an app's panel, on a schedule or while the model is unloaded. If a step does not hold, because a page or an app changed, the model goes on from there and what it does becomes the next version, tested against the earlier cases. Pages are read with rules learned from the good cases; totals, counts and days left are worked out. The Procedures screen shows the steps in words, the tokens saved and the versions; you can edit, rehearse, turn off or go back. See [procedures](docs/api/procedures.md).

### Choosing the tools

With every app connected there are thousands of tools and a turn takes a handful. A small model trained for that chooses them in milliseconds, on the CPU: it reads the request, the messages before it, the app in front and what solved similar requests. It says how sure it is, offers more tools when it is not, and offers none when the message only wants an answer. A new app's tools are found without training. The repository does not include the model: Pygmalion trains it, and without one tools are chosen by words and descriptions. Settings → Tools shows it and lets you try a request. See [choosing the tools](docs/api/tool_router.md).

### Voice

From the chat **+** menu, [Voice note](docs/ui/voice-notes.md) records or opens audio. Recover the recording in the same thread after a disconnect, transcribe it and add it to the draft before sending.

A voice session with English and Spanish recognition, spoken replies, interruption and a reactive sphere. Choose a browser, system or local voice, or use the [shared voice service](docs/api/shared-voice.md) for manual reading and spoken replies with text fallback. Voice input goes through the same conversation and tool-permission flow as typed input. Natural dictation cleans fillers and spoken self-corrections, uses project vocabulary and keeps the original and final text in Voice settings. On the Windows desktop app, a global hotkey dictates into any program. When the family's speech-to-text service is used, Faustus asks its registered owner (Boltagon's Hoard) first and falls back to the previous owner's address and then to local recognition. Local speech recognition can require optional packages. See [`requirements-voice.txt`](requirements-voice.txt). See the [voice guide](docs/design/voice-jarvis.md).

In **Settings → Voice**, save a shared local API endpoint without credentials to request its voice catalog. You can also enter a voice by hand. MP3 remains the default. Choose WAV for a PCM server and save to measure how long Faustus takes to receive the first audio frame of a fixed test phrase. [API and MCP](FAUSTUS.md#api-de-voz-local)

### Agora

Projects have a shared space where agents take tasks, discuss, review work and record decisions, with roles and a task board. Each agent has a page for activity, instructions, memory, routines and usage, with access to direct messages when available. Its proposed instruction changes are sent to the person for a decision. A server can route messages without mentions to selected agents. Studio shows the recipients, the tools and routine behind agent messages when available, and step counts on active tasks. Start a thread from one message or a range of messages with an editable suggested title. Follow, close or archive threads, pin messages and link to Brain pages with `[[Page]]`. Brain pages show backlinks to the Agora messages and tasks that cite them. See the [Agora API](docs/api/agora.md).

Keep or discard production work in **Your pending decisions**. **Development** shows the team console, tasks and pending decisions in the selected space. Write messages and decide on pieces in Studio or in its separate Agora view at `/agora`. A current Studio administrator session is required for production decisions when sign-in is enabled.

### Hoard apps

The App tab beside a chat lets you pin apps in this browser, filter by name or purpose, and refresh the list of running apps. Press Enter for a single search match. The agent can check the same catalogue without opening an app using `app_view` with `scope: "catalog"`.

Faustus connects to a family of separate local apps (the Hoards) through plugins and MCP: finance, links, people, data analysis, design, model benchmarking, GPU cluster management and others. Each one lives in its own repository and documents itself there. In Connectors, download a Hoard with one button or link an existing folder; the Hoard Hub starts apps on demand. An installed app gets its connector on its own, without being started: its tools stay listed while it is closed, and calling one opens it. When an app moves into another one, its tools are listed once, under the new home, and the old names keep working. Connectors shows what each app adds. Faustus can use the configured shared model with connected apps. Per-app agent procedures are listed in the [agent flows catalogue](docs/AGENT-FLOWS.md). Each app's own skills are collected when it connects and offered to the agent when that app is in play; Connectors and Skills show them next to the library. The presets in [plugins](plugins/) are copies of the manifests the apps carry (`faustus-plugin.json`, plus `compatibility/<id>/faustus-plugin.json` for each app another one absorbed, whose old id keeps working through its owner); refresh them with `python scripts/sync_family_plugins.py --apps-dir <folder with the apps> --write`.

In a Hoard's canvas panel, Faustus makes the connector's edit tools available after verifying that it serves the open project's data space. If HTTP does not identify the data space, Faustus can check it through an existing MCP connection when the identity tool is authorized for reads (`FAUSTUS_MCP_SPACE_TIMEOUT_S`, default 3 seconds per MCP probe). Faustus ends the turn with a one-sentence explanation after three consecutive refusals to edit the open project in a verified data space. A refusal that signals the application has reached its retry limit can end the turn sooner. Faustus supplies the same explanation when the last round ends without text after an edit refusal. If the connector rejects a named argument, Faustus refreshes the affected tool's schema before retrying. A patch can use one flat replacement with a file path, old text and new text. Faustus rejects reserved tool-call markers in recognized HTML fields of the supported panel edit tools. The diagnostic can report the cut category and available character counts before and after parsing for rejected or truncated edits from the panel's origin connector. It omits content and paths. See the [panel integration API](docs/api/hoard_copilot.md).

When the model server aborts a reply for repetition, Faustus retries once and discards the aborted output. A second repetition abort is reported as an error. A provider stream that ends without its closing signal is reported as incomplete, and malformed tool arguments are refused. Set `FAUSTUS_APP_DISCOVERY=0` to disable automatic app discovery, adoption and cluster discovery in an isolated profile.

### Running on other machines

Faustus can use DGX Spark machines as its model backend. In **Settings → Sparks**, set the service address, enable Sparks as the default backend for new chats and set a recipe preference. Faustus uses that preference when choosing among recipes already serving. Administrators can start or stop a recipe through `POST /api/sparks/deploy`.

With the family's queue in front of the model, a turn you start goes in at once and the work nobody is waiting for (titles, memory, scheduled tasks, the night shift) is paused half way and goes on without losing a word. When a turn has to wait, the conversation says its place and time; with the model unloaded, until when. A message from your phone counts as you, and is told the same. If only the queue is down, Faustus talks to the model itself.

The Hoard Hub can move the Faustus server from the PC to a DGX Spark and back. While Faustus runs on the Spark, you can still use it from a phone or laptop with the PC switched off.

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
