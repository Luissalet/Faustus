# Studio start

Studio is the single destination for starting and continuing conversations.
The former Home URL (`/`) redirects to `/studio` with its query and fragment
intact, including session, project and draft links. Desktop navigation has
six primary destinations; mobile has Studio, Projects, Library and More.

An empty, ordinary Studio conversation shows the existing personal assistants,
pending decisions, pinned automation results and recent projects above the
same composer used for every conversation. Quick actions append to the actual
draft. Personal tools still open mail, calendar, notes and messaging. Recent
conversations remain in the desktop sidebar and also appear in the mobile
start content. The existing welcome preference controls the introductory
text and quick actions. Incognito and group starts retain their own surfaces.

Workspace overview discloses the existing repository radar, fleet and usage
recap. Those components load only when expanded. Failed start requests offer
retry without blocking the conversation. Empty pinned-card lists take no
space. Existing assistant refresh, create, adopt, edit and removal controls
are reused without changing their ownership or chat identity.

There is no data migration. Home cards retain their existing `home_cards.json`
store, `/api/home/cards` API and `manage_tasks.pin_to_home` tool field. The UI
calls the destination Studio. Unpinning removes the shortcut, preserving the
scheduled task and its runs. Assistants retain the native mobile API and
`personal_assistants` MCP tool, canonical session IDs, project and messages.
The assistant profile/scheduling work in task 724 owns its existing component
and backend; this change mounts that component rather than duplicating it.

Verification: `studio/checks/studio-start.check.mjs` mounts real components,
exercises route compatibility, draft appending, lazy secondary requests,
assistant navigation, retry, forced refresh and confirmed unpin transport.
Existing navigation, home-card and recap checks, TypeScript, translation
consistency, production build and backend card/assistant tests remain required.
Browser and native MCP evidence uses an isolated data directory; a simulated
provider can verify chat transport without loading a model.

## Language, colours and a model that is not there

Until a language is chosen (`ui_language`), the interface speaks the browser's: the first of its languages that
Studio has, or English. A choice made once goes on ruling, here and in other browsers.

Whoever wears a palette of their own is told once that there are new colours (`shell/ColoursNote.tsx`). Resting on
**See them** tries them on, leaving takes them off, and pressing it keeps them on screen until the person decides.
Only **Keep them** writes the theme; colours made by hand are first saved as a palette to come back to. The answer
is kept in `/api/prefs/new_colours`. Over a palette of the person's own, `--fs-lit` (what is on) is plain ink and
`--fs-warning` is always an amber, so an accent that is a red is not read as a failure.

When the model of the conversation belongs to the Sparks and nothing of it is loaded, one line above the composer
says so before anything is sent (`screens/studio/ModelAway.tsx`, `modelOfSparks` in `adapters/sparks.ts`), with
**Load the model**, which opens Prometheus beside the chat. What was written stays. If Prometheus does not answer,
nothing is claimed.

A turn at the model's door waits, it does not work: `GET /api/chat/activity` gives its `details` with
`waiting_for: "model"`, `waiting_since` and what the model's queue said, and counts the runs of automations in the
same state in `waiting_automations`; `/api/queue` and the runs of a task carry `waiting_for` too. The status bar,
the list of conversations, Activity and the status pulse read it. After twelve hours (`WAIT_LIMIT_S` in
`src/model_line.py`) the turn ends with an error of class `model_away` that says so, and can be sent again.

Checks: `studio/checks/model-away.check.mjs`, `studio/checks/status-pulse.check.mjs` and `tests/test_model_line.py`.
