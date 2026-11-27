# Dictation workspace

Studio and desktop dictation use the Hub's common `dictation` service for
free-text cleanup. Its Spanish rules remove fillers and resolve spoken
self-corrections. The raw transcript and final text are saved before attempting
desktop delivery. A failed paste returns `pasted:false`, `recoverable:true` and a history `id`, instead of
discarding the text. No automatic retry types the text a second time.

Voice settings contains vocabulary and history: copy, correct, inspect the
original and delete. Correcting a spelling can learn nearby name substitutions;
numbers, paths, negations and sentence rewrites do not become learned entries.
The current editor still validates quantities and faithful deletion before
applying explicitly saved vocabulary. Quoted text, URLs, paths and code are kept
literal. Vocabulary applies once, so replacements cannot cascade.

The general vocabulary applies to desktop dictation and Studio. Project entries
override it in the Studio composer and voice panel, or for API clients supplying
`project`. Natural dictation with the local provider first tries the common
recognizer with those spellings as recognition hints. Requests use the
`dictation` service owner through the Hub without starting a service. The
existing browser, Parakeet, endpoint and command options still transcribe using
their chosen providers.

The configured recognizer remains the fallback when shared recognition fails.
With either recognizer, `natural=true` returns cleaned `text` and preserves the
recognizer's transcript as `raw_text`. The `server_ms` field measures the STT
step through basic transcript cleanup. Transcription alone creates no history
entry. Multipart clients can set `defer_cleanup=true` to receive the recognition
result with its original and clean it explicitly with `/api/stt/polish`. Studio
defers natural cleanup until it has checked the final capture for stop phrases.

For free-text cleanup, only a Spanish language tag selects the rules. The existing
editor cleans text when the language is unknown or the rules are unavailable.
It also handles unchanged rules results
of five or more words and candidates that would lose uppercase spelling or fail
the fidelity check. If the editor is unavailable, Faustus keeps the recognized
text and applies saved spellings.

In Studio, **Correct by voice** sends Spanish instructions and the current draft
to the same service in command mode. Faustus applies a final `replace` patch to
the exact draft snapshot using Unicode code-point offsets. The panel previews
the result and keeps **Undo voice correction**. If the target is ambiguous or
missing, or sentence deletion is disabled, the response carries the corresponding
`warnings` code and the draft stays intact. Studio displays the explanation.
Unsupported commands and unavailable services can use the existing editor.

The vendored family catalog includes `speech_transcribe` for dictation. Refresh
the snapshot from the Hub's canonical catalog when updating Hoard Link. The
client also resolves dictation with older snapshots that lack the service key
and retries the legacy app ID if the Hub does not recognize the current ID.

## API

All workspace records are owner-scoped in `dictation.sqlite3` under the normal
data directory. This stores text, creation time, target title and delivery state,
not audio. Desktop input routes keep their existing host-local restriction.

| Method | Route | Payload or result |
|---|---|---|
| GET | `/api/dictation/vocabulary?project=` | `entries` includes general and selected project entries |
| POST | `/api/dictation/vocabulary` | `{heard,replacement,project?}` upserts a spelling |
| DELETE | `/api/dictation/vocabulary/{id}` | Deletes that owner's entry |
| GET | `/api/dictation/history?project=&before=&limit=30` | Recent text records in that scope |
| PATCH | `/api/dictation/history/{id}` | `{text,learn:true}` corrects text, returns learned spellings |
| DELETE | `/api/dictation/history/{id}` | Deletes a text record, not its learned vocabulary |
| POST | `/api/stt/transcribe` | Multipart audio with optional `natural=true`, `project` and `defer_cleanup=true`. Natural dictation returns the original as `raw_text` with shared and configured recognizers |
| POST | `/api/stt/polish` | `{text, mode?, draft?, project?, language?, raw_text?}`. Clean returns `text`, `raw_text` and history `id`. Supply the original as `raw_text` if STT returned it separately. Revise previews a draft without adding to history and may return typed `warnings` |
| POST | `/api/dictation/transcribe-and-paste` | Multipart audio, optional `project`, both versions and history `id` when speech was recognized |

The built-in `voice` MCP server exposes `dictation_workspace`. Call `clean` with
`text` and optionally `project` and `language` to get both versions and a history
id. Omit `language` to use the existing editor. The returned `undo` arguments
delete that entry through `delete_history`.
`revise` accepts the instruction in `text`, the current `draft` and optional
`language` and `project`. It returns the proposed draft or the unchanged draft
with diagnostics. The caller decides whether to apply the result.
The other actions are `vocabulary`, `put`, `delete_vocabulary`, `history` and
`correct`. Workspace API tokens use the existing `sessions` scope. Copying
recovered text or pasting it into an application stays an explicit user action.

## Verification and limits

Area tests cover ownership, project overrides, persistence, non-cascading spelling,
literal text and quantities, name learning, deletion, failed paste recovery and
storage before delivery. Desktop tests preserve the recorder on its initial
`recording` event and ignore repeated hotkeys during processing. The hotkey is
still press once/start and press again/stop, not a held-key implementation.

Native API/MCP/browser results and any real speech/model measurements are recorded
separately in the task evidence. Unit fixtures do not establish microphone
accuracy, Spanish recognition quality, Windows foreground delivery or model speed.
The spelling learner is conservative heuristics, not ASR fine-tuning; explicit
vocabulary entries remain editable and deletable.

This is original implementation based on the user's requested workflows. No
source code, application runtime, relay or model endpoint from the reference
dictation applications is included.
