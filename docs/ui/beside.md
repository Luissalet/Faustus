# Beside the talk

What Faustus touches opens to the right of the conversation in its own shape, with the changes in their place. One way of looking at everything; the code is in `studio/src/screens/beside/`.

| What | Shape |
|---|---|
| Document, chapter, Markdown or text | A page in reading type. Dialogue is set like a book |
| Code | The file, with lines that go and lines that come |
| CSV, TSV | A table |
| HTML, SVG | The page, and its source |
| Picture, PDF | As they are |
| STL, OBJ, 3MF, GLB | The piece, turning, with its size |
| What an app proposes | The same page, with the place of each change in the app |

## Deciding

Each change shows what goes, what comes and, in the margin, why. Where there is no room for a margin, or on a phone, the reason and its keys travel at the bottom.

| Key | |
|---|---|
| J, K | Next and previous change |
| A | Keep |
| X | Discard |
| Z | Undo the last decision |

They answer while nobody is typing. With Alt they answer always, also from the message box.

- **A document.** The suggestions of `suggest_document`. Keeping one saves a version; discarding leaves the text alone. What is decided is told to the Hub's taste (`POST /api/documents/{id}/suggestions/decided`), and undoing takes it back.
- **A file.** What the last turn that touched it changed, against its checkpoint. Discarding one change writes only that change back (`POST /api/workspace/undo_change`, with the revision the page read: if the file moved on, it says so and reads it again).
- **An app.** The proposals the Hub gathers (`GET /api/hoard/proposals`, `/{app}/{id}`, `POST …/decide`, `POST …/undo`). The app applies them. The tab only appears while something waits.

`GET /api/workspace/raw?workspace=&path=` serves the bytes of a file of the workspace.

## Without a line

`static/sw.js` keeps the last good answer of what is read away from home: conversations, documents, notes, calendar, projects and what waits for a decision. When the network does not answer, or takes more than six seconds, that is what is shown, with a notice that says when it was kept. A message sent without a line waits in its box and goes out when the line returns.

Checks: `studio/checks/paper.check.mjs`, `tests/test_workspace_undo_change.py`, `tests/test_proposals_relay.py`, `tests/test_document_suggestions_decided.py`.
