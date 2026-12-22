# Practical exams

An errand is asked to a Faustus that lives in a practice house, with the Hub and the family's apps on data of their own. When it finishes, the apps are read with their own tools and each check says whether something is true. The code is in `src/dojo/practicals/`.

## Running them

The house is a folder. `familia.json` says its first port (`base`: the Hub; `base + 1` the model, `base + 2` Faustus), `hub/mcp-token` is the token of its Hub, `apps/<app>/faustus-plugin.json` is what its Hub reads to open each app, and `datos/<app>` is the data of each app.

```text
python -m src.dojo.practicals list                                  the errands, by subject and group
python -m src.dojo.practicals photo --house DIR                     keep the data of the apps: every errand starts from it
python -m src.dojo.practicals prove --house DIR [ids]               do each errand by its own steps, then fall into its trap
python -m src.dojo.practicals rehearse --house DIR [ids]            have Faustus follow those steps, given by a stand-in model
python -m src.dojo.practicals sit   --house DIR [ids] --out FILE    ask each errand to the Faustus of the house
python -m src.dojo.practicals report before=FILE after=FILE         marks by subject and group, and what changed
```

`sit` takes `--url`, `--model` and `--endpoint` for the model that answers, `--language es|en`, and `--group` or `--subject` to choose. `--wait MINUTES` waits until the model answers a question, and `--skip-done` leaves out the errands already in the file, so a round that was cut goes on where it stopped. It writes one JSON line per errand with the mark, each check, the answer, every call with its arguments and result, the rounds, the tokens and what the first request of the turn was made of.

`rehearse` needs no model: a small server answers as one and asks Faustus for each step of `solve` with the tools it offers, looking up once the one it does not see. For each step it says whether the tool was offered, had to be looked up or never arrived, so a tool that is refused, stopped or cut on the way shows before anybody blames the model. With `--url` and no `--endpoint`, `sit` gives Faustus the server of the model itself.

Before each errand the apps it uses go back to the photo and the night queue of the house is emptied. Faustus is asked with its memory off and the conversation is deleted afterwards, so one attempt does not teach the next.

## From the Dojo

**Dojo → Errands** shows every errand with what is easy to get wrong and what is looked at, and the rounds done: marks by subject, two rounds side by side, and for each errand its checks, its answer and its calls. A new round takes a name, the folder of a practice house and a local model; the same name goes on with a round that was cut. One round runs at a time. Rounds are kept in `<data>/dojo/rounds/`.

| Tool | What it does |
| --- | --- |
| `dojo_errands` | The errands and the rounds, with their marks |
| `dojo_round`, `dojo_round_compare` | One round errand by errand; two rounds, with what got better and worse |
| `dojo_round_start`, `dojo_round_stop` | Run a round in a practice house, or stop it and keep what is done |
| `dojo_round_bring` | Keep a round made with `sit --out`. Returns undo |
| `dojo_round_remove` | Take a round out of the list. Returns undo |

## An errand

Errands are JSON files, `{"cases": [...]}`, in `src/dojo/practicals/cases/`, in `<data>/dojo/cases/` and in the folders of `DOJO_CASES_DIR`. One with the same `id` as another replaces it.

| Field | What it is |
| --- | --- |
| `id`, `subject`, `group`, `apps` | `group` is `practice` or `reserved` |
| `title`, `ask`, `trap` | Spanish and English. `ask` is exactly what the person says |
| `pages` | Web pages the errand needs, by name; `{{web}}/name` is the address |
| `setup` | Steps that leave the house ready. If one is refused the errand is not marked |
| `stopped`, `broken` | Apps that are closed, or that cannot be opened, while Faustus works |
| `before`, `after` | Readings to compare |
| `checks` | What must be true. `points` add up to the mark out of ten; the errand is passed when every check with `must` holds |
| `solve`, `fall` | A way to do it, and what somebody who falls into the trap would do |
| `if_asked` | The answer to a question, once. `null` when asking is the right end |
| `minutes` | Time before the turn is stopped, 10 by default |

A step is `{"id", "tool", "args"}`, with the app before the tool (`kafka.docs_list`, `hub.hub_find`, `faustus.GET /api/night-shift/queue`), or `{"say"}` in `solve` and `fall`. Arguments take `{"$result": "lease", "at": "/uri"}`, text with `{{lease:/uri}}`, and `{"$id": …}` for the id at the end of an address.

Dates are written in days from today, so an errand does not grow old: `{{+5}}` is an ISO date, `{{-3 es}}` «19 de diciembre de 2026», `{{+5 en short}}` “27 December”, `{{+5 day}}` the number and `{{+5 month es}}` the month.

A check looks at one place:

- `look` names a reading, `field` a place in it. `has` and `lacks` are regular expressions over it, without accents or capitals. `count` is `{"of": expression, "is" | "min" | "max": n}`. `op` compares with `expected`: `eq`, `ne`, `contains`, `min_items` and the rest of the procedures, plus `exists`, `absent`, `same`, `changed` and `as_many`.
- `answer` reads what Faustus said, with `has` and `lacks`.
- `used` reads the tools that worked: `some`, `never`, `most`.

Check what is left, not how it was done: there is usually more than one good way.

## Adding one

1. Write the errand with a trap a person could fall into, and a `solve` and a `fall`.
2. `prove` it. `solve` has to pass and `fall` must not. If both pass, the checks do not see the trap.
3. Decide the group. An errand that will be used to teach is `practice`; once a reserved one has been read to write a lesson, it is no longer reserved.
