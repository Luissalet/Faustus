# Shared Hoard copilot

Faustus owns the chat history and agent execution. A Hoard supplies its origin,
data-space identity, native project, active objects and selection. Domain data
and tools remain in that application. The shared panel is the existing
`<faustus-chat>` component, extended rather than copied into every Hoard.

## HTTP surface

The normal local authentication and Full configuration apply. The new facade
does not create another account or approval flow.

| Operation | Route |
| --- | --- |
| Discover contract and panel | `GET /api/hoard-copilot/capabilities` |
| Load the shared bundle | `GET /api/hoard-copilot/panel.js` |
| Resolve the stable project link | `POST /api/hoard-copilot/project-links/resolve` |
| Create a canonical conversation | `POST /api/hoard-copilot/conversations` |
| List by Hoard/data space/native project | `GET /api/hoard-copilot/conversations` |
| Read history and context | `GET /api/hoard-copilot/conversations/{session_id}` |
| Import an existing conversation | `POST /api/hoard-copilot/imports` |

Creation takes `{context, name?}` and returns `session_id`, `project_id`,
`project_link_id`, context and selected global model. Context includes
`origin: {app_id, data_space_id, surface?}`, optional
`project: {external_project_id, title?}`, `active_objects`, `selection`, `view`, `editor`
and attachment references. The originating conversation stays stable when
another surface continues it. A new turn captures its selection once.

`editor` carries the application's current document revision, unsaved fields and
other editor state. It survives normalization, storage and per-turn freezing,
and reaches the normal agent as domain context. It does not create another
editor or conversation store. App-level views omit `project` rather than sending
`project: null`; new forms do not invent native object identifiers.
Continuing from Faustus without a fresh host snapshot omits old `editor` state,
as it does the previous selection. The original turn keeps its captured context.

Send through the normal `/api/chat_stream` route with `hoard_context` and
`client_message_id`. The SDK exposes these as `hoardContext` and
`clientMessageId`. Resume and stop use the existing detached-run service.
Closing the panel disconnects its observer without stopping the remote turn.
A Studio retry that omits the panel context uses the snapshot stored with its
message ID. Later panel changes leave that snapshot intact. A duplicate stream
attaches only to the run recorded for that message ID. If the receipt is still
open and its run is unavailable, the stream reports an uncertain outcome.
A panel may connect an available saved connector or adopt a running app. A
disabled connector or an explicit disconnect prevents panel reconnection.
The Connect action clears a manual disconnect.
Integrated conversations inherit the configured global model for each turn.

Before a turn, an `origin.app_id` (or `tool_server_id`, or app name) that names an
installed plugin manifest whose tool server is not connected is connected through
the Connectors routes with the in-process token: `POST /api/app-connectors/{id}/connect`
for an existing connector, otherwise `POST /api/app-connectors/adopt` with the port
where discovery finds the running app (`src/hoard_copilot_turn.connect_origin_app`,
one attempt per app every `CONNECT_RETRY_S` = 300 s; it never fails a turn). When no
server of the app is connected, the turn's system hint says so and tells the agent
not to stand in for the app's tools with web searches.

Set `FAUSTUS_APP_DISCOVERY=0` for an isolated profile. This disables listening
port discovery, discovery probes, adoption, catalog synchronization with the
Sparks cluster, and automatic connection from the
panel. Enabled MCP servers explicitly configured in the profile still connect
as usual. The measurement launcher always passes `FAUSTUS_APP_DISCOVERY=0`
and refuses to start a measurement child without it.

When the panel has an active app project open in the canvas, the first turn
round also gets the published canvas view, canvas edit, source edit and patch
tools. Faustus pins these only when exactly one connector in the origin
family reports the panel's `data_space_id`. For a canvas under `/design`, the
connector checks the mounted copilot information route first. Changing the
configured destination triggers a fresh data-space check on the next turn,
even when the connector keeps its ID. An unverified sole connector can still
supply the usual reads. `lookup_tools` stays available for other tools.

When the first round gets an editing schema, the model's rounds before its
first edit attempt on the open project omit the general skills and artifact
search and read offers. The model still gets the project's source and editing
tools, and can request just the active file with `app_project_get` and
`file_paths`. The usual tool selection resumes after the edit attempt.

