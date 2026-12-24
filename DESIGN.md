# Studio: design

The values live in `studio/src/styles/tokens.css`; the shared parts in `base.css`, `components.css` and `shell.css`. A colour, a size or a radius written by hand in a screen is a mistake: `tests/test_studio_guards.py` looks for them. Living samples: `studio/src/gallery/`.

## Principles

1. **One main action for each area.** The coral of the brand (`--fs-brand`) is for it and for what is chosen. A destructive action has its own, deeper red (`--fs-danger-solid`).
2. **Text on any surface passes AA.** Every pair of `--fs-text-*` and `--fs-surface-*` is measured in both themes (`tests/test_p1_a11y03_contrast.py`).
3. **Four surfaces, from back to front**: `--fs-canvas`, `--fs-surface-1`, `-2` and `-3`. A border or the next surface separates, not a shadow.
4. **A long thing scrolls inside its own box.** A line of code or a table never widens the column it is in.
5. **No explaining the screen.** Labels with clear verbs. What needs a sentence has it in a tooltip.

## Measures

| | |
|---|---|
| Letter | Inter for the interface, Fira Code for code |
| Text | 0.8125rem labels, 0.9375rem body, 1.25 to 1.5rem titles, 1.75 to 2.25rem the name of a screen. Appearance scales them |
| Ink | `--fs-text-1` names and values, `-2` secondary, `-3` labels and times |
| Space | `--fs-space-1` to `-7`: 4, 8, 12, 16, 24, 32, 48 |
| Radius | 6 control, 10 panel, 14 preview, pill for chips |
| Height | Control 28, 36 and 44. On a phone the small one is never under 32 |
| Motion | 120, 180 and 240 ms, one curve. Nothing moves with reduced motion |

## The window

The mark at the top left, the sections below it, then the personal tools, the panels and Settings. Each screen starts with its name, a line that says what it is and its actions. On a phone the sections go to a bar at the bottom.

## Theme

Dark and light share every name; without a choice, the system's rules. A palette chosen in Appearance replaces these colours through `user-theme.css`, so a screen only uses the names. The ember behind the headings and the clipped corner of a message come from the `--fs-ember*` and `--fs-chamfer*` tokens.

## Rules that save time

- `base.css` states the whole box of a native control: a rule for an `input` or a `button` needs at least `.fs-app .class`.
- `.fs-app summary { all: revert }`: a styled `summary` needs that specificity and its own `box-sizing`.
- A grid that holds text of the person or of the model takes `minmax(0, 1fr)`: with `auto` it grows to its longest line.
- Lists of more than a hundred rows only paint what is seen (`content-visibility` or the virtual list).
