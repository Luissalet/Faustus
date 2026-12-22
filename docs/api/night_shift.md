# Night shift

Two things share this address: the **night turn**, which chooses what the person left half done, finishes up to three
pieces and shows them in the morning; and the **queue of tasks** somebody writes by hand, described after it.

## The night turn

Package `src/night`. Between 01:30 and 07:30 (local time, changeable) Faustus gathers what was left unfinished, scores
it, has the model say what is really missing, and works on the best ones, varied, one at a time.

**Where it looks** (`sources.py`): the person's own chats of the last two weeks (a request without an answer, an answer
that was cut, «mañana seguimos», a list of what is left, an offer nobody answered; never the chats of apps, workers or
scheduled tasks), library documents with visible gaps (`gaps.py`: empty sections, `TODO`, `[pendiente]`, a sentence cut
short), to-dos that ask for writing, assignments stopped at a step the agent does, things of the family's apps with gaps,
and proposals that no longer fit. The agenda dates each one. What the person marked goes first.

**What it leaves out** (`choose.py`): what waits for an answer or a permission, what needs a purchase, a message or
something outside, what was discarded twice, what was discarded and has not changed, what looks like something
discarded, what already failed. `GET /pick` says which and why.

**How a piece is made** (`make.py`): a brief with requirements that can be verified; then the text, or, when it completes
one that exists, only the changes, each in its place (`edits.py`). A thing of an app is worked on through its tools with
every call in propose mode. Then the piece's own checks (`checks.py`): it opens or compiles, nothing is left open, the rest of the
text is the same letter by letter, figures and names that are not in the material, a look in the browser, set phrases (`fam_prose`, when
the shared code brings it; sent back twice at most, and never a reason to keep the piece from the person); and a rereading
against the brief by a fresh call whose quotes have to be in the piece. Up to three corrections; what does not pass is
not delivered.

**Conversions** (`convert.py`): a thing marked with «turn it into …, tonight» (from the palette of any app, the Hub's desk or `convert` in
the queue) goes through the family's own routes, first and without a model of ours, so a long one has the whole night. The original stays
as it is and the new thing is the piece; if the hour comes first, the next night goes on with the same job. Discarding it takes the new
thing out of its app with the app's own tool, unless somebody has changed it since.

**When it stops** (`brain.py`, `shift.py`): it waits while the person has a turn going in Faustus, dropping the call it
was making; it ends with the window, when `night_shift_max_tokens` or the period budget is spent, or when the breaker is
open. Only models on the person's own machines are used unless `night_shift_hosted_models` is on. After a restart it goes
on where it was. A turn started by hand is a night of its own: it never takes the place of the next automatic one.

**The morning** (`targets.py`): at the end of the window the event `night.ready` goes to the Hub once, if there is something to look
at. Keep applies the piece where it belongs (a new version of the document, a document or a message in its chat, a deck
in the presentations app, the kept changes of a proposal), all of it or some of its changes, also when the document has
moved since. Discard leaves a short lesson the next nights read.
What is kept and discarded, change by change, also goes to the Hub, which learns from it; the night reads what applies before writing. Continue opens it in a chat. Every decision can be
undone.

**The suggestion of the day** (`offers.py`): at most one, joining two things that ask for a conversion (a recording and a
presentation on Friday, a table and a report due). A type dismissed twice is not offered again. Ordering it makes the
piece at once.

### Routes

