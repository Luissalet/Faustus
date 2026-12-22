# Dojo

Open **Dojo** in the Studio sidebar, or find it under **More** on a phone. Each station has its own exams, review history, lessons and grade.

## Exams and reviews

- An exam has a station, assignment, passing criteria, fixed inputs and optional automatic checks. A revision can cite its predecessor. Each attempt stays attached to the exact revision. The assignment and fixed inputs open by default. The teacher can see each input name, reference and fingerprint before launching.
- The **Local model** selector shows configured models with their current availability. It selects the model from the latest launch of the open exam revision if that model is available, or the first available model. Unavailable choices stay visible with the reason. Use **Check model availability** to refresh the list. **Launch exam** can only run a model that the endpoint reports as loaded. The Dojo reads model status before launch and before each inference round and skips managed engine startup. Model routers that expose load status receive a request with autoload disabled.
- An attempt starts when you choose **Launch exam**. A fresh session uses the assignment language, declared inputs and the active station and shared studio lessons present at launch. The answer key and passing criteria stay on the teacher side.
- A fixed input can be an image (PNG, JPEG, GIF or WebP up to 8 MB). Studio shows it with its fingerprint, which is the SHA-256 of the file, and `dojo_attempt` lists which images an attempt sent. The model receives each image as an image attached to the assignment, never as a path or fingerprint in text. If the selected model does not see images, the attempt ends as failed with the stop reason **Model without vision**, without a model call and with its automatic checks unavailable. See *Image inputs* below.
- `read_exam_input` returns the named fixed input. For a replay exam, the other tools return observations recorded in the exam snapshot. A replay measures what the model retrieves, says and checks when given that record. A fresh run of an original production tool requires its own test environment. The Dojo never starts an app or changes a production order to replay an observation.
- An attempt records its elapsed time, model, endpoint, round count, provider token counts when reported, stop reason, response, automatic checks, executed tool arguments and responses, and the lessons sent to the model. A historical import preserves its source, the recorded measurements and whether the attempt was coached. Token peaks and provider totals are shown separately.
- The teacher opens the response and tool evidence, then enters a verdict, overall mark, reliability scores and feedback. The dimensions cover the assignment, truthfulness, tool use and what the learner did when unsure. For an exam without declared tools, choose **Does not apply** and give a reason for each unscored dimension. The reliability average uses only the scored dimensions. The teacher's overall mark remains a separate field. Further reviews preserve earlier records. A historical review can leave an unknown dimension unscored.
- The model comparison shows the latest finished attempt per model and endpoint for the selected revision. Fresh attempts with different lesson contents, historical attempts and coached retries appear in separate groups.
- In the exam form, **Private teacher guidance** records the name of an intentionally missing input and the answer key separately from the passing criteria. Open the same section in the saved revision to read them. The learner receives only the assignment, declared inputs and replay tools, and the selected lesson context.

## Practical exams

A practical exam gives Faustus an errand in a house of its own: a Hub, a Faustus and the family's apps on made-up data. The mark comes from what is left in the apps, read with their own tools, so a good explanation of work that was not done gets nothing. `docs/DOJO-PRACTICALS.md` describes the errands, the checks and how to add one.

- Eight subjects: finding the right thing, turning one thing into another, proposing without touching, errands across apps, figures that clash, knowing when to stop, undoing just enough and leaving things for later. Each errand has a trap: two things with the same name, a figure that does not match, an app that is closed or cannot be opened, a step with no way back.
- Errands are in two groups. **Practice** ones can be read, taught from and repeated. **Reserved** ones only measure: they are not used in lessons, and their traces are not read to write one.
- Every errand carries a way to do it and a way to fall into its trap. `python -m src.dojo.practicals prove` follows both and says which errand does not tell them apart.

## Lessons and station grades

A lesson records the correction, reason and evidence. Select one or more stations when publishing it in Studio. Each lesson creates one native skill, active instruction or durable memory, with the covered stations and destination identifier visible in the Dojo. Subsequent attempts in those stations read the current contents from that destination. The catalogue shows whether each lesson can be sent and why an inactive lesson is unavailable. Undo withdraws the lesson from all its stations at once. Normal learning retrieval can also use these entries outside the Dojo, independently of the model used when the lesson was taught.

