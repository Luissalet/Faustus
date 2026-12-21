# Test users

Somebody opens an app for the first time, with one errand and no manual. Module `src/test_users/`, screen `/test-users`, MCP server
`mcp_servers/test_users_server.py`.

| File | Does |
|---|---|
| `apps.py` | prepares a checkout of an app (Python and Node dependencies, compiled page) and runs a throwaway instance: own port, own data folder |
| `fence.py`, `fence.cjs` | loaded first in the instance: it cannot call Faustus, the Hub, the local models or the network of the house, only itself and the internet. The browser has the same fence |
| `errands.json`, `errands.py` | the catalogue and its edits; sample data; how to tell that an errand is done |
| `visitor.py` | the person: gets the picture and the texts that show, never the hidden names; keeps a diary; measures; the worst snag |
| `film.py` | the diary as a video of less than 40 seconds |
| `page.js`, `signals.py` | the walk without a model |
| `mend.py` | a change for the snag, tried in a copy of the app with a second visitor |
| `night.py` | the night round and the piece it leaves in `src/night` |
| `service.py` | sessions, storage, checkouts brought from the Hub |

## Where the apps come from

`test_users_apps_dir` (folders separated like `PATH`, each with checkouts inside) and, for the rest, the Hub: `GET /api/app-source/<app>` gives the last
commit of the version installed there. It is kept in `<data>/test_users/apps/<app>` and renewed when the commit changes. An app takes part when its
manifest declares `x-family.isolated_instance`.

## Errands

```json
{"id": "itv", "es": "Apunta que la ITV del coche caduca el {say:03-03}.", "en": "…", "clicks": 4,
 "check": {"tool": "deadlines_list", "args": {"filter": "all"}, "has": ["itv|mot", "{next:03-03}"]}}
```

`check` is one of `{"answer": pattern}` (what they say they found out), `{"screen": pattern}` (what shows at the end) or `{"tool", "args", "has"}`: the smallest
record in the tool's answer that contains every pattern. Patterns ignore case and accents. `{next:MM-DD}` and `{day:+N}` are ISO dates; `{say:…}` is the same
date as a person says it. `sample` (per app and per errand) prepares data with the app's tools. An errand that is already done before starting is refused.
Edits live in `<data>/test_users/errands.json`; `"off": true` puts one aside.

## What is measured

A visit: steps and steps over `clicks`, presses without effect, times back to a screen already seen, doubts, waits of more than a second without a sign,
words they did not understand, whether it got done and whether they believed it.

A walk, at 1280 and 390 px: script errors, answers with an error, internal values on screen, buttons without effect (pressed twice from a clean state),
controls under something else, overflow, cut texts, controls without a name, silent waits, focus lost or not moved to a dialog, contrast, small targets.

## API (admin only)

| Route | Does |
|---|---|
| `GET /api/test-users` | apps, errands, last visits, last walks, live sessions |
| `POST /api/test-users/sessions` | `{app, errand, persona?: calm\|hurry, device?: desktop\|phone, lang?, by?: model\|words, model?}` or `{app, kind: "signals"}` |
| `GET /api/test-users/sessions[/{id}]`, `POST …/{id}/stop`, `POST …/{id}/delete` | one runs at a time; the rest wait |
| `GET /api/test-users/visits/{id}/files/{name}` | `film.mp4`, `film-poster.jpg`, `01.jpg`… |
| `GET /api/test-users/signals/{app}` | the last walk; `?format=md` as a list |
| `POST /api/test-users/errands/{app}`, `POST …/{app}/{id}/reset` | save an errand, drop an edit |

Tools: `test_users_list`, `test_users_visit`, `test_users_walk`, `test_users_session`, `test_users_sessions`, `test_users_stop`, `test_users_signals`,
`test_users_errand_save`, `test_users_errand_reset`.

## At night

With `test_users_night` on, the night turn sends up to four visitors (errands never tried first, then the ones of apps that changed), takes the worst snag not
already on the table and asks the model for a small change. The change goes into a copy of the app, the copy is compiled and another visitor tries the same
errand; it is only delivered when that one gets it done and hurts less. The app's own tests are not run, and the piece says so. Keeping the piece puts the change on
a branch `test-users/…` of the app's repository through the Hub, without touching its work folder; taking it back removes the branch. Without a change, the piece is just the film.
Then it walks up to two apps that changed.

## By hand

`by: "words"` needs no model: it presses what looks most like the errand. It shows where the labels do not say what they do, and little else.
