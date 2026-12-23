# Procedures

What Faustus solves three times the same way is kept as a program with a check in every step. A later request that fits it is answered by the program, without a model. When a step does not hold, the model takes over from that step, and what it does becomes the next version. Code: `src/procedures/`; screen: `/procedures` in Studio.

## How a procedure is made

1. Every solved turn that used tools leaves a **case**: the request, the raw arguments and answers of its calls, the final text and what it cost. A finished [assignment](../../src/assignments.py) made of app steps is a case too. A page of the request that was read before the model was asked counts as a call, and going to an address with the browser and looking at it counts as reading that page. Failed calls, repeated calls and readings that nothing used are left out, and so is a request that only makes sense after the previous one ("and in Madrid?") or for what an app has open: a value the calls used that only the conversation or the open app said.
2. Three cases with the same calls and alike requests are compiled. Every argument has to be explained in all of them by one readable reference: a constant, a **parameter** found in the request, a field of an **earlier result**, a day counted from today, or rules that read a page. If something is not explained nothing is compiled, and the reason is given.
3. The program is replayed against the stored cases, with their own answers in place of the tools. It has to finish and say the same data in every one.

The answer is one of the good answers with its data turned into references. If the wording changed each time, the program answers with the data alone, one per line. If the answer says more than the data (a summary, an opinion), the steps run without a model and the model only writes the text (`"write": true`).

When the same request was also solved another way (the shop had nothing and another one was asked), the two become one program with two ways if something in the answers tells them apart. If nothing does and it happens often, nothing is compiled.

A request solved by the model with the same calls but other words teaches the procedure that wording. `agent_procedures` and `agent_procedures_learn` (Settings → Procedures) turn off answering and learning.

## The document

```json
{
  "name": "Price of a product", "phrases": ["how much is {what} in the shop"],
  "params": [{"name": "what", "type": "text", "example": "Blue mug", "required": true}],
  "steps": [
    {"id": "search", "tool": "mcp__shop__catalog_search", "args": {"query": {"$input": "what"}}, "effect": "read", "timeout_s": 30,
     "checks": [{"field": "/items", "op": "min_items", "expected": 1}]},
    {"id": "product", "tool": "mcp__shop__product_get",
     "args": {"id": {"$result": "search", "in": "/items", "where": {"field": "/name", "op": "eq", "value": {"$input": "what"}}, "at": "/id"}}}
  ],
  "answer": {"text": "{{what}} costs {{product:/price|en}} €."}
}
```

| Field | Meaning |
|---|---|
| `params[].type` | `text`, `number`, `date`, `url`, `path`, `bool`, `choice` (with `choices`). `default` makes it optional |
| `steps[].tool` | A tool of Faustus or `mcp__<server>__<tool>`. With `app`, a family app's tool called through the Hub |
| `steps[].label` | `{"es", "en"}`: what the step does, shown instead of the tool's name |
| `steps[].effect` | `read`, `write`, `external` (sends, buys, deletes, publishes). Worked out from the tool when absent |
| `steps[].confirm` | The earlier runs asked for approval here: it always asks again |
| `steps[].when`, `unless` | `{value, op, expected}`: the step runs only when it holds, or only when it does not |
| `answer.when`, `else` | The answer to give when the condition holds, and the one to give otherwise |
| `steps[].rehearse` | `{"args": {...}, "tool": "..."}`: arguments to add when rehearsing, for a tool that has its own dry run, and the tool that rehearses the step when it is another one |
| `steps[].checks` | `{field, op, expected}`; `field` is a JSON pointer or a list of them (the first that exists). `op`: `eq ne contains gte lte exists type between min_items matches` |

Values, at any depth of `args`:

- `{"$input": "what", "as": "lower"}`. Formats: `lower upper title sentence plain slug url plus number int date`, for figures `es en es_trim en_trim comma dot dec1 dec2 dec1_comma dec2_comma`, and any `%d/%m/%Y`.
- `{"$result": "search", "at": "/items/0/id"}`; a list in `at` is "the first that exists".
- `{"$result": "search", "in": "/items", "where": {...}, "pick": {"by": "/price", "order": "min"}, "at": "/id"}`: one item of a list.
- `{"$result": "read", "after": "Total:", "kind": "money"}`: what follows those words in a text. `kind`: `money number date url id word line`.
- Figures worked out: `{"$result": "expenses", "in": "/rows", "of": "sum", "at": "/amount"}` (`count`, `sum` or `average` of a list, also with `where`), `{"$sum": [a, b]}`, `{"$minus": [a, b]}` and `{"$days": date}` (days until it; `"since": true`, days since). They are learned when the answers add up, count or compare what the tools gave.
- `{"$date": 1, "format": "%Y-%m-%d"}`: days from today. `{"$text": [...]}`: parts joined.
- Text with `{{what}}`, `{{product:/price|es}}`, `{{today+1|%d/%m}}`. In the answer also `{{#each search:/items limit 5}}{{#}}. {{./name}}{{else}}Nothing found{{/each}}` and `values: {name: reference}`.

