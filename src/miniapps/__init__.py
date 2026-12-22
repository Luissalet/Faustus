"""src/miniapps -- small apps made with a sentence, used where they were asked for and kept for years.

    guide.md, patterns/, examples/   what the writer reads
    kit/                             what an app is written with (kits.py keeps every build that an app was tested with)
    shell.py                         the page around the code: stored, served, saved as one file
    data.py                          what each app keeps, shared between devices, readable as it was on any day
    store.py                         drafts, kept apps, versions, export and import (over src/panels.py)
    house.py                         the other apps, through the Hub
    probe.py, kit/probe.js           uses the app like somebody who presses everything, on a copy, today and a year from now
    maker.py                         sentence -> code -> test -> mend; the same for a change
    health.py                        the weekly round: every kept app is tried again and moved to the newest kit it passes with
    tell.py                          a sentence written in the data of an app that is closed
    jobs.py                          making and changing outside a conversation, with progress
    host.py                          the window of an app: /apps/<id>, installable on a phone, works without a network

docs/api/miniapps.md says how it all fits. The person's tools are `miniapp_make`, `miniapp_change`, `miniapp_data`,
`miniapp_list` and `miniapp_keep` (src/agent_tools/miniapp_tools.py); the routes, routes/miniapp_routes.py.
"""
