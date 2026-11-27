# Vitruvius app scope for production workers

Declare the tools you need under `file_scope.apps.vitruvius` when launching a
worker for a production order job. Calls use `hub_call_app` with
`app: "vitruvius"`, the exact tool ID and its native arguments.

1. Call `app_project_create` with a `name` beginning with
   `Encargo del aprendiz · ` and a title. Use the returned project `id` in later calls.
2. Read the source with `app_project_get` and edit HTML elements with
   `app_project_edit_source` or `app_project_canvas_edit`. To replace whole
   source files, including CSS, declare `app_project_update` and pass your
   project's `id`, a non-empty `expected_revision` read with `app_project_get`,
   and `files` as a map from paths to replacement text. Updates accept
   `layout.html`, HTML under `pages/` and `.css`, `.js` and `.svg` files
   under `assets/`. Each file may use up to 256 KiB of UTF-8 text, with 1 MiB
   in total per call. Use relative paths with forward slashes and ordinary
   file names that also work on Windows.
   Custom initial files can also include `project.json`. Server code stays
   outside both operations. The update accepts only these three arguments.
   Pass `include_files: true` to `app_project_create`, `app_project_get` or
   `app_project_edit_source` to receive project files, including the tokens
   in `project.json`. Vitruvius checks for conflicts with the expected revision.
   If a file changed in the meantime and conflicts with your edit, read the
   current source before retrying. Undo an edit with the returned
   `app_project_undo` call.
3. Start the preview with `app_project_preview`. Use the same `id` to act on
   the canvas, read selections and read comments. The cursor uses the worker's
   assigned identity.
4. Capture the project with `app_project_render`. Pass the `revision` returned
   by the edit to capture that exact version, and request `detail: true`
   for the complete receipt. Pass a capture ID from this project as
   `render_id` to `page_check`, `design_lint` or `design_critique`.
   Read an existing design system by its exact ID with `tokens_get`.
   After a successful read, pass that ID as `tokens_id` in the lint or critique.
5. Finish with `app_project_archive`, the current `expected_revision` and `confirm: true`.
   The returned undo restores the same project.

`design_brief` provides design guidance. The private receipt for the worker
and task stores the project ID, the latest observed revision, and the
validated capture and token IDs. A resumed runtime announces the project ID
and revision to the model. A repeat create call includes the same information
if the ID is known. Read the current revision with `app_project_get` when the
receipt only has an ID. If the creation reply is lost, a
second creation is refused because the first may already have succeeded.
A definite app rejection with a typed 4xx error and no project ID lets the
worker correct the arguments and retry.

For a replacement, the Hub must pass `vitruvius_receipt_agent` in the private
launch scope after authorising the handover of the same task. It points to
the original receipt owner, whose runtime data is in a sibling directory.
Retain that value in the launch scope for later continuations and handovers.
The replacement uses its own identity for calls.

For a scoped worker, `page_check` accepts only the ID of a capture from that
worker's project. The scope rejects `html`, `path` and `url` before dispatch.
The app still has to open the capture. If it reports `not_found` because the
render has no saved source, the checker has returned no verdict.

An `id` from another project is refused with `worker_project_not_owned`.
Project listing, deletion, export and the general project runtime tool are
outside this scope.

## Ámbito de aplicaciones para trabajadores de producción

Declara las herramientas que necesites en `file_scope.apps.vitruvius` al lanzar el
trabajador para un trabajo de una orden. Llama a `hub_call_app` con
`app: "vitruvius"`, el identificador exacto de la herramienta y sus
argumentos nativos.

1. Crea el proyecto con `app_project_create` y un `name` que empiece por
   `Encargo del aprendiz · ` seguido de un título. Usa el `id` devuelto en las
   llamadas siguientes.
2. Lee la fuente con `app_project_get` y edita elementos HTML con
   `app_project_edit_source` o `app_project_canvas_edit`. Para reemplazar
   ficheros completos, incluido el CSS, declara `app_project_update` y pasa
   el `id` de tu proyecto, un `expected_revision` no vacío leído con
   `app_project_get` y `files` con el texto nuevo por ruta. La actualización
   admite `layout.html`, HTML bajo `pages/` y ficheros `.css`, `.js` y `.svg`
   bajo `assets/`. El límite es de 256 KiB de texto UTF-8 por fichero y 1 MiB
   por llamada. Usa rutas relativas con barras hacia delante y nombres de
   fichero que también funcionen en Windows.
   Los ficheros de inicio también pueden incluir `project.json`. El código
   de servidor queda fuera de ambas operaciones. La actualización solo admite
   esos tres argumentos. Pide `include_files: true` en `app_project_create`,
   `app_project_get` o `app_project_edit_source` para recibir los ficheros del
   proyecto, incluidos los tokens de `project.json`. Vitruvius comprueba si
   hay conflictos con la revisión esperada. Si un fichero ha cambiado y
   entra en conflicto con tu edición, lee la fuente actual antes de
   reintentar. Deshaz con la llamada `app_project_undo` devuelta.
3. Abre la vista previa con `app_project_preview`. Usa el mismo `id` para
   actuar en el lienzo, consultar la selección y leer comentarios. El cursor
   lleva la identidad del trabajador.
4. Captura el proyecto con `app_project_render`. Pasa la `revision` devuelta
   por la edición para capturar esa versión exacta y pide el recibo completo
   con `detail: true`. Usa el `id` de una captura del proyecto como `render_id` en
   `page_check`, `design_lint` o `design_critique`.
   Lee un sistema de diseño por su identificador exacto con `tokens_get`.
   Tras una lectura correcta, usa ese identificador en `tokens_id` para el
   análisis o la crítica.
5. Archiva con `app_project_archive`, `confirm: true` y la revisión actual en
   `expected_revision`. El deshacer devuelto restaura el mismo proyecto.

`design_brief` ofrece orientación de diseño. El recibo privado del trabajador
y la tarea guarda el identificador del proyecto, la última revisión
observada y los identificadores validados de capturas y tokens. Al reanudar,
el runtime anuncia al modelo el identificador del proyecto y la revisión.
Si se repite la llamada de creación, el error incluye esos datos cuando el
identificador se conoce. Si el recibo solo tiene el identificador, consulta
la revisión actual con `app_project_get`. Si se pierde la respuesta del alta,
el ámbito rechaza una segunda creación porque la primera puede haber surtido
efecto. Un rechazo definitivo de la app con un error 4xx
tipado y sin ID de proyecto permite corregir los argumentos y reintentar.

Para un relevo, el Hub debe pasar `vitruvius_receipt_agent` en el ámbito privado de
arranque tras autorizar el traspaso de la misma tarea. El valor identifica al
titular original del recibo, cuyos datos están en una carpeta hermana.
Conserva ese valor en el ámbito de arranque para posteriores reanudaciones
y relevos. El relevo llama a las herramientas con su propia identidad.

Para un trabajador confinado, `page_check` solo admite el ID de una captura
de su proyecto. El ámbito rechaza `html`, `path` y `url` antes de enviar la llamada.
La aplicación tiene que poder abrir la captura. Si devuelve `not_found` porque
el render no conserva el código fuente, la comprobación queda sin veredicto.

Un `id` ajeno se rechaza con `worker_project_not_owned`. La lista, el borrado,
la exportación y la herramienta general de ejecución de proyectos quedan fuera
de este ámbito.
