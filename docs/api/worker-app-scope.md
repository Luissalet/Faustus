# Vitruvius app scope for production workers

Declare the required tools under `file_scope.apps.vitruvius` when launching a
worker for a production order job. Calls use `hub_call_app` with
`app: "vitruvius"`, the exact tool ID and its native arguments.

1. Call `app_project_create` with a `name` beginning with
   `Encargo del aprendiz · ` and a title. Use the returned project `id` in later calls.
2. Read or edit that project's source with `app_project_get`, `app_project_update`
   and `app_project_edit_source`. Editable files include `project.json`,
   `layout.html`, HTML pages and front-end assets. The preview uses the built-in
   server runtime. Undo an edit with the returned `app_project_undo` call.
3. Start the preview with `app_project_preview`. Use the canvas, selection
   and comment tools with the same `id`. The canvas cursor uses the worker's
   assigned identity.
4. Use `app_project_render` to capture the project. Pass the capture's returned
   `id` as `render_id` to `design_lint` or `design_critique`. Pass a token ID
   returned by this worker's `tokens_generate` when using `tokens_id`,
   `tokens_get` or `tokens_preview`.
5. Finish with `app_project_archive`, the current `expected_revision` and `confirm: true`.
   The returned undo restores the same project.

`app_templates`, `design_brief`, `design_patterns` and `design_pattern` provide
starters and built-in design references. The worker's project ID is stored for
that task in its private runtime data. If the creation reply is lost, a second
creation is refused because the first may already have succeeded. Capture and
token receipts belong to the current runtime. Capture again or generate tokens
again when resuming with a new runtime.

An `id` from another project is refused with `worker_project_not_owned`.
Project listing, deletion, export and the general project runtime tool are
outside this scope.

## Ámbito de aplicaciones para trabajadores de producción

Declara las herramientas en `file_scope.apps.vitruvius` al lanzar el
trabajador para un trabajo de una orden. Llama a `hub_call_app` con
`app: "vitruvius"`, el identificador exacto de la herramienta y sus
argumentos nativos.

1. Crea el proyecto con `app_project_create` y un `name` que empiece por
   `Encargo del aprendiz · ` seguido de un título. Usa el `id` devuelto en las
   llamadas siguientes.
2. Lee y edita la fuente del proyecto con `app_project_get`, `app_project_update`
   y `app_project_edit_source`. Se pueden editar `project.json`, `layout.html`,
   las páginas HTML y los recursos de la interfaz. La vista previa usa el
   servidor integrado. Deshaz las ediciones con la llamada `app_project_undo` devuelta.
3. Abre la vista previa con `app_project_preview` y usa el mismo `id` para
   el lienzo, la selección y los comentarios. El cursor lleva la identidad del
   trabajador.
4. Captura el proyecto con `app_project_render`. Usa el `id` de la captura
   como `render_id` en `design_lint` o `design_critique`. Para comparar con
   tokens o abrir su vista previa, usa un identificador que este trabajador
   haya obtenido con `tokens_generate`.
5. Archiva con `app_project_archive`, `confirm: true` y la revisión actual en
   `expected_revision`. El deshacer devuelto restaura el mismo proyecto.

`app_templates`, `design_brief`, `design_patterns` y `design_pattern` ofrecen
plantillas y referencias de diseño. El identificador del proyecto se guarda
para esa tarea en los datos privados del trabajador. Si se pierde la respuesta
del alta, el ámbito rechaza una segunda creación porque la primera puede haber
surtido efecto. Las capturas y los tokens se autorizan con recibos de la
ejecución actual.

Un `id` ajeno se rechaza con `worker_project_not_owned`. La lista, el borrado,
la exportación y la herramienta general de ejecución de proyectos quedan fuera
de este ámbito.