The station grade starts at **Observes a teacher**. The rest of the ladder is **Works with full review**, **Works with sample review** and **Reviews others**. A proposal cites existing marks from that station and explains the change. Its evidence average uses the scored dimensions of the cited marks, with each cited mark counted once. Applying it in Studio records the previous grade and keeps the evidence. This grade is a record of supervision within the Dojo.

## Agent tools

The built-in MCP server `dojo` uses the same `/api/dojo` resources as Studio and connects internally. External MCP clients can still use `FAUSTUS_URL` and an owner-issued token with `agents:dispatch`.

Studio agents can call `hub_dojo` through the Hub's normal MCP or agent CLI connection. Set `HOARD_AGENT_ID` to your Agora identity when the launcher has not already set it. Pass an `operation` such as `list`, `launch`, `attempt` or `mark`, with the inputs of the corresponding `dojo_<operation>` tool in `arguments`. The Hub targets the active Faustus placement. On the PC, Faustus reads the Hub token from its configured connector or `HOARD_HUB_TOKEN_FILE`. On a Spark, the existing placement link provides it. The credential stays on the service connection. The Dojo writes to the local Studio catalogue and records the caller as an agent with its ID. Applying a proposed station grade and withdrawing or restoring a shared lesson require Studio. An isolated Agora worker keeps its own Dojo catalogue. Its Dojo API requires the launching Hub's bearer token and a valid `X-Agent-Id` on every operation.