If the HTTP identity endpoint gives no answer, Faustus can ask an already
connected MCP server that publishes the read-only `app_copilot_space_get`
tool. It receives only the server's data space identifier. The check is
bounded and shared by the origin hint and first round. Answers are cached by
destination for ten minutes. The hint uses answers for the current sessions.
After asynchronous preparation, the first round checks those sessions again.
It can include the origin's edit schemas only for a unique matching space
on the same MCP session. The primary and alternate requests share this
decision across native schemas, textual MCP descriptions, and catalog
entries. The primary prompt is refreshed before sending; alternate
providers build their offers with the same exclusions. Continuing an
existing conversation in Studio restores the editor context without probing
the app or altering those cached answers. An absent, mismatched, or ambiguous
identity never verifies a connector for editing.

If a turn supplies `view.source_editing`, prompt trimming keeps the editing
guide, active path, revision and current request ahead of history. An inline
source snapshot is kept whole when it fits alongside that required context.
When it would exceed the input allowance, the prompt omits the inline body
and directs the agent to read the exact path at the indicated revision. It
also omits an oversized file manifest and marks it as truncated. This
fallback applies to both explicit and automatic input budgets.

In a turn started from an application canvas panel, an edit of an HTML or HTM
file containing reserved tool-call markup in a literal is rejected before
dispatch. This applies to patch replacements, positioned source edits and
file updates, with the file taken from the call. The notice identifies the
argument field and its length without echoing the literal. Outside panel HTML
edits, a patch can preserve existing markup citations if their counts match.

The references database contains external project links, origins, context and
import mappings. Chat messages are stored only in Faustus's canonical database.
Apps without projects do not need a workspace. Same-title projects in different
data spaces do not merge. Native titles may hold any punctuation (`API: /article demo`, a URL used as
the id): only the Faustus sidebar label and folder drop the characters a project name cannot hold
(`<>:"/\|?*` and control characters; an empty result becomes «Untitled»). The context keeps the native
title and the external id unchanged, and identity is the link key, never the label.

Import takes `{context, source_thread_id, name?, messages}`. Each message has
`source_id`, `role`, `content`, optional `created_at` and metadata/tool/attachment
references. Source IDs make repeated imports idempotent. Dates and undo receipts
are preserved. The canonical message transaction rolls back on invalid dates.
Original Hoard history remains available for migration and recovery.

## Shared component

Build once with `node studio/embed/build.mjs`. Serve the resulting bundle from
the panel route. Hosts provide `.server`, `.fetch` for their existing transport,
`.contextProvider` (synchronous or asynchronous), `.locale` and `.session`.
The component owns conversation selection, creation, deletion, history,
streaming, retries and detached observation.

`.draft`, `.appendDraft(text)` and `.loadHistory()` support editor handoff without
sending a message automatically. `faustus:session-change`, `faustus:event` and
`faustus:turn-end` allow the editor to open or refresh its native objects.
`.onToolUndo(receipt)` invokes the host's native undo when a result supplies an
`_undo` receipt. Tool output is available under a collapsed details element.

Hoard panels prepare a canonical conversation when opened, without generating a
turn. Unsent text is saved through the existing session draft API, with independent
drafts per session, flush on detach and retry after connection failures.
`PATCH /api/sessions/{sid}/draft` updates text while preserving Studio attachment
IDs when omitted; the existing PUT replacement and explicit attachment clear remain.

Studio's conversation list includes immutable `hoard_origin`, the family's native
icon through `GET /api/hoard-copilot/apps/{app_id}/icon`, a Hoard filter and grouping
by app identity. Folder grouping and the normal search remain available.

## MCP

Host language changes update the shared composer, conversation controls and
undo labels in place, preserving the current conversation and draft.

`GET /api/hoard-copilot/projects/search` accepts query, app/data-space, explicit
ISO after/before dates and offset/limit pagination. It returns stable native IDs,
matched terms and cited canonical messages. Date ranges filter the actual
messages before matching; evidence outside the range cannot supply a text hit.
`activity_at` retains the latest global activity, while `matched_activity_at`
dates the retrieved work. An empty panel opening does not count. Retrieval uses identity, titles and text; it does not
pretend to be a semantic model confidence estimate.

`GET /api/hoard-copilot/projects/{project_link_id}` recalls chats, recent messages,
the existing project memory scope and optional workspace. Availability refers to
the linked Faustus working project; always read the current native Hoard object
before editing. Missing working projects are reported without recreation; no
historic selection or synthetic Git workspace is restored.

Native agent tools and stdio MCP expose `hoard_project_search` and
`hoard_project_recall`. They use the same storage-owner identity as the API,
including the established local no-login bucket.

Run `python -m mcp_servers.hoard_copilot_server` with `FAUSTUS_URL` and, when
needed, `FAUSTUS_TOKEN_FILE` or `FAUSTUS_TOKEN`. The server forwards to the
running app and never owns a second harness. Tools cover project resolution,
conversation list/open/get/import and native turn start/status/stop.

