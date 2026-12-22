# How a mini app is written (kit 1)

One plain script, no imports, no build, no HTML page: everything below is already a global. It declares components (functions) and ends with `run(Name)`.
Components return html`…` (htm, the JSX of plain JavaScript): `${}` for values, `onClick=${() => …}`, `<Tag prop=${x} flag />`, close every tag. Kit components and your own are used by name: `<Button>`, `<Ficha>`.

```js
function Agua() {
  const vasos = useList('vasos', { order: 'newest' });
  const hoy = vasos.filter(v => sameDay(v.at));
  return html`
    <App title="Agua" summary=${plural(hoy.length, 'vaso', 'vasos') + ' hoy'}>
      <Big value=${hoy.length} label="vasos hoy" />
      <Row><Button main big icon="plus" onClick=${() => vasos.add({})}>Un vaso</Button></Row>
      <List of=${hoy} empty="Hoy todavía nada" item=${v => html`<Item title=${time(v.at)} onRemove=${() => vasos.remove(v)} />`} />
    </App>`;
}
run(Agua);
```

## What it keeps
Everything the person would miss goes in `useList` or `useValue`: it is saved, shared by the phone and the PC, and can be undone. `useState` is only for what may be forgotten (a search box, an open dialog).
- `useList(name, {order, seed})` → an array of items `{id, at, …yours}` with `.add(obj | [objs])` (returns the item; sets `id` and `at`, the local time), `.update(item | id, patch | old => patch)`, `.remove(item | id | [items])` (offers undo by itself), `.clear()`, `.move(item, index)`, `.get(id)`. `order`: `'newest'`, `'oldest'` (default), `'manual'`, a field `'nombre'`, `'-precio'`. `seed`: items to start with. It is a normal array: map, filter, reduce, find. Never change an item in place: `update` it.
- `useValue(key, initial)` → `[value, set]`; `set(v)` or `set(old => v)`.
- `useTimer(key, {minutes | seconds, text, onEnd})` → `{left, elapsed, total, running, ended, start(), pause(), reset()}`: goes on with the app closed and tells the person at the end. Without minutes it is a stopwatch. Draw it with `<Clock of=${t} />`.
- `undo()`, `<UndoButton />`; the window already has an undo button and Ctrl Z.

## The page
- `<App title summary actions tabs tab onTab wide footer>`: always the outermost. `summary` is one useful live line that is shown outside the app («3 esta semana»). `actions`: buttons of the title bar. `tabs=${['Hoy','Todo']} tab=${tab} onTab=${setTab}`. `wide` for tables and boards.
- `<Section title count detail action fold>` (`fold="closed"` starts folded), `<Row between end top nowrap>`, `<Stack tight>`, `<Grid min=${160}>`, `<Split side=${…} width=${264}>` (a second column on wide windows, below on the phone).
- `<Big value label detail unit tone size>` the one figure that matters, `<Facts items=${[{label, value}]} wide>`, `<Text quiet small reading>`, `<Paper title>` (long text to read), `<Badge tone>`, `<Notice bad action>`, `<Empty title detail action>`, `<Loading>`, `<Icon name>`. Tones: `good`, `bad`, `on`.
- `<List of item empty limit reorder>` with `item=${x => html`<Item …/>`}`; `reorder` needs a whole list with order `'manual'`. `<Item title detail after icon photo done on onClick onCheck onEdit onRemove actions>`: `after` is what goes on the right, `onCheck=${v => …}` shows a checkbox, `on` marks the chosen or leading one.
- `<Table of columns add empty sort onPick wide>`: columns `{key, label, type, options, total, get, format, width, edit: false}`, type `text number money percent date check choice`. Cells of a kept list are edited in place; `add` puts a row; `total: true` adds up; `get: row => …` computes.
- `<Board of by columns card>`: cards moved between columns; `by` is the field that says the column. `<Deck of card onKeep onDiscard yes no>`: one card at a time.
- `<Chart data kind goal unit height format>`: data `[{label, value, on}]` or `{label: value}`; kind `bars` (default), `line`, `area`, `parts`; `on: true` marks today. `<Meter label value max detail active>`, `<Month marks=${{'2026-12-03': 2}} onPick value>`.
- `<Wheel options onPick label empty>`: options are texts or objects with `title` and optional `weight`; `onPick(option)`.