| Route | |
|---|---|
| `GET /api/night-shift/deliveries` (`?night=`) | pieces, questions, what was not delivered and the suggestion; `mark` is the queued thing each comes from |
| `GET /api/night-shift/deliveries/{id}`, `/preview`, `/preview.png` | one piece whole; its page and picture |
| `POST /api/night-shift/deliveries/{id}/decide` | `{decision: keep, discard, continue or undo, reason?, changes?}` |
| `GET /api/night-shift/plan` · `GET /api/night-shift/pick` | hours, queue and progress · what it would choose now |
| `GET` / `POST /api/night-shift/queue`, `POST …/queue/{id}/remove` | mark by `uri`, `session_id`, `document_id`, `note_id`, `assignment_id` or only an `instruction`; `when: now` makes it at once; `{answer_to: <piece>, instruction}` answers a question and makes the piece; `{uri, convert: {to, route?, args?}}` runs one of the family's conversions at night |
| `POST /api/night-shift/tonight` | `{action: start, stop, skip or resume, minutes?, max_pieces?}` |
| `GET` / `POST /api/night-shift/settings` | the settings below without their prefix |
| `POST /api/night-shift/suggestion/{id}/decide` | `{decision: order or dismiss, when?: now or tonight}` |

The Hub serves the same under `/api/night` and answers with the last pieces it saw while Faustus is down.

### Settings

`night_shift_enabled` (true), `night_shift_start` (`01:30`), `night_shift_end` (`07:30`), `night_shift_max_pieces` (3),
`night_shift_max_tokens` (2000000, 0 = no limit of its own), `night_shift_suggestions` (true), `night_shift_hosted_models`
(false), `night_shift_model` (empty = the chat model when it runs on the person's machines, else the background one).

### Tools

`night_shift_queue`, `night_shift_pick`, `night_shift_plan`, `night_shift_deliveries`, `night_shift_decide`. In the Hub, for any
agent: `hub_night`, `hub_night_queue`, `hub_night_decide`.

## The queue of tasks

An unattended queue of `dispatch` jobs run sequentially under a budget, with
a Markdown morning report. Module: `src/night_shift.py`.

## Shift shape

```json
{
  "id": "a1b2c3d4e5f6",
  "owner": "admin",
  "workspace": "/home/user/project",
  "tasks": ["fix the failing test in test_foo.py", "add a changelog entry"],
  "budget": {"max_minutes": 120, "max_tasks": 8, "max_tokens": null},
  "model": null,
  "verify": true,
  "started": 1700000000.0,
  "finished": 1700007000.0,
  "state": "done",
  "results": [{"task": "...", "job_id": "...", "status": "done", "verdict": "...",
               "files_changed": ["..."], "verification": {"...": "..."}}],
  "skipped": []
}
```

`state`: `queued` | `running` | `done` | `stopped` | `budget_exhausted` | `error`.

Each task in `tasks` (up to 12) runs as its own `dispatch` job
(`verify: "auto"` by default, `fix_rounds: 1`), one after another. Between
tasks the budget is checked: elapsed minutes since the shift started, tasks
already run, and (if `max_tokens` is set) tokens spent so far
(`dispatch.compact(job)["result"]["totals"]`). The first ceiling reached
stops the queue with `state: "budget_exhausted"`; the task in flight is
always allowed to finish. `stop()` sets a flag checked the same way, so a
shift stops after its current task rather than mid-task.

## Settings

- `night_shift_default_max_minutes` (120)
- `night_shift_default_max_tasks` (8)

## API (admin-only, same trust class as `/api/dispatch`)

- `POST /api/night-shift` -- body `{tasks, workspace, budget?, model?, verify?}`
  -> the queued shift.
- `GET /api/night-shift` -- recent shifts for this owner.
- `GET /api/night-shift/{id}` -- one shift's current state and results.
- `POST /api/night-shift/{id}/stop` -- ask a running shift to stop after its
  current task.
- `GET /api/night-shift/{id}/report` -- the Markdown report (`text/markdown`).

## Agent tool

`night_shift` (`src/agent_tools/night_shift_tools.py`), actions `start`,
`status`, `stop`, `report` -- same admin-only, `ToolEffect.EXECUTE_CODE`
class as `delegate_agents`.

## Home card

Home cards are read live off a `ScheduledTask` (`src/home_cards.py`), so a
night shift gets one through the `night_shift_report` watch action
(`src/watchers.py`): schedule it (daily, morning) and pin the resulting
task -- it reports the latest finished shift's Markdown report, once per
shift (`always: true` to report every run regardless).