## Scope

This is the shared service and panel foundation. Writer's client integration is
tracked separately in Agora 340. Global Studio sidebar filters are available;
project recovery is available by identity, titles, text and explicit dates; the
complete family migration remains task343. The facade currently reuses native turn routes instead of
implementing a duplicate execution API. Transport and native tool registration
continue to use the established family/connector capabilities.

## Action completion and failures

The origin hint repeats active object IDs verbatim and asks the agent to execute,
verify and report requested changes. Announced retries participate in the existing
intent supervisor. A Hoard turn can recover from an initial empty provider reply
without requiring a filesystem workspace, using the existing recovery budget.

For a canvas turn on a verified application connector, three consecutive
rejections of edits to the open project end the turn. A rejection that says the
app's retry limit was reached ends it on a sole connector too. The final
assistant message is one plain sentence: the last edit tried, where, how many
refusals in a row and the app's reason, without codes. A panel turn whose last
round ends without words after a refused edit gets the same sentence. The panel
shows it through `response_replace`.
A saved revision clears the count. Reads, edit plans and calls whose write
outcome is unknown leave it unchanged. The stream keeps the normal tool
receipts and ends with the final message and `[DONE]`.

Each panel turn emits `panel_tools` before the first round:
`{edit_tools, reason, candidates}`. `reason` is `ok`, `route_not_canvas`,
`no_active_project`, `no_app_server`, `panel_without_data_space`,
`data_space_unanswered`, `data_space_timeout`, `data_space_mismatch`,
`several_servers_unverified`,
`several_servers_match`, `edit_tools_not_published` or `edit_tools_filtered` (pinned
but not in the schemas the first round sends). The report reflects the
filtered first-round schemas. A changed connector session no longer answers
for the panel's data space. `candidates` counts the connectors of the app family. No names, paths or
ids. A reason that is not plain words (JSON, codes) is left out of the sentence.

An identity probe without a valid reply, or one that reaches a deadline
without confirming the space, can be retried after 15 seconds from that
connector's completed probe. A valid reply is cached for 600 seconds while
the probe URLs and connector session stay the same. A late result without
proof cannot replace an entry another probe published in the meantime.
If no identity was read and a probe reached its deadline, the first-round
report says `data_space_timeout`. The MCP identity call defaults to three
seconds. Set `FAUSTUS_MCP_SPACE_TIMEOUT_S` in the process environment to a
finite positive number of seconds to change that deadline. The HTTP probe
keeps its existing transport timeout.

On a turn started from the editor panel, `panel_edit_shape` describes a
rejected or truncated origin edit. It reports the transport, finish reason,
round, native schema count for the answering candidate and estimated input
tokens. For each replacement, it reports character counts before and after
parsing, with `null` for a missing measurement. For whole-file updates only
the new lengths apply. For source edits, original and replacement text
map to old and new. The cut category is `straight_quote`, `reserved_marker`,
`end_of_stream` or `none`. A malformed argument can only be measured up to
its readable prefix. When a delimiter inside complete textual JSON ends the
parser's reading of a field, the report measures the complete provider
value and records `reserved_marker`. The report carries no values, paths,
names or IDs.
For an incomplete provider stream without a finish signal, raw native
prefixes are measured from the accumulator before it discards the call.
This never dispatches that partial call.

A terminal SSE error remains a failed run even if the stream subsequently sends
`[DONE]`. The SDK and shared panel preserve that failure. The panel displays the
error and restores the submitted text when the same conversation's composer is
empty, retaining the request identity for an explicit retry. It does not replace
a later draft or automatically resubmit a mutation.

## Turns an app asks for by itself

An app that asks without a person typing names itself with `origin`, when it opens the conversation or in the turn:

```json
{"origin": {"kind": "app", "name": "hermes", "key": "list:12", "label": "Look at a list"}}
```

`key` is the thing that repeats and stays the same on every call. A conversation opened this way is not in the person's
list (`GET /api/sessions?origin=mine`). When the earlier one for the same key found nothing, the same id comes back,
empty, with `"reused": true`. A panel turn (it carries `hoard_context`) is always the person's.

The same request failing the same way three times in a row is not run again until its cause is fixed or its wait is
over. The answer is an ordinary stream: a `request_paused` event (`reason`, `fix`, `cause`, `retry_at`,
`retry_after_s`, `checks_itself`), its text as a `delta`, and `[DONE]`, with `Retry-After` and `X-Faustus-Paused`
headers. The app needs no back-off of its own.
