# Teaching a task

A person does a task once on screen, Baird records what each step meant, and Faustus turns it into a [procedure](procedures.md): what was fixed, what belonged to that case, which steps an app's own tool already does, and how each one is checked. It is rehearsed with another case and kept under a name.

Code: `src/teach_mode/` (`lessons` the flow, `understand` the reading, `naming` what a model adds, `ops` the tool). Baird's side is described in its `docs/DEMOS.md`.

## How a demonstration is read

- **Left out:** presses that changed nothing, steps the person said did not count, and what was only looked at after the last save.
- **What changes:** a value is a parameter unless something says otherwise. In this order: what the person chose in the screen, what they said while showing it («the amount changes», «always ticked», «this is always the same»), a second demonstration of the same task, a figure copied from another page (it is read there each time), that day's date (it becomes today's), and boxes left as they were. Numbers and dates keep the way they were written (`45,20`, `31/12/2026`).
- **Tools instead of presses:** when the page belongs to a connected app and the step that saves made one request, the tool that does the same replaces the presses. The family's pages name their tool in the request; for other apps it is found by its parameters, noun and verb. If a value that changes would not reach the tool, the person is asked. An identifier of one record is never repeated: the row is looked up in the app's own list by its name, or pressed on screen.
- **On screen:** the rest are calls to Baird's `demo_act`, which finds each control by role, name, block and row. A step that saves expects the message that said so.
- **Sign-in:** its steps are optional (skipped when the session is open) and the password is the person's.
- **Questions:** only what cannot be known, all together at the end.

A model, when there is one, gives the name, the purpose and the ways of asking, and settles values nobody spoke about. Without it the result is the same with plainer words.

## Tool

`teach_task(action, …)` in the chat and over MCP (server `teach`):

| action | does |
|---|---|
| `watch` `note` `status` | start Baird's recorder (`url`, or this PC's windows), keep what the person says, see the steps so far |
| `done` | end it, write the procedure and rehearse it with other data (or return the questions) |
| `learn` | the same with an earlier demonstration (`demo_id`); with `id`, add it as a second example of that lesson |
| `answer` | `answers: {question id: reply}`, `values: {field: "param" \| "constant"}` |
| `try` `go_on` | rehearse with `inputs`; answer a rehearsal that stopped to ask |
| `keep` `discard` | give it its `name` and `phrases`; from then on it runs by asking for it, with `procedures_run`, or scheduled (`run_procedure`) |

## Routes

`GET /api/teach/lessons`, `POST /api/teach/lessons {demo_id, second_for?}`, `GET /api/teach/lessons/{id}`, `POST /api/teach/lessons/{id}/{answer|try|go_on|keep|discard}`, `GET /api/teach/lessons/{id}/shot/{of}/{name}`, `POST /api/teach/baird/{watch|note|done|status}`, `POST /api/teach/call`.

A lesson carries `pairs`: each step of the procedure (`label`, `tool`, `args`) with what the person `did` and what the rehearsal `tried`. Studio shows them side by side in `/teach`.

## Limits

- A rehearsal changes nothing: Baird refuses every request that would change data, and tools say what they would do with their arguments.
- A real run goes through the normal gate: after reading a page, the first step that writes may ask for approval, also in a scheduled run.
- A page of an app without a tool for it is repeated on screen in Baird's own browser, with the sessions opened there.