## Reading pages with rules

A step that read a page becomes `page_fields {url, fields}`. The rules are learned from the pages of the cases and kept only if they give the known value on every one: structured data first, then meta tags, selectors and the text next to a label.

```json
{"price": {"kind": "money", "rules": [{"jsonld": "Product", "at": "/offers/price"}, {"css": "span.price-now"}, {"near": "Price"}]},
 "stock": {"kind": "number", "rules": [{"css": "#stock > b"}]},
 "results": {"each": "li.result", "limit": 20, "fields": {"name": {"css": "h2"}, "url": {"css": "a", "attr": "href", "kind": "url"}}}}
```

`kind`: `text number money date url raw`. Pages are loaded with the family's polite fetcher (the Hub's when it is there). When a field is missing the step fails and carries the page's text; new rules are learned from what the model answered, and have to read the earlier pages as well.

## Running

A request runs a procedure when it reads as one of its phrases and the values are believable for its parameters. A procedure that writes takes names, not sentences ("note down milk", not "note down that I do not want milk"). A request that only resembles it, or names what it is about («do the invoices thing with this one»), goes to the model with the procedure offered as a tool. "Run <name> with what=Blue mug" also works. The steps go through the normal tool dispatcher with the turn's owner, folder and approval gate. The chat shows them as tool calls and the answer ends with a line naming the procedure; that turn makes no model call, not even for the chat's title, so it also works while the model is unloaded.

- **Something fails.** The run stops at that step. The model receives the inputs, what every step answered, which check failed and what was found, and goes on from there. A field that moved keeps both places, so earlier answers still work; a tool that is gone is replaced by the call the model used; a step that answered well but had nothing to go on with opens a second way (when nothing was found for words somebody typed, the model answers: they may have meant something else). The new version is replayed against the new case and the earlier ones and is used at once if they pass. After three failures without a correction the procedure goes back to draft.
- **An answer called wrong.** "No, that is wrong" after a procedure's answer puts it in doubt: the model solves the next request that fits and the two are compared. If they agree the doubt is lifted; if not, a new version is made. After three the procedure goes back to draft.
- **A question.** A tool that answers `{"status": "needs_user", "question": "…", "options": […]}`, or a call that needs an approval, leaves the run `paused`. The next message in the chat, the approval card, or `resume` continues from that step; the reply reaches the tool as `args.answer`.
- **Rehearsal** (`mode: "rehearse"`). Reading steps run. Writing steps are reported as `would` with their arguments, unless they have `rehearse.args`.

Run states: `done failed paused rehearsed cancelled`. Step states: `done skipped failed paused waiting would`.

Scheduled: the task action `run_procedure` with the prompt `{"procedure": "<id or name>", "inputs": {...}}`; a normal scheduled task whose request fits a phrase runs it too.

## Tools and routes

`procedures_list`, `procedures_get`, `procedures_compile`, `procedures_run`, `procedures_edit`, `procedures_disable`, `procedures_versions` and `page_fields`, in the chat and in the built-in MCP server `procedures`.

```
GET  /api/procedures?status=&q=        procedures with their numbers, and what repeats
POST /api/procedures                   {name, steps, params?, phrases?, answer?, intent?, status?, origin?, source_ref?}
GET  /api/procedures/{id}?version=     in full, with cases and last runs
POST /api/procedures/compile           {cases?, scan?, days?, read_pages?, name?}
POST /api/procedures/{id}/run          {inputs, mode?, version?, workspace?}
POST /api/procedures/{id}/edit         {changes?, step?, note?}      a new version, tested against the cases
POST /api/procedures/{id}/status       {status: active | draft | disabled}
POST /api/procedures/{id}/version      {version}                     go back to one
POST /api/procedures/{id}/delete
GET  /api/procedures/{id}/versions     GET /api/procedures/{id}/runs
GET  /api/procedures/runs/{run_id}     POST /api/procedures/runs/{run_id}/resume {answer?, allow?}
```

From Python: `from src import procedures`, then `create`, `get`, `edit`, `run`, `resume`, `set_status`, `use_version`. Data: `DATA_DIR/procedures.sqlite3`. Deleting a conversation deletes the cases it left that no procedure uses.

## Limits

- Two ways at most, told apart by one condition. A third one is another procedure.
- Three cases with the same calls. A request solved each time by another route is not compiled.
- A value the model made up (a corrected brand name, a chosen category) is not explained and stops the compilation.
- Answers cut when an old conversation was stored cannot be learned from; `scan` says how many there were.
