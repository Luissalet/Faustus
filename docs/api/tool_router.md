# Choosing the tools of a turn

With every app connected Faustus has thousands of tools and a model can be given a handful per turn. `src/tool_router.py` chooses them: a small encoder turns the request and every tool into vectors, and a few signals decide with it. It runs on the CPU, needs no language model and answers in milliseconds.

Without a trained model in place nothing changes: tools are found as before, by words and general-purpose vectors. That is also what answers if the trained one fails.

## What it looks at

| Signal | What it is |
|---|---|
| `meaning` | How close the request and the tool are, by the trained encoder |
| `words`, `name` | The words they share, in the description and in the tool's name |
| `app_best`, `app_mean`, `topic` | How close the request is to that tool's app as a whole and to what people ask of it (`src/app_topics.py`) |
| `open_app`, `recent_app`, `recent_tool` | The app in front of the person and what the conversation has just used |
| `past` | The tools that solved the requests most like this one |
| `named_app`, `own` | The app is named; the tool is one of Faustus's own |

The weight of each one is in the model's `router.json`. A long message is also read by parts, so two errands in one message both get their tools. A request that only wants an answer ("thanks", "what do you think") is recognised, and then no tools are added to those the turn always has.

A request about things kept in an app also brings that app's first tools (`ToolIndex.app_kit`), as it does without the router; `subjects` in `router.json` says how near a request has to be to what people ask of an app with this model's vectors.

The answer carries how sure it is. When it is sure it offers few tools; when it is not, it offers more and fills in with the ranking of before.

## What it remembers

`src/tool_router_memory.py` keeps, for each request solved in a chat, its vector and the tools that worked, never its text. Deleting a chat takes the text away from where it is read; other people's requests are not used.

## New tools

A tool is read from its own name and description, so one that has just appeared is found without training. The index is brought up to date when the catalogue changes; with a new model it is rebuilt in the background while the current one keeps answering.

## Asking it

| Route | MCP tool | What it does |
|---|---|---|
| `POST /api/tools/route` `{text, before?, app?, item?, limit?}` | `tool_route` | Tools in order with their score, the app, `talk` (0 to 1: only conversation), `sure` (0 to 1), `offered` (the names a turn would get), a matching procedure, the milliseconds and `complete` (false while the tools of an app that has just connected are still being read) |
| `GET /api/tools/router` | `tool_router_status` | The model in use, how many tools it knows and how many requests it remembers |
| `POST /api/tools/router/use` `{folder}` | `tool_router_use` | Puts a model in place; without a folder, takes it away |

All of them are for administrators. Settings → Tools has the same: which model is in use and a box to try a request. The setting `agent_tool_router` turns it off.

## The model

Four files in `<data>/tool_router/`: `model.onnx`, `tokenizer.json`, `encoder.json` and `router.json`. The repository does not carry one: the weights learn from a person's requests and stay in their installation. Faustus leaves `tools.json` there (every tool as the model reads it) for the training of the next one, which Pygmalion does with one button, from the model in use or from a public base.
