# Studio: design

The values live in `studio/src/styles/tokens.css`; the shared parts in `base.css`, `components.css` and `shell.css`. A colour, a size or a radius written by hand in a screen is a mistake: `tests/test_studio_guards.py` looks for them. Living samples: `studio/src/gallery/`.

## Principles

1. **The content rules.** More frame than content on a screen means there is frame to take away.
2. **Light is information.** What is chosen, what is working and the main action are lit. Nothing else is.
3. **One accent.** Amber belongs to the action, not to the app: one primary button for each area.
4. **Glass only where it floats.** Bars, side panels, menus and dialogs. What is read sits on an opaque surface. No glass inside glass.
5. **Weight and tone before size.** A title is whiter and heavier, hardly ever larger.
6. **Each thing in its own shape.** A chapter is a page, a table is a table, a piece turns. No equal cards with a drawing.
7. **No explaining the screen.** Labels with clear verbs. What needs a sentence has it in a tooltip.

## Measures

| | |
|---|---|
| Text | 11.5 small datum, 12.5 datum and dense table, 13 body, 15 title, 19 the largest. In `rem`: Appearance scales them |
| Reading | Literata 15.5 / 26, 50 to 75 characters a line |
| Weights | 400 normal, 500 name, 600 title |
| Ink | `--fs-text-1` names and values, `-2` secondary, `-3` labels and times, `-off` disabled only |
| Space | Steps of 4: 4 inside a control, 8 between controls, 12 panel margin, 16 dialog |
| Radius | 3 badge, 5 control and row, 7 panel and menu, 11 window. Paper and pictures 2 |
| Height | Control 28 (24 small), row 30, bar 40, status line 26. On a phone: control 40, row 44 |
| Motion | 90, 150 and 200 ms, one curve. Nothing moves with reduced motion |

## The window

Bar (40): sections, search, personal tools, theme, notices, settings. Status line (26): what is running, the night turn, this PC and the other machines. A screen starts with one line: its name, what there is in it, its actions; then the content over the whole width. A detail pane appears when something is chosen, never empty.

On a phone the sections go to the bottom, the actions within reach of the thumb, and a screen with panes becomes views with a row that names them.

## Theme

Dark and light share every name. The page (`--hoard-papel-2`) is warm in the dark and white in the light. A palette chosen in Appearance replaces these colours through `user-theme.css`.

## Rules that save time

- `base.css` states the whole box of a native control: a rule for an `input` or a `button` needs at least `.fs-app .class`.
- `.fs-app summary { all: revert }`: a styled `summary` needs that specificity and its own `box-sizing`.
- A field with an icon is one box: the wrapper's. Name it `…__search` and `base.css` does the rest.
- Lists of more than a hundred rows only paint what is seen (`content-visibility` or the virtual list).