## Buttons and fields
- `<Button main big danger quiet small wide icon keys disabled sure on onClick>`: one `main` per page. `sure="¿Borrar todo?"` asks first. `keys="n"` gives it a key. A promise from onClick shows it is working and reports the failure.
- `<Field label type value onChange options placeholder unit min max step>`: `onChange` gets the value itself, not an event. Types: `text long number money date time month choice check color photo thing tags`.
- `<Form fields=${[{name, label, type, options, required, default, min, check: (v, all) => 'why not'}]} onSave=${obj => …} save="Añadir" inline value onCancel />`: checks what is required and empties itself.
- `<Add placeholder onAdd=${text => …} />` one line and Enter. `<Choice options value onChange label clear />`, `<Check label value onChange />`, `<Switch …/>`, `<Slider label min max step unit value onChange />`, `<Stepper label value onChange min max step big />`, `<Search value onChange />`, `<Tabs>`, `<Photo value onChange label />` with `<Picture src=${value} />`.
- Dialogs: `await sure('¿Empezar otra?', {detail, yes, danger})` → true or false; `await askFor('Título', fields, {value})` → object or null; `<Dialog title open onClose actions>`. `toast('Copiado')`. Never `alert`, `confirm` or `prompt`.

## Helpers
- Dates are texts. `now()` instant, `today()` `'2026-12-22'`; `dayKey(x)`, `monthKey(x)`, `addDays(x, n)`, `addMonths`, `daysBetween(a, b)`, `weekStart(x)`, `lastDays(7)` → keys, `monthDays(x)`, `sameDay(a)`, `sameWeek(a)`, `sameMonth(a)`, `sameYear(a)` (against now).
- To show them: `day(x)` «jue 24 dic», `day(x, 'short' | 'long' | 'week' | 'month')`, `time(x)`, `when(x)` «hoy 14:05», `ago(x)` «hace 3 días», `num(x, decimals)`, `money(x)`, `pct(0.12)`, `dur(seconds)` «1 h 30 min», `clock(seconds)` «1:30», `plural(n, 'uno', 'muchos')`.
- `sum(list, field | fn)`, `avg`, `groupBy`, `countBy`, `sortBy(list, field | fn, desc)`, `pick(list, weight)`, `shuffle`, `roll(6)`, `range(n)`, `clamp`, `matches(text, search)`, `uid()`, `beep()`, `useKey('a', fn)`, `useTick(1000)`, `copyText(t)`, `saveFile(name, text)`, `toCsv(rows, columns)`.
- Preact hooks: `useState useEffect useMemo useRef useCallback`.

## The other apps
- `useThings({type, app, q, limit})` → array of `{uri, title, summary, type, app, updated}` with `.loading`, `.error`, `.reload()`; the last answer is kept, so it is also there with that app closed. `<ThingItem of=${x} />`, `<Thing uri />` (preview), `<PickThing type value onChange />` (`value` is `{uri, title}`), `openThing(uri)`.
- `await readThing(uri, 'text' | 'json' | 'table')` or `useThing(uri, 'json')` → `{data, loading, error}`: its content.
- `await callApp(app, tool, args)` → what the tool answers. `await sendTo(uri | text, 'cicero' | 'deck' | 'document/pdf', {title})`: make something in another app with it.
- `await askModel(prompt, {json: {ideas: ['texto']}})` → the shape you ask for, or text. `notify(text)`, `remind(key, {at | minutes, text})`: a notice even with the app closed; `forget`.
- Only apps, tools and fields listed in the request: never invent one. Handle `loading` and `error`; an app may be closed.

## What makes it good
- It does what was asked, whole, and nothing that was not asked. The first thing on the page is what is used every day; settings go last, folded.
- Texts in the language of the request, short, capital only at the start, no emoji, no exclamation marks, no sentence that explains the page. Buttons say what they do: «Añadir jugador»; one that can do nothing now is `disabled`.
- It has to make sense empty (say how to start), with one thing and with five hundred, and a year from now: no fixed years, no `list[0].x` without looking, no division by zero.
- No styles unless something cannot be done with the kit. Then `var(--hoard-tinta)`, `--hoard-tinta-2`, `--hoard-tinta-3`, `--hoard-alza`, `--hoard-pozo`, `--hoard-acento`, `--hoard-bien`, `--hoard-peligro`, `--hoard-linea-suave`; never a fixed colour, a gradient or an external address (no CDN, no images or fonts from the internet).
