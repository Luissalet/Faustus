# Mini apps

A mini app is a small app made from a sentence: «make me a laundry counter», «a wheel with my recipes», «a board for the points of the game». Faustus writes it, uses it to see that it works, and shows it working in the conversation. Saved, it has its own window, its place on the Desk of the Hub and its address on the phone.

Code: `src/miniapps/` (its `__init__.py` says what each file is), `routes/miniapp_routes.py` (every address in its header), `src/agent_tools/miniapp_tools.py`. A mini app is a user panel (`src/panels.py`) written with a kit: the folder, the versions and the database are those of the panel.

## Making and changing

| | |
|---|---|
| In the chat | «hazme…», «ponle un botón para deshacer», «apunta una de color», «vuelve a la versión anterior» |
| Mini apps and panels screen, `/apps/` | one box; the work goes on if the page is closed or Faustus restarts |
| Tools | `miniapp_make`, `miniapp_change`, `miniapp_list`, `miniapp_data`, `miniapp_keep`, also in the `panels` MCP server |
| HTTP | `POST /api/miniapps/make {request, uris?}` and `POST /api/miniapps/{id}/change {request}` answer with a job; `GET /api/miniapps/jobs/{job}` |

The model of the conversation passes on the person's words. A separate call writes the code with the guide of the kit (`guide.md`), the two finished apps nearest to the request and real samples of the other apps it talks about. The app is then used in a headless browser on a copy of its data (`probe.py`): everything that can be pressed is pressed, on a wide screen and on a phone, empty, and with the clock four hundred days ahead. What fails goes back to the model, up to three times, with the line that fails.

If the model is away, the request waits and goes on by itself when it is back, for up to two weeks, also if Faustus restarts in between; the page says when that will be, if it is known. In a conversation nothing waits, because there the model is already answering.

A change runs on a copy of the real data first. It cannot lose a list that holds something, and a control that disappears without having been asked for is put back. If it does not work, the app stays as it was. Each change is a version with the words that asked for it; going back can take the data back too.

## What it keeps

Named lists of items and single values, in the app's own database (`data.py`). Every change is logged, so the data can be read, or put back, as it was at any moment. Two devices working at once keep both changes; without a network the changes wait in the device and go up later. `GET /api/miniapps/{id}/data.json` downloads everything.

A sentence can be written in an app that is closed: `POST /api/miniapps/{id}/tell {text}` («apunta una lavadora de color») answers with what was written and with the operations that undo it. What can be understood from what the app already keeps needs no model (`tell.py`); the rest is read by the person's model with the code of the app in front, and it asks back instead of guessing.

## Years from now

- The page is stored with the kit it was tested with (`panels/_kits/<build>`), and asks nothing of the internet.
- Once a week, and after an update that brings a new kit, each saved app is tried again on a copy of its data. It moves to the new kit only if it works with it (`health.py`). One that stops working says so in its window, with a button to mend it.
- **Download as a file** gives one HTML file with the kit, the data and the pictures. It opens from the disk without Faustus, and it can be brought back.
- What is deleted can be recovered for a month.

## The other apps

An app reads the things of the family and calls their tools through the Hub, with the materials and the tools each app declares: `useThings('cookhoard/recipe')`, `readThing(uri)`, `callApp('cookhoard', 'shopping_add', {…})`, `sendTo('presentation', …)`. It can also ask the person's model (`askModel`), give a notice now (`notify`) or leave one for later (`remind`), also with the app closed.

The saved ones answer `/api/family/things`, `/things/preview` and `/material` as `hoard://faustus/miniapp/<id>` (`things.py`): the Desk shows them with a picture of how they are now, they can be compared with an earlier version, their longest list goes to a spreadsheet (`table/csv`), and any thing of another app can become a mini app (**Convert to → Mini app**, on the Desk and in each app).

## The window

`/apps/<id>` is the bar around the app: save, change, versions, data, code, phone, file. It frames `/apps/<id>/page`, the app itself. `/apps/<id>?in=chat` is the same in a conversation. Both have a service worker and a manifest, so a phone can add them to its home screen and open them without a network.

## Writing one by hand

`GET /api/miniapps/{id}/code` and `PUT` the same address, or **Code** in the menu of the window. The guide of the kit is `src/miniapps/guide.md`; `src/miniapps/patterns/` has six short apps to start from. The ones in `src/miniapps/examples/` are ready to use without a model: each went through this same making and testing, from the sentence that goes with it. Each is in Spanish (`<id>.js`) and in English (`<id>.en.js`) over the same names of its data; the list (`GET /api/miniapps/examples?lang=`) and the ones in use follow the language of the interface (`POST /api/miniapps/{id}/language {lang}`) until somebody changes them.

## Tests

`tests/test_miniapps.py` (without a browser) and `tests/test_miniapps_kit.py` (with one: every finished app today, empty, on a phone and in a year; an app in a file; two windows and a cut network).