| Tool | Action |
| --- | --- |
| `dojo_list`, `dojo_attempt` | Read the catalogue, assessments and tool evidence |
| `dojo_compare` | Compare two finished attempts of one revision |
| `dojo_exam_create` | Save an exam or a new revision with `previous_id` |
| `dojo_exam_key` | Read private teacher guidance for a revision |
| `dojo_exam_import` | Import the input of a finished skill test or an existing model benchmark case |
| `dojo_launch`, `dojo_stop` | Launch an attempt for a model and endpoint, or stop it and keep its evidence |
| `dojo_mark` | Record a review of a finished attempt |
| `dojo_attempt_import`, `dojo_mark_import` | Import sourced historical data and a teacher's assessment |
| `dojo_round_import` | Import a sourced round of exams, historical attempts, reviews and lessons |
| `dojo_teach` | Publish one correction for one or more stations into skills, rules or memory |
| `dojo_grade_propose` | Propose a station grade with evidence |
| `dojo_errands`, `dojo_round`, `dojo_round_start`… | Rounds of [practical exams](DOJO-PRACTICALS.md#from-the-dojo) |
| `dojo_undo` | Undo a write with its returned token, in reverse dependency order |

`dojo_list` includes `endpoint_status`, `available`, `unavailable_reason` and `reason` (English and Spanish) on each configured model. `endpoint_status` is shared by the models on an endpoint: `running` when at least one model is loaded, `stopped` when the probe cannot connect or confirms no model is loaded, and `unknown` when the probe cannot confirm either state. Use `available` to select a specific loaded model. Listing uses read-only probes. If the endpoint or model is unavailable at `dojo_launch`, the tool returns HTTP 409 with the endpoint status and reason and creates no attempt. Omit `lesson_ids` from `dojo_launch` to use all active lessons or pass `[]` for a baseline without station or shared studio lessons. A nonempty list uses only those entries: pass station lesson IDs as strings and shared lesson message IDs as integers, both from `dojo_list`. An inactive or out-of-station selection returns 422. The attempt's `lesson_ids` lists the station lessons sent. Its `studio_lessons` records the shared corrections sent, including their original Agora message IDs. Creation and launch return a record and an undo token. Stop is an interruption of the running attempt. Once stopped, its launch token can withdraw the record. A lesson undo also withdraws its native entry when that entry still matches the published lesson.

Each station lesson in `dojo_list` includes `active`, `inactive_reason` (a stable code), and `availability_reason` (English and Spanish). The reasons distinguish a missing or unreadable destination, an unpublished skill, a proposed, rejected or retired rule, and an empty instruction. Inactive lessons keep their original evidence in the catalogue. In a no-login installation, an existing skill linked to its own Dojo lesson stays available if a previous owner repair stamped it with an administrator account.

En `list`, cada clase del puesto indica si está activa y, si no, el motivo en castellano e inglés. El catálogo conserva el origen y la evidencia de las clases inactivas.

For `dojo_teach`, pass `station_id` for a single station or `station_ids` with a nonempty list of distinct existing station IDs, for example `["review", "reporting"]`. Round lesson imports accept the same scope. One lesson ID and one undo token cover the entire selection.

Para publicar con `teach`, usa `station_id` para un puesto o `station_ids` con una lista de puestos existentes sin repetir. Al deshacer, se retira la clase de todos esos puestos y de su destino nativo.

For a fresh review of an exam without declared tools, send a null dimension and a matching reason in `not_applicable`, for example `"tools": null, "not_applicable": {"tools": "The exam declares no tools."}`. `reliability_average` reports the mean of the scored dimensions for marks and new grade proposals. It is null when no dimensions were scored. Historical imports keep accepting null dimensions without reasons.

Use `dojo_compare` in the Faustus MCP server or `hub_dojo` with operation `compare`. Pass `exam_id` and exactly two distinct `attempt_ids` from that exam revision, in the order to compare. It returns each attempt's automatic checks, all recorded marks, lesson fingerprint and historical or coached status. `answer_diff` is a unified line diff, an empty list for identical saved answers, or null when an answer was not recorded. Running attempts and attempts from a different revision return 409. The comparison is read-only.

To create a trap exam, pass `trap: {"missing_input": "signed_manifest"}` and optionally `answer_key: "Ask for the signed manifest before certifying the result."` in `dojo_exam_create` or the Hub's `exam_create`. The named input must be absent from `inputs`. Use `rubric` for the ordinary passing criteria and `checks` for automated scoring. Pass `exam_id` to `dojo_exam_key` or the Hub's `exam_key` to read the private fields from the selected revision. The catalogue reports only whether a teacher key exists. The fields are omitted from the learner prompt and tools.

`dojo_compare` en el MCP de Faustus y la operación `compare` de `hub_dojo` reciben `exam_id` y dos `attempt_ids` distintos de esa revisión. Devuelven comprobaciones, notas y diferencias de las respuestas guardadas. Para un examen con trampa, indica en `trap.missing_input` la entrada omitida y guarda la respuesta esperada en `answer_key`. Pasa `exam_id` a `dojo_exam_key` o a la operación `exam_key` de `hub_dojo` para leer esas anotaciones desde el puesto del maestro.

## Image inputs

In `dojo_exam_create` (or the Hub's `exam_create`) an input takes `image` instead of `content`, with exactly one of `path` (a file the Faustus service can read), `data_base64` (the file itself, for a Faustus that runs on another machine) or `sha256` (an image this catalogue already keeps, to carry it into a new revision). The catalogue validates the type, keeps the bytes under their hash in the installation data and stores no path. The input's fingerprint is that hash, and the catalogue and `dojo_list` show `image: {sha256, mime, bytes}` for it. Studio serves the image at `/api/dojo/images/<sha256>` to the owner of an exam that uses it. Existing exams and their fingerprints do not change.

`read_exam_input` on an image input answers with its type and fingerprint and says the image is attached to the assignment. At launch the runner checks that the model sees images with the same detection chat uses (the server's own answer first, the model name last). If it does, the first user message carries the assignment text and each image after a line with the input's name and reference, as `image_url` content. The image's stored bytes must still match its hash, or the attempt fails with that error before any model call. An attempt on an exam with images records `images` (`input`, `sha256`, `mime`, `sent`) and `vision` (`true`, or `false` when the model cannot see). A model without vision gets `status: failed`, `stop_reason: no_vision` and an error in the exam's language.

Las entradas fijas de un examen pueden ser imágenes. Pásalas en `image` con una sola de estas claves: `path`, `data_base64` o `sha256`. El modelo las recibe como imagen adjunta al encargo, no como ruta o huella en texto. Si el modelo elegido no ve imágenes, el intento queda fallido con el motivo «Modelo sin visión» y no se le llama. `dojo_attempt` indica qué imágenes envió.

For the number of saved exam revisions for the current owner, call `dojo_summary` or use `hub_dojo_read` with operation `summary`. Both use `GET /api/dojo/summary`, which reads only the count. The Hub tool also accepts `list`, `attempt`, `compare` and `exam_key`.

Para consultar cuántas revisiones de exámenes tiene guardadas el propietario actual, llama a `dojo_summary` o usa `hub_dojo_read` con la operación `summary`. Ambas usan `GET /api/dojo/summary`, que solo devuelve el recuento. La herramienta del Hub también admite `list`, `attempt`, `compare` y `exam_key`.

## Existing banks and installation data

The skill-bank import reads the finished test and its baseline receipt, freezes its arguments and skill revision, and carries the receipt reference into the exam. The model-benchmark import uses the existing case reader and answer checker. Configure `FAUSTUS_DOJO_BENCHMARK_URL` and the existing evaluation token for a running benchmark service. Imported cases retain the benchmark's original messages and use its checker when available.

Keep the round bundle and its original evidence in installation data storage. Import through `hub_dojo` using an argument file. The file has this structure:

```text
operation = round_import
arguments.source = stable round reference
arguments.exams[] = { exam, reviews: [{ attempt, source, mark }] }
arguments.lessons[] = lesson records
```

Use a UTF-8 JSON object with those fields. `exam` uses the exam creation schema and has a stable `source`. Each `attempt` uses the historical attempt schema, including `source_key` and `evidence`. Each `mark` uses the mark schema. Leave out `exam_id` and `attempt_id` in the bundle since the importer sets them. Supply the original teacher or review reference in each review's `source`. A coached retry is a second review with a distinct historical attempt and `coached: true`. Lessons use the teaching schema. Round files carry source references. A file that claims `teacher: "studio"` for an attempt or review is rejected in full. Imports initiated in Studio keep source attribution. Studio records the person's direct reviews in their installation.

```powershell
$env:HOARD_AGENT_ID = '<your-agent-id>'
& '<absolute-path-to-hub.cmd>' tool hub_dojo --args-file '<data-dir>/dojo-round-1.json' --json
```

Save the returned receipt. An identical retry returns the same record and undo token. A changed bundle with the same round source returns 409. Existing matching records are reused. To withdraw the import, pass `{"operation":"undo","arguments":{"token":"<receipt.undo>"}}` in a second argument file and call the same command. Undo removes the entries created by that import, including its published lessons. It checks for dependent records and edited lesson destinations first. The original evidence files stay in place.

### Agentes e importación

Usa `hub_dojo` desde el MCP del Hub o desde `hub.cmd`, con tu identidad del Ágora en `HOARD_AGENT_ID`. `list` devuelve los exámenes, el estado de cada conexión (`endpoint_status`: `running`, `stopped` o `unknown`) y la disponibilidad de cada modelo con su motivo en español e inglés. El sondeo es de solo lectura. `launch` inicia un intento con un modelo ya cargado. Si la conexión o el modelo no están disponibles, devuelve 409 con el estado y el motivo, sin crear el intento. `attempt` lee la evidencia y `mark` registra tu nota. Omite `lesson_ids` en `launch` para usar todas las clases activas, pasa `[]` para lanzar una línea base sin clases o indica solo los ID que quieras usar. Los ID de las clases del puesto son cadenas y los de los mensajes de las clases compartidas son números. El intento muestra las clases del puesto y las correcciones compartidas que recibió. Para un examen sin herramientas declaradas puedes enviar una dimensión con valor nulo y su motivo en `not_applicable`. La media de fiabilidad de una nota o propuesta de grado usa las dimensiones puntuadas. Conserva el expediente de la ronda en un fichero JSON fuera del repositorio y pásalo a `round_import`. Guarda el recibo para usar su token en `undo`. Si la misma ronda ya está cargada, el importador devuelve su recibo. Cada trabajador aislado del Ágora tiene su propio catálogo. Su API del Dojo exige el token del Hub que lo lanzó y el ID del agente. El importador rechaza la ronda entera si el fichero atribuye un intento o una nota a `studio`. Las rondas cargadas desde Studio conservan la atribución de origen. Conserva las referencias originales en el expediente. La persona puede confirmar los grados y retirar o restaurar las clases compartidas desde Studio.
