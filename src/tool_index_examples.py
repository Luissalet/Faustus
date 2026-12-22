"""Natural-language examples per tool, for the tool index (OBJ-7, lote 91).

the user's framing: "un usuario no debería saberse de memoria todas las tools;
'dime nosequé para el proyecto X' tiene que bastar." This module holds no
logic — it is a data table, ``EXAMPLES``, mapping each registered tool name
to a handful of colloquial requests (Spanish and English, mixed) that a real
user would type to want that tool, without ever naming the tool, a route, or
an argument. ``src.tool_index`` folds these into the text it indexes and
searches, so both the embedding lane and the keyword/lexical fallback can
match plain speech to the right tool.

Coverage: every tool in ``src.agent_tools.TOOL_HANDLERS`` gets an entry (4-8
phrases; genuinely internal/rare tools get at least 2). The project board
tools (``board_*``, lote 92) are included too even though they may not be
registered yet when this module is imported — ``tool_index`` only pulls
examples for names it already has a description for, so an unregistered
``board_*`` key here is inert data until lote 92 lands, at which point it is
picked up with no further change needed here (see BOARD_TOOL_NAMES below,
which the lote 91 benchmark uses to treat those rows as ``pending``).

Keep phrases as a REAL USER would type them: no tool names, no snake_case,
no file paths as an API would spell them, no "use the X tool". Accents are
used where natural Spanish would have them; do not strip them here — the
tool index folds a copy without accents on its own (see
``tool_index._examples_block``), so both spellings are matched at retrieval
time from a single, natural-looking source list.
"""

from __future__ import annotations

from typing import Dict, List

# The board tools (lote 92) may not exist in TOOL_HANDLERS yet when lote 91
# lands — see BRIEF_CIERRE / CONTRATO_BOARD. Naming them here, separately
# from EXAMPLES, lets the lote 91 benchmark (tests/test_l91_*.py) recognize
# these rows and skip them from the pass/fail count until they are real.
BOARD_TOOL_NAMES: frozenset[str] = frozenset({
    "board_list", "board_ready", "board_get", "board_create", "meeting_actions_to_board",
    "board_update", "board_comment", "board_link", "board_claim",
})

EXAMPLES: Dict[str, List[str]] = {
    "unity": ["edita este componente del prefab en Unity y comprueba el resultado", "asigna un material HDRP a este objeto de Blood Arrows", "ejecuta las pruebas PlayMode y lee los errores de compilacion del proyecto Unity"],
    "godot": ["crea una escena nueva en mi proyecto de Godot y añade un sprite", "cambia la posición de este nodo en la escena de Godot", "ejecuta el juego de Godot y dime qué errores salen", "add a node to my Godot scene and attach the player script"],
    "project_workspace": ["lee las instrucciones de este proyecto", "guarda en la memoria del proyecto que usamos Postgres", "qué habilidades tiene instaladas este proyecto", "write down this decision in the project memory", "add a skill from the library to this project"],
    # -- Shared coordination board (tasks, locks and reviews with other agents) --
    "coordination_board": ["qué hay en el tablero de coordinación", "quién está trabajando en qué ahora", "show me the shared task board", "what are the other agents doing"],
    "coordination_poll": ["¿hay algo nuevo para mí en el tablero?", "mira si me han escrito los otros agentes", "any new messages or reviews for me", "check my coordination inbox"],
    "coordination_detail": ["enséñame el detalle de esa tarea compartida", "qué dijo el revisor en esa entrega", "open that shared task with its history", "show the review notes on that task"],
    "coordination_task": ["dame la tarea 42 del tablero", "en qué estado está esa tarea compartida", "look up shared task 42", "who owns that task and what revision is it on"],
    "coordination_add": ["apunta en el tablero una tarea para revisar el instalador", "crea una tarea compartida para los otros agentes", "add a task to the shared board", "file this as a task for another agent"],
    "coordination_claim": ["me quedo con esa tarea del tablero", "reclama la tarea para mí", "claim that shared task", "I will take that one, mark it as mine"],
    "coordination_checkpoint": ["deja constancia de por dónde voy en la tarea", "guarda un punto de control del trabajo compartido", "save a progress checkpoint on my task", "note where I left this task"],
    "coordination_post": ["escribe en el hilo de trabajo que ya está listo", "avisa a los otros agentes en el chat compartido", "post an update in the shared thread", "tell the other agents I finished the fix"],
    "coordination_submit": ["entrega la tarea para revisión", "manda mi trabajo a que lo revise otro agente", "submit this task for review", "hand in the change with its commits"],
    "coordination_review": ["aprueba la entrega que me tocaba revisar", "pide cambios en esa tarea con lo que he encontrado", "approve the submission I reviewed", "request changes on that task"],
    "coordination_done": ["marca la tarea compartida como terminada", "cierra la tarea del tablero, ya está integrada", "mark the shared task as done", "close that task, it is merged"],
    "coordination_heartbeat": ["di a los demás que sigo trabajando", "actualiza mi estado en el tablero", "send a heartbeat so they know I am alive", "update my status on the board"],
    "coordination_lock": ["bloquea ese fichero para que nadie más lo toque", "reserva el puerto mientras pruebo", "lock that path while I edit it", "take the merge lock before integrating"],
    "coordination_unlock": ["suelta el bloqueo del fichero", "libera el puerto que reservé", "release my lock on that path", "drop the merge lock, I am done"],
    "coworker_list": ["qué compañeros tengo", "enséñame los encargos del diseñador", "show my persistent coworkers", "what did my AI engineer finish"],
    "coworker_save": ["crea un compañero para mi taller 3D", "guarda este contexto para el diseñador", "create my personal AI engineer", "pause that coworker"],
    "coworker_run": ["encarga al diseñador este proyecto", "pide al ingeniero de IA que compare estos modelos", "assign this mission to my coworker", "have my researcher inspect these sources"],
    # ── Media inspection/conversion ──────────────────────────────────────
    "plan_media_transform": [
        "¿puedo convertir esta imagen a PNG sin perder calidad?",
        "what would happen if I resized this photo to 800px wide",
        "antes de convertirlo, dime si esta imagen tiene transparencia",
        "check if I can pull the audio out of this video before I do it",
    ],
    "transform_media": [
        "convierte esta foto a JPG",
        "extract the audio from this video as an MP3",
        "reduce la resolución de esta imagen a la mitad",
        "convert this WebP image to PNG",
        "sácame el audio de este vídeo en WAV",
        "resize this picture down for the website",
    ],
    "bash": [
        "instala este paquete con pip",
        "run npm install in this project",
        "mira qué procesos están usando el puerto 8000",
        "reinicia el servidor",
        "check disk usage on this machine",
        "clona este repositorio con git",
    ],
    "powershell": [
        "ejecuta el install.bat del proyecto",
        "run the .bat launcher and show me the output",
        "instala potrace con winget",
        "arranca la app con el python del .venv de Windows",
        "check which Windows services are running",
        "lanza el script de PowerShell setup.ps1",
    ],
    "python": [
        "calcula el promedio de esta lista de números",
        "write a quick script to parse this CSV",
        "haz un cálculo rápido de compuesto de interés",
        "run some Python to process this data",
    ],
    "web_search": [
        "¿qué tiempo hace hoy en Madrid?",
        "what's the current price of Bitcoin",
        "busca cuánto cuesta un iPhone 16 en España",
        "look up the latest news about the election",
        "cuál es el marcador del partido de anoche",
        "search for the population of Japan",
    ],
    "web_fetch": [
        "abre este enlace y dime de qué trata",
        "check example.com and tell me what it says",
        "lee el contenido de esta página web",
        "fetch this article and summarize it",
        "mira esta URL que te paso",
    ],
    "read_file": [
        "lee el archivo config.py",
        "show me what's inside server.js",
        "abre el fichero de logs",
        "what does the README say",
        "enséñame las primeras 50 líneas de este archivo",
    ],
    "inspect_text": [
        "¿cuántas líneas tiene este fichero?",
        "cuenta las veces que aparece esta frase en el informe",
        "¿cuántas pruebas pasaron y cuántas fallaron según este registro?",
        "compare these two lists and show which entries are unique to each",
    ],
    "inspect_media": [
        "¿de qué tamaño es esta imagen?",
        "how long is this video",
        "dime la resolución y duración de este archivo",
        "does this audio file have stereo channels",
        "cuántos fotogramas por segundo tiene este vídeo",
    ],
    "inspect_image": [
        "amplía la esquina superior izquierda de esta foto, ¿qué pone ahí?",
        "what does the circle drawn on this scan point at?",
        "recorta esta imagen a la mitad de la derecha y dime qué hay",
        "is that a check-mark or an X in this photo",
        "gira esta imagen 90 grados y mira si hay texto",
        "zoom into the bottom-right of this diagram, there's something faint there",
        "pon una cuadrícula sobre esta imagen y dime en qué celda está el sello",
        "compara estas dos fotos, ¿es el mismo objeto en el mismo sitio?",
        "¿cuántas personas hay en este cuadro?",
        "count the people in this painting",
        "hay una marca a mano en este pergamino, dime exactamente qué señala",
        "mira esta página del PDF con más detalle, hay un símbolo torcido en la esquina",
    ],
    "grep": [
        "busca dónde se usa esta función en el código",
        "find every place the word TODO appears in this repo",
        "encuentra el texto 'API_KEY' en los archivos",
        "search the codebase for this error message",
        "dónde está definida esta variable de entorno",
    ],
    "glob": [
        "encuentra todos los archivos .py de este proyecto",
        "find every test file in the repo",
        "lista los ficheros que acaban en .json",
        "which files match *.tsx",
    ],
    "ls": [
        "qué hay en esta carpeta",
        "list the files in the src directory",
        "muéstrame el contenido de la carpeta de proyectos",
        "what's inside this folder",
    ],
    "find_symbol": [
        "dónde está definida la clase UserManager",
        "where is the function calculate_total defined",
        "encuentra la definición de esta constante",
        "find where this method is implemented",
    ],
    "callers": [
        "quién llama a esta función",
        "who calls calculate_total anywhere in the code",
        "dónde se usa este método en el resto del proyecto",
    ],
    "tests_for": [
        "qué tests cubren este archivo",
        "find the tests for this module",
        "hay algún test para esta función",
    ],
    "get_workspace": [
        "en qué carpeta estamos trabajando",
        "what's the active project folder",
        "cuál es la ruta del workspace actual",
        "where am I working right now",
    ],
    "write_file": [
        "crea un archivo config.json con estos datos",
        "write a new file called app.py with this code",
        "guarda esto en un fichero llamado notas.txt",
        "make a new script from scratch with this content",
        "save this as a new .env file",
    ],
    "edit_file": [
        "arregla el bug en utils.py",
        "fix the typo in main.py line 40",
        "cambia esta función en server.js",
        "edita el archivo de configuración para que use el puerto 8080",
        "update this file to use the new API",
    ],
    "apply_patch": [
        "aplica estos cambios en varios archivos a la vez",
        "apply this multi-file patch to the repo",
        "haz este refactor que toca varios ficheros",
        "implementa este cambio grande que afecta a varios archivos",
    ],
    "todowrite": [
        "vamos apuntando los pasos de esta tarea de código a medida que avanzo",
        "keep a checklist of what's left to do in this coding session",
        "marca este paso como hecho y sigue con el siguiente",
    ],
    "delegate_agents": [
        "divide este trabajo grande en varias partes en paralelo",
        "spin up a few workers to tackle this independently",
        "necesito que varios agentes trabajen a la vez en esto",
        "split this big refactor across parallel workers",
    ],

    # ── Documents (editor panel) ─────────────────────────────────────────
    "create_document": [
        "escribe un artículo sobre el cambio climático",
        "draft a cover letter for this job",
        "componme un poema corto sobre el mar",
        "write me a long blog post about remote work",
        "haz un documento con el resumen de la reunión",
        "start a new essay about the French revolution",
    ],
    "edit_document": [
        "cambia el segundo párrafo del documento",
        "fix the typo in that paragraph",
        "añade una sección sobre precios al documento",
        "tweak the intro of the doc I have open",
        "rename that section to 'Conclusion'",
    ],
    "update_document": [
        "reescribe el documento entero desde cero",
        "rewrite the whole draft completely, it's not working",
        "sustituye todo el contenido del documento por esta nueva versión",
        "throw out the current draft and replace it entirely",
    ],
    "suggest_document": [
        "dame feedback sobre este documento",
        "review my essay and suggest edits",
        "proofread this and tell me what to change",
        "qué mejorarías de este texto",
        "critique this draft for me",
    ],
    "manage_documents": [
        "muéstrame mis documentos guardados",
        "list all my saved docs",
        "abre el documento del informe anterior",
        "borra ese documento antiguo",
        "open the file I was writing yesterday",
        "delete that old draft",
    ],

    # ── Media/AI helpers ──────────────────────────────────────────────────
    "generate_image": [
        "genera una imagen de un gato astronauta",
        "make me a picture of a sunset over mountains",
        "créame una ilustración estilo acuarela",
        "generate a photo-realistic image of a city at night",
    ],
    "chat_with_model": [
        "pregúntale a otro modelo qué opina de esto",
        "ask a different AI what it thinks about this plan",
        "consulta esto con otro modelo a ver qué dice",
        "get a second answer from another model",
    ],
    "ask_teacher": [
        "esto es muy difícil, pídele ayuda a un modelo más potente",
        "escalate this to a smarter model, I'm stuck",
        "necesito una segunda opinión de un modelo más capaz",
    ],
    "pipeline": [
        "encadena varios modelos para resolver esto paso a paso",
        "run this through a multi-step model pipeline",
        "combina varios modelos en secuencia para esta tarea",
    ],
    "list_models": [
        "qué modelos tengo disponibles",
        "what models can I use right now",
        "enséñame la lista de modelos y sus endpoints",
    ],
    "image_job": [
        "cómo va la imagen que pedí antes",
        "check whether my earlier image request has finished",
        "recupera la imagen que se quedó pendiente tras el reinicio",
        "cancel that render that is still running",
        "cancela la imagen que se está generando",
    ],
    "edit_image": [
        "quítale el fondo a esta imagen",
        "upscale this photo, it's too low-res",
        "rellena esta parte de la imagen que falta",
        "mejora la resolución de esta foto",
    ],

    # ── Sessions/chats ────────────────────────────────────────────────────
    "create_session": [
        "abre un chat nuevo",
        "start a new chat called Research",
        "créame una conversación nueva con el modelo grande",
    ],
    "list_sessions": [
        "enséñame todos mis chats",
        "list my chats",
        "qué conversaciones tengo abiertas",
    ],
    "send_to_session": [
        "mándale este mensaje al otro chat",
        "send this to my other session",
        "reenvía esto a la conversación de trabajo",
    ],
    "search_chats": [
        "busca en mis conversaciones anteriores algo sobre el contrato",
        "search my past chats for that recipe I asked about",
        "en qué chat hablamos de esto antes",
    ],
    "search_project_chats": [
        "busca en las conversaciones de este proyecto qué decidimos sobre el diseño",
        "search earlier chats in this project for that decision",
        "qué se dijo antes en este proyecto sobre esto",
    ],
    "manage_session": [
        "renombra este chat a 'Presupuesto 2025'",
        "archive this conversation",
        "borra esa sesión antigua",
        "duplica este chat para probar algo distinto",
        "delete my last three chats",
    ],

    # ── Memory / skills / settings / integrations ────────────────────────
    "manage_memory": [
        "recuerda que vivo en Madrid",
        "remember that I prefer dark mode",
        "olvida lo que te dije sobre mi trabajo anterior",
        "what do you remember about me",
        "busca en tu memoria si sabes mi cumpleaños",
    ],
    "manage_skills": [
        "guarda esto como una skill reutilizable",
        "publish this as a reusable skill",
        "busca skills relacionadas con redacción",
    ],
    "manage_tasks": [
        "¿qué tiempo hace en Móstoles mañana? que se repita cada día",
        "hazme un briefing diario de noticias sobre IA local",
        "avísame cuando vuelva a haber stock de este producto en la tienda",
        "resúmeme cada mañana los correos que he recibido",
        "hazlo cada mañana automáticamente",
        "set this up to run every day at 8am",
        "programa una tarea semanal para resumir el correo",
        "pausa esa tarea automática",
        "cancel that recurring job",
    ],
    "manage_endpoints": [
        "añade un nuevo endpoint de modelo",
        "list my configured model endpoints",
        "borra ese endpoint que ya no uso",
    ],
    "manage_mcp": [
        "conecta este servidor MCP",
        "list the tools this MCP server offers",
        "reconecta el servidor que se cayó",
    ],
    "api_call": [
        "haz una petición a mi Home Assistant para encender la luz",
        "call my Gitea integration and list repos",
        "consulta mi Miniflux a ver qué hay nuevo",
    ],
    "manage_webhooks": [
        "añade un webhook nuevo",
        "list my webhooks",
        "desactiva ese webhook",
    ],
    "manage_tokens": [
        "créame un token de API nuevo",
        "list my API tokens",
        "borra ese token que ya no uso",
    ],
    "manage_settings": [
        "cambia mi voz de texto a voz",
        "set the search engine to something else",
        "usa este modelo como el modelo por defecto",
        "turn on incognito mode",
        "sube la velocidad de la voz",
        "change my reminder channel to email",
    ],
    "app_api": [
        "haz lo mismo que ese botón de la interfaz hace",
        "call the underlying endpoint the UI uses for this",
        "necesito algo que la interfaz puede hacer pero no hay tool concreta",
    ],

    # ── Project context / meta tools ─────────────────────────────────────
    "project_context": [
        "qué archivos tiene vinculados este proyecto",
        "list the folders attached to this project",
        "busca en los ficheros de contexto del proyecto",
    ],
    "manage_project_context": [
        "añade este documento al contexto del proyecto",
        "link this folder to the project so it's always available",
        "quita ese archivo viejo del contexto del proyecto",
        "fija esta versión como la definitiva de los requisitos",
    ],
    "project_objectives": [
        "qué objetivos tiene este proyecto",
        "mark this objective as done",
        "añade un nuevo objetivo al proyecto",
        "update the project goals dashboard",
    ],
    "manage_teach_mode": [
        "enséñame a hacer esto una vez y que lo repitas tú luego",
        "start recording this procedure so you can repeat it",
        "compila lo que acabo de hacer en un procedimiento",
    ],
    "capability_health": [
        "revisa si esta skill sigue funcionando bien",
        "check the health of my configured tools",
        "informa de un fallo real en este workflow",
    ],
    "branch_futures": [
        "prueba dos enfoques distintos en paralelo y compáralos",
        "create a few alternative branches from this point and see which works best",
        "compara estas dos opciones antes de decidir",
    ],
    "expert_review": [
        "revisa este capítulo con tu experto en estilo",
        "review my chapter against the style corpus",
        "comprueba si hay errores de continuidad en la historia",
        "check if this scene contradicts something earlier in the book",
    ],
    "whatsapp_read": [
        "qué me han dicho por whatsapp hoy",
        "resume lo que me ha escrito Ana en el grupo",
        "tengo mensajes sin leer en whatsapp?",
    ],
    "whatsapp_send": [
        "dile a Ana por whatsapp que llego diez minutos tarde",
        "mándale a mi madre un mensaje diciendo que ya he llegado",
        "escríbele al grupo de amigos que el sábado no puedo",
        "mándale a Ana el pdf del informe por whatsapp",
    ],
    "whatsapp_react": [
        "ponle un corazón al último mensaje de Ana en whatsapp",
        "reacciona con un pulgar al mensaje del grupo",
    ],
    "review_candidature_mail": [
        "revisa mi correo de las últimas dos semanas y actualiza qué empresas me han rechazado en jobhunter's hoard",
        "check my mail for interview invitations, update jobhunter's hoard and put them on the calendar",
        "qué empresas me han dado entrevista este mes",
    ],
    "verify_claim": [
        "comprueba que esta cita es real antes de repetirla",
        "fact-check this statistic against the source",
        "verifica que este dato no me lo estoy inventando",
    ],
    "memory_rules": [
        "guarda esta lección para la próxima vez",
        "search for what you've learned about this before",
        "esta regla que aplicaste fue útil, anótalo",
    ],

    # ── UI / plan control ─────────────────────────────────────────────────
    "ask_user": [
        "pregúntame cuál prefiero antes de seguir",
        "check with me before picking an approach",
        "dame opciones para elegir en vez de asumir",
    ],
    "run_code": [
        "read these five files and tell me which ones import requests",
        "compón varias llamadas en un solo paso",
        "run a small script that greps the repo and reads the matches",
        "haz varias lecturas y decide en una sola ronda",
    ],
    "read_overflow": [
        "read the full output that was truncated earlier",
        "lee el cuerpo completo de ese resultado que se recortó",
        "open the spilled tool result by its overflow id",
        "necesito el detalle que la compactación omitió",
    ],
    "read_artifact": [
        "open the artifact from that truncated result",
        "abre el artefacto por su id y busca 'error'",
        "read lines 2000 to 3000 of the stored output",
        "lee el artefacto completo que guardó el descargo",
    ],
    "artifact_search": [
        "search the stored output for 'timeout error'",
        "busca 'null pointer' dentro del artefacto guardado",
        "find where 'connection refused' shows up in that offloaded result",
        "encuentra en qué parte del resultado aparece esa palabra",
    ],
    "hoard_project_search": [
        "recupera la presentación que hicimos el otro día en Cicero",
        "find the novel project we started last week",
        "busca aquel proyecto de Tantalus del martes",
        "which Prospero project had the podcast intro",
    ],
    "hoard_project_recall": [
        "abre ese proyecto de la app con su historial y su carpeta de código",
        "recall the linked Hoard project before editing it",
        "qué conversaciones y memoria tiene este proyecto de Writer",
        "continue the existing workspace of that app project",
    ],
    "lookup_tools": [
        "qué herramienta uso para enviar un correo",
        "load the schema for git_commit",
        "busca una tool para el calendario",
        "which tool sends email",
        "catálogo de herramientas",
    ],
    "update_plan": [
        "marca este paso del plan como hecho",
        "update the plan, that step is done now",
        "cambia el plan, ya no hace falta ese paso",
    ],

    # ── Desktop control ───────────────────────────────────────────────────
    "desktop_screenshot": [
        "haz una captura de mi pantalla",
        "hazme una captura de pantalla",
        "take a screenshot of my screen",
        "qué hay en pantalla ahora mismo",
        "look at my desktop and tell me what you see",
    ],
    "desktop_list_windows": [
        "qué ventanas tengo abiertas",
        "what windows are open right now",
        "cuál es la aplicación activa",
    ],
    "desktop_focus_window": [
        "pon delante la ventana del navegador",
        "switch to the Notepad window",
        "activa la ventana de Excel",
    ],
    "desktop_click": [
        "haz clic en el botón de guardar",
        "click the OK button",
        "pulsa el botón de aceptar en pantalla",
        "double-click that file icon",
    ],
    "desktop_type": [
        "escribe mi nombre en ese campo",
        "type hello in the search box",
        "teclea la contraseña en el formulario",
    ],
    "desktop_key": [
        "guarda con ctrl+s",
        "press Enter",
        "cierra la ventana con alt+f4",
    ],
    "desktop_scroll": [
        "baja un poco en la página",
        "scroll down on the screen",
        "desplázate hacia arriba",
    ],
    "manage_desktop_control": [
        "limita el control del escritorio a solo esta aplicación",
        "keep an audit log of everything you do on my desktop",
        "restringe qué ventanas puedes tocar",
    ],
    # ── Semantic desktop control (ADP-08/09) ────────────────────────────────
    "desktop_snapshot": [
        "qué controles tiene esta ventana",
        "read the controls in this app window",
        "dime qué botones y campos hay en pantalla",
        "list the buttons and fields in the active window",
    ],
    "desktop_find": [
        "busca el botón de guardar en esta ventana",
        "find the OK button by name, not by pixel",
        "encuentra el campo de usuario en el formulario",
    ],
    "desktop_act": [
        "pulsa el botón de guardar por su nombre",
        "click the Save button, the real one, not a guessed pixel",
        "rellena el campo de contraseña con este valor",
        "select this option from the dropdown by name",
    ],
    "ui_control": [
        "abre el panel de documentos",
        "turn off the shell tool",
        "cambia al modo agente",
        "pon el tema oscuro",
        "abre un borrador de respuesta para este correo",
        "switch the model to the fast one",
    ],

    # ── Email / contacts ──────────────────────────────────────────────────
    "list_email_accounts": [
        "qué cuentas de correo tengo configuradas",
        "list my connected mailboxes",
        "compara mi bandeja de Gmail y la del trabajo",
    ],
    "list_emails": [
        "qué correos tengo sin leer",
        "show me my latest emails",
        "dime cuál fue el último correo que me llegó",
        "check my inbox",
    ],
    "read_email": [
        "lee ese correo de Marta",
        "open the email from the bank",
        "qué dice el último correo que recibí",
    ],
    "scan_email_unsubscribes": [
        "revisa mi correo a ver de qué newsletters me puedo dar de baja",
        "scan my inbox for spam I could unsubscribe from",
    ],
    "unsubscribe_email": [
        "date de baja de ese boletín",
        "unsubscribe me from that newsletter",
        "quita esa lista de correo, ya la aprobé",
    ],
    "send_email": [
        "mándale un correo a Marta con el resumen",
        "send an email to john@example.com about the meeting",
        "escríbele a mi jefe diciéndole que llegaré tarde",
        "compose a new email to the whole team",
    ],
    "reply_to_email": [
        "responde ya a ese correo diciendo que sí",
        "send the reply to that email now",
        "contesta ese mensaje confirmando la cita",
    ],
    "archive_email": [
        "archiva ese correo",
        "move this email out of my inbox",
        "quita ese mensaje de la bandeja pero no lo borres",
    ],
    "delete_email": [
        "borra ese correo",
        "delete that email permanently",
        "elimina ese mensaje de spam",
    ],
    "mark_email_read": [
        "marca ese correo como leído",
        "mark that email as unread",
        "señala este mensaje como ya visto",
    ],
    "bulk_email": [
        "archiva todos esos correos de una vez",
        "mark all my unread emails as read",
        "borra todos los correos de spam a la vez",
    ],
    "resolve_contact": [
        "cuál es el correo de Marta",
        "find John's email address for me",
        "envíale un mensaje a Pedro sin que yo tenga su email a mano",
    ],
    "manage_contact": [
        "guarda este número de teléfono para Marta",
        "add this address to my contacts",
        "actualiza el email de este contacto",
        "borra este contacto",
        "save this person's details for later",
    ],

    # ── Notes / calendar ──────────────────────────────────────────────────
    "manage_notes": [
        "apunta que hay que revisar el login",
        "add milk to my shopping list",
        "recuérdame llamar al dentista mañana a las 9",
        "toma nota de esto",
        "remind me on Friday about the report",
        "crea una nota con esto",
    ],
    "manage_calendar": [
        "qué tengo mañana",
        "add lunch with Sam to my calendar",
        "pon una reunión el viernes a las 10",
        "do I have anything scheduled this week",
        "cancela esa cita del martes",
    ],

    # ── Cookbook / model serving ──────────────────────────────────────────
    "download_model": [
        "descárgate el modelo Qwen 8B",
        "download this model from HuggingFace",
        "bájate este modelo al servidor",
    ],
    "serve_model": [
        "levanta el modelo en el puerto 8003",
        "start serving this model with vLLM",
        "pon a funcionar este modelo ya descargado",
    ],
    "list_served_models": [
        "qué modelos están corriendo ahora",
        "what's running right now",
        "muéstrame mi cookbook",
    ],
    "stop_served_model": [
        "para el modelo que está corriendo",
        "kill that running model",
        "apaga el servidor de vLLM",
    ],
    "tail_serve_output": [
        "por qué falló ese modelo al arrancar",
        "show me the error log for that failed serve",
        "mira el traceback del despliegue que se cayó",
    ],
    "list_downloads": [
        "qué se está descargando ahora mismo",
        "show my in-progress downloads",
        "cuánto le queda a la descarga del modelo",
    ],
    "cancel_download": [
        "cancela esa descarga",
        "stop downloading that model",
        "para la descarga que está en curso",
    ],
    "search_hf_models": [
        "busca un modelo de 8B en HuggingFace",
        "find a model for image generation on HuggingFace",
        "qué modelos hay para traducción",
    ],
    "list_cached_models": [
        "qué modelos tengo ya descargados",
        "do I already have this model on disk",
        "muéstrame los modelos en caché",
    ],
    "list_serve_presets": [
        "qué presets de arranque tengo guardados",
        "list my saved serve presets",
    ],
    "serve_preset": [
        "arranca el preset de stable diffusion",
        "launch the vllm-qwen preset",
    ],
    "adopt_served_model": [
        "ya arranqué un modelo a mano, hazlo visible en el cookbook",
        "register this manually-started server so I can stop it from the UI",
    ],
    "list_cookbook_servers": [
        "qué servidores tengo configurados para modelos",
        "which GPU box should I use for this",
        "list my cookbook servers",
    ],

    # ── Misc utility tools ────────────────────────────────────────────────
    "manage_bg_jobs": [
        "ha terminado ya el trabajo en segundo plano",
        "check on that background job",
        "muéstrame la salida de ese proceso en segundo plano",
        "kill that background task",
    ],
    "rename_symbol": [
        "renombra esta función en todo el proyecto",
        "rename this variable everywhere it's used",
        "cambia el nombre de esta clase en todo el código",
    ],
    "install_dependencies": [
        "instala este paquete de npm",
        "add the requests package to this project",
        "necesito instalar una librería nueva",
    ],
    "manage_scripts": [
        "guarda este comando para volver a usarlo luego",
        "save this as a reusable script",
        "vuelve a ejecutar ese script que guardamos antes",
    ],
    "capture_evidence": [
        "usa esa captura como referencia exacta del botón",
        "compare this screenshot with the previous one",
        "sigue siendo válida esta captura para lo que ves ahora",
    ],
    "browser_extract": [
        "sigue paginando esos resultados hasta el límite",
        "check if this page needs a login before scraping it",
        "verifica que el archivo se descargó bien",
    ],
    "manage_spreadsheet": [
        "importa este CSV",
        "read this Excel sheet and show me what's in it",
        "escribe estos datos en una hoja de cálculo",
        "exporta esto a CSV",
    ],

    # ── Git ───────────────────────────────────────────────────────────────
    "git_init": [
        "crea un repositorio git en esta carpeta",
        "initialize this existing project as a git repository",
        "este proyecto todavía no tiene repo, inicialízalo",
    ],
    "git_publish": [
        "sube este repositorio a GitHub",
        "create the GitHub repo and publish this project",
        "publica el repo usando mi cuenta activa",
    ],
    "git_radar": [
        "qué tengo sin subir a github",
        "which of my projects have unpushed commits",
        "se me ha olvidado hacer push en algún repo",
    ],
    "git_status": [
        "en qué estado está el repo",
        "what's changed since my last commit",
        "hay algo sin subir todavía",
    ],
    "git_log": [
        "enséñame los últimos commits",
        "show recent commit history",
        "qué se ha commiteado esta semana",
    ],
    "git_diff": [
        "qué he cambiado exactamente",
        "show me the diff for this commit",
        "compara lo que hay staged con lo que ya está commiteado",
    ],
    "git_branch": [
        "crea una rama nueva llamada feature-x",
        "make a new branch for this fix",
        "necesito una rama para probar esto sin tocar main",
    ],
    "git_checkout": [
        "cámbiate a la rama principal",
        "switch to the develop branch",
        "vuelve a main",
    ],
    "git_commit": [
        "sube los cambios",
        "commit this with a message about the bugfix",
        "commitea estos archivos",
    ],
    "git_merge": [
        "fusiona esta rama con main",
        "merge the feature branch into develop",
        "mergea esto ya",
    ],
    "git_delete_branch": [
        "borra esa rama que ya no se usa",
        "delete the old feature branch",
    ],
    "git_push": [
        "sube los cambios al remoto",
        "push this to origin",
        "sincroniza esto con GitHub",
    ],
    "git_pull": [
        "trae los últimos cambios del repo",
        "pull the latest changes",
        "actualiza esto con lo que hay en remoto",
    ],
    "git_fetch": [
        "mira si hay commits nuevos en origin",
        "fetch from the remote",
        "comprueba si hay algo nuevo sin traerlo todavía",
    ],
    "github_issue": [
        "lee la issue #42 de este repo",
        "what does GitHub issue owner/repo#7 ask for",
        "resume la issue que me han asignado antes de arreglarla",
        "fetch that GitHub issue and give me a brief",
    ],
    "github_labels": [
        "lista las etiquetas del repositorio de GitHub",
        "what labels does this repo have",
        "compara las etiquetas con .github/labels.yml",
    ],
    "github_labels_sync": [
        "sincroniza las etiquetas de GitHub con el archivo labels.yml",
        "create the labels from .github/labels.json on GitHub",
        "sync the repo labels",
    ],
    "github_notes": [
        "redacta las notas de la versi\u00f3n desde la \u00faltima etiqueta",
        "draft release notes since the last tag",
        "changelog of the merged pull requests",
    ],
    "github_release_check": [
        "comprueba si la versi\u00f3n 1.2.0 est\u00e1 lista para publicar",
        "is this ready to release",
        "release check before tagging v2.0.0",
    ],
    "git_open_pr": [
        "abre un pull request con esta rama",
        "open a PR for the branch I just pushed",
        "crea el pull request y ciérralo contra la issue 42",
        "submit this fix as a pull request",
    ],

    # ── Research ──────────────────────────────────────────────────────────
    "trigger_research": [
        "investiga a fondo las opciones de hosting GPU",
        "do deep research on renewable energy trends",
        "haz una investigación completa sobre este tema",
        "look into this topic properly, not just a quick search",
    ],
    "manage_research": [
        "abre esa investigación que hice el mes pasado",
        "list my saved research reports",
        "borra ese informe de investigación antiguo",
    ],

    # ── Project board (lote 92, may not exist yet — see BOARD_TOOL_NAMES) ─
    "board_list": [
        "qué hay pendiente en este proyecto",
        "what's open on this project's board",
        "muéstrame los bugs abiertos",
        "list the ideas we haven't started yet",
    ],
    "board_ready": [
        "qué puedo empezar a hacer ya en este proyecto",
        "what's ready to work on right now",
        "dame lo próximo que no está bloqueado",
    ],
    "board_get": [
        "enséñame los detalles del FAU-12",
        "open that issue and show me the full description",
        "qué dice exactamente esa tarea del tablero",
    ],
    "board_create": [
        "apunta que hay que revisar el login",
        "log a bug about the broken checkout button",
        "esto es una idea, apúntala en el tablero del proyecto",
        "file a task for updating the docs",
    ],
    "meeting_actions_to_board": [
        "pasa los compromisos de esta reunión al tablero del proyecto",
        "crea tareas de las acciones del acta de la reunión",
        "turn the saved meeting action items into board issues",
    ],
    "board_update": [
        "marca esa tarea como terminada",
        "move that issue to in progress",
        "cambia la prioridad de ese bug a urgente",
    ],
    "board_comment": [
        "añade una nota a ese issue explicando por qué se bloqueó",
        "comment on that ticket with what I just found",
    ],
    "board_link": [
        "esta tarea está bloqueada por la otra",
        "link this issue as a duplicate of that one",
        "marca que este bug está relacionado con ese otro",
    ],
    "board_claim": [
        "me pongo yo con ese bug",
        "assign that task to me",
        "claim that issue, I'll handle it",
    ],

    # ── Versioned requirements (ADP-18/19/20) ──────────────────────────────
    "req_list": [
        "qué requisitos tenemos para este proyecto",
        "what are the requirements we've agreed on",
        "muéstrame los requisitos pendientes de aceptar",
        "list the accepted requirements",
    ],
    "req_get": [
        "enséñame el REQ-3 completo",
        "what exactly does REQ-2 say",
        "qué criterios de aceptación tiene ese requisito",
    ],
    "req_matrix": [
        "está implementado el REQ-4",
        "is REQ-1 actually tested and verified",
        "qué requisitos están sin implementar todavía",
        "show me the coverage for this project's requirements",
    ],
    "req_propose": [
        "apunta esto como requisito: el login debe expirar a los 30 minutos",
        "this should be a requirement, propose it",
        "añade un requisito nuevo con estos criterios de aceptación",
    ],
    "req_link": [
        "vincula el REQ-3 con este fichero",
        "link this test as evidence for REQ-5",
        "marca que este commit implementa ese requisito",
    ],

    # ── Project concepts (agent-authored architecture graph) ──────────────
    "concepts_understand": [
        "how is web content fetched and cleaned in this project",
        "qué sabemos ya sobre cómo funciona la autenticación aquí",
    ],
    "concept_get": [
        "tell me everything about the embeddings concept",
        "qué depende del concepto de fetch de contenido web",
    ],
    "concepts_roots": [
        "what are this project's main architecture concepts",
        "dame un resumen de los conceptos principales del proyecto",
    ],
    "concept_upsert": [
        "remember that this module is how we fetch and clean web pages",
        "apunta este concepto: el sistema de embeddings usa fastembed en local",
    ],
    "concept_link": [
        "note that the web-fetch feature depends on the embeddings module",
        "vincula estos dos conceptos: uno implementa al otro",
    ],
    "concept_remove": [
        "that concept about the old caching layer is no longer accurate, remove it",
        "borra ese concepto, ya no describe nada real",
    ],

    # ── Design canvas (OBJ-30) ─────────────────────────────────────────────
    "design_canvas": [
        "diseña esto antes de escribir nada de código",
        "design this subsystem before you build it",
        "antes de tocar nada, declara requisitos, entidades y salvaguardas",
        "plan the refactor first and write the design down",
    ],

    # ── Recoverable omission (OBJ-29) ────────────────────────────────────────
    "context_recall": [
        "tráeme entero lo que se quedó fuera del contexto",
        "recupera el elemento ctx que aparece en la lista de omitidos",
        "lee completo el recuerdo que no cupo en el contexto",
        "recall the omitted context item ctx:ab12cd34ef",
        "show me the full text of what was left out for budget",
        "expand the omitted memory listed in the context footer",
    ],

    # ── The second brain: vault notes + typed entities over time ───────────
    "brain": [
        "apunta esto en mi segundo cerebro",
        "note this in my brain for later",
        "qué sé de Bruno Villanueva",
        "what do I know about Cordera Labs",
        "busca en mi wiki algo sobre la mudanza a Bluehaven",
        "search my notes for anything about the Bluehaven move",
        "añade esto a mi nota de ideas de café",
        "add this to my running log note",
        "cuándo dije que Ada trabaja en Cordera Labs",
        "when did I say Ada works at Cordera Labs",
        "muéstrame cómo se conecta esta nota con el resto",
        "show me how this note links to everything else",
    ],

    # ── The user's own applications, connected as plugins ──────────────────
    "plugins_list": [
        "qué aplicaciones mías puedes usar",
        "what plugins do you have connected",
        "¿tienes conectada mi app de escribir?",
        "which of my apps are running right now",
        "do you have anything that knows about my job applications",
    ],
    "plugin_app": [
        "abre mi app de escribir y enséñamela",
        "open the editor and show it to me",
        "arranca Dorian",
        "start my job application app, I need it",
        "levanta la aplicación de documentos",
    ],

    # ── Isolated, comparable alternatives (CMP-13, W2-G) ───────────────────
    "alt_start": [
        "prueba esto de dos formas distintas y compáralas",
        "try a quick fix and a proper refactor in parallel, without losing either",
        "quiero comparar dos enfoques para este cambio",
    ],
    "alt_compare": [
        "en qué se diferencian esos dos intentos",
        "which alternative changed fewer files",
        "compara las alternativas de ese experimento",
    ],
    "alt_apply": [
        "quédate con la segunda alternativa",
        "apply the first attempt into my working copy",
        "aplica esa alternativa, la otra descártala",
    ],

    # ── Reach (R1) — canales de lectura/búsqueda con fallback real ────────
    "reach_read": [
        "resume este vídeo de YouTube",
        "read this GitHub issue and its comments",
        "qué dice este hilo de reddit",
        "get me the text of this tweet",
    ],
    "inspect_deliverable": [
        "inspect the PowerPoint and tell me what is actually inside",
        "revisa el entregable final y verifica qué texto contiene el PDF",
        "revisa el entregable final y comprueba este PDF",
        "check this spreadsheet's sheets and formulas",
        "inspecta las notas, imágenes y gráficos de este PPTX",
        "extract the paragraphs and tables from this DOCX",
    ],
    "extract_to_schema": [
        "saca de esta factura el emisor, la fecha y el total en JSON",
        "fill this JSON schema from the contract, with a quote for every value",
        "extrae los campos de este PDF escaneado según este esquema",
        "pull the parties, dates and amounts out of this document as structured data",
    ],
    "brain_graph": [
        "qué relaciones conocíamos entonces y cuáles eran válidas en esa fecha",
        "muestra los vecinos de esta persona con sus fuentes y fechas",
    ],
    "brain_canvas_export": [
        "exporta mi cerebro a un canvas de obsidian",
        "saca un .canvas con esta nota y sus vecinos a dos saltos",
        "export my knowledge graph as a json canvas file",
    ],
    "brain_canvas_import": [
        "importa este fichero .canvas a mi cerebro",
        "mete en mis notas el canvas de obsidian que he dibujado",
        "import this json canvas into my second brain as notes and links",
    ],
    "graph_ask": [
        "en qué ciudad vive la persona que creó este proyecto según lo que sabes de mí",
        "qué herramienta usan en común estos dos proyectos de mi grafo",
        "which organisation does the person I work with belong to, from my knowledge graph",
    ],
    "reach_browser": [
        "abre esta página, espera a que se cargue la tabla y extrae sus filas en una visita",
        "vuelve a consultar la página y muestra solo qué ha cambiado desde la lectura anterior",
        "lee esta página dinámica con el navegador local",
        "captura las respuestas JSON que carga esta web al desplazarse",
    ],
    "reach_crawl": [
        "recorre esta documentación y guarda las páginas en el PC",
        "continúa el recorrido web que quedó interrumpido",
    ],
    "reach_recipe": [
        "Guarda una receta local para extraer esta tabla y recuperar sus campos si cambian las clases CSS.",
        "Reutiliza la receta de productos y señala los campos ambiguos o ausentes.",
    ],
    "reach_extract": [
        "extrae nombre, precio y enlace de cada producto de esta página",
        "extract structured rows with CSS selectors and pagination",
        "saca los datos JSON de esta captura HAR del navegador",
    ],
    "reach_read_many": [
        "lee estos 50 enlaces y señala cuáles han fallado",
        "collect these YouTube, Reddit and GitHub URLs in a batch",
    ],
    "reach_search": [
        "busca repos de GitHub sobre agentes de IA",
        "find reddit posts about local LLMs",
        "busca papers en arxiv sobre RAG",
        "search wikipedia for the transformer architecture",
    ],
    "reach_doctor": [
        "por qué falló al leer ese enlace",
        "which internet sources can you actually reach right now",
        "revisa el estado de los canales de reach",
        "check if the github channel is configured",
    ],

    # ── Code graph (R2, Reach wave) ─────────────────────────────────────────
    "code_graph_index": [
        "indexa este repo para que puedas navegarlo rápido",
        "build the code graph for this project",
        "escanea el código y crea el mapa de símbolos",
        "refresh the code index, I just pulled a bunch of changes",
    ],
    "code_graph_search": [
        "dónde está definida la función calcular_envio",
        "where is the UserStore class defined in this repo",
        "busca en el código algo relacionado con autenticación",
        "find the code that handles password reset",
    ],
    "code_graph_trace": [
        "cómo llega la llamada desde el endpoint hasta la base de datos",
        "trace the call path from login() to send_email()",
        "qué funciones hay entre A y B",
        "show me how this handler eventually calls that function",
    ],
    "code_graph_changes": [
        "qué funciones tocó este cambio y quién las llama",
        "what did my last commit actually affect",
        "dado este diff, qué debería volver a probar",
        "show me what's impacted since HEAD~3",
    ],
    "code_graph_impact": [
        "qué se rompería si cambio esta función",
        "what would break if I change this function",
        "qué tests debería correr después de este diff",
        "what depends on this, and what tests should I run",
    ],
    "code_graph_cochanges": [
        "qué archivos suelen cambiar junto con este",
        "what files usually change alongside this one",
        "cuando toco este archivo, qué más debería revisar",
        "show me the historical co-change files for this module",
    ],
    "code_graph_risk": [
        "qué tan arriesgado es cambiar este archivo",
        "how risky is this change",
        "es seguro editar este archivo",
        "give me a risk score before I touch this function",
    ],
    "code_graph_architecture": [
        "dame un resumen de la arquitectura de este proyecto",
        "what does this codebase look like, give me the lay of the land",
        "qué rutas HTTP tiene este backend",
        "which functions in this repo are the biggest hotspots",
    ],
    "code_graph_snippet": [
        "enséñame solo el código de esa función, sin abrir el archivo entero",
        "show me just the definition of process_payment",
        "dame las líneas exactas de esa clase",
        "get the source of that symbol you just found",
    ],
    "code_graph_communities": [
        "de qué partes se compone este repositorio",
        "give me a module map of this codebase",
        "qué otros módulos tiene acoplados el motor de contexto",
        "what would you call this cluster of files",
    ],
    "code_graph_flows": [
        "cuáles son los flujos de ejecución más críticos de este proyecto",
        "show me the call tree starting from this route",
        "qué rutas de ejecución pasan por esta función",
        "which flows would this diff actually affect end to end",
    ],
    "code_graph_drift": [
        "graba una base de la arquitectura antes de este refactor",
        "record an architecture baseline before we start this refactor",
        "ha derivado la arquitectura desde la última vez",
        "has the architecture drifted since our last baseline",
        "qué módulos se han movido o acoplado nuevo desde entonces",
        "check whether this change introduced a new dependency cycle",
    ],
    "uncertainty_next_observation": [
        "tengo tres posibles causas del fallo, qué mido primero para distinguirlas",
        "which of these four tests should I run next to tell the causes apart, given their costs",
        "cuál es la prueba más barata que separa estas hipótesis",
        "I measured the thickness and it is 2.1 mm, update the diagnosis and tell me whether to keep testing",
    ],
    "code_graph_dossier": [
        "acabo de recibir este repositorio, dame el panorama general",
        "how do I build, run and test this repo, with evidence",
        "qué integraciones y variables de entorno usa este proyecto",
        "what changed in the repo overview since the last revision",
    ],
    "code_graph_locate": [
        "dónde tengo que tocar para cambiar cómo se comprueba el stock",
        "which file handles login in this project",
        "where would I add a new field to the order form",
    ],
    "code_graph_context_pack": [
        "dame el contexto necesario antes de cambiar esta función",
        "what do I need to read before touching place_order",
        "show the callers, contracts and tests around this symbol within 80 lines",
    ],
    "code_graph_business_route": [
        "qu\u00e9 pasa desde que el usuario pulsa Generar presupuesto hasta que se guarda",
        "trace this button to the database, hop by hop",
        "which endpoint and tables does the checkout screen touch, and which tests cover them",
    ],
    "code_graph_handoff": [
        "prepara el paquete de entrega para el cliente con instrucciones verificadas",
        "check that the install, run and test commands of this repo really work from a clean copy",
        "write a handoff document listing what could not be verified",
    ],
    "code_floorplan": [
        "explícame este repositorio en palabras sencillas, parte por parte",
        "make a plain-language map of this project with its routes and API calls",
        "exporta el plano del código a un HTML que pueda abrir",
        "which parts of this spec already exist in the code and which are missing",
    ],
    "recipe_learn": [
        "convierte lo que acabamos de hacer en una receta reutilizable",
        "turn this finished job into a recipe with the file names as parameters",
        "try the recipe on another customer before saving it",
        "aplica de verdad la receta a otra tabla y comprueba el informe entregado",
    ],
    "derivation_graph": [
        "qué hay que recalcular porque ha cambiado este fichero de entrada",
        "rebuild only the results affected by the new parameter and reuse the rest",
        "resume the rebuild from where it failed without repeating the finished steps",
    ],
    "delivery_package": [
        "prepara el paquete de entrega para el cliente con los editables y las exportaciones",
        "package the editable files, exports and instructions and check they open before delivering",
        "comprueba que el zip de la entrega se abre igual que los originales",
    ],
    "scope_compare": [
        "compara lo acordado con lo que pide ahora el cliente y dime qué es trabajo nuevo",
        "is this new request already in the agreed scope or a change order",
        "qué cambia entre la petición inicial, el acuerdo y la nueva solicitud",
    ],
    "review_desk": [
        "añade la versión nueva del informe y dime qué comentarios siguen abiertos",
        "the client says page 3 has the old logo: which version was that about",
        "entrega la versión revisada y comprueba que el archivo no ha cambiado",
    ],
    "commission_office": [
        "abre un expediente para el encargo de la caja con el cliente y la primera petición",
        "what is due next on this commission and which deliverables are not ready",
        "añade el acuerdo firmado como nueva versión del alcance y enlaza la entrega al hito",
        "pasa la reunión de ayer al expediente: qué se decidió, qué prometimos y qué preguntas quedan",
    ],
    "app_open": [
        "ábreme Links Hoard al lado del chat",
        "open Darwin beside this conversation",
        "abre la app de envíos para que la vea mientras hablamos",
    ],
    "app_view": [
        "qué tengo en pantalla en la app abierta",
        "look at the docked app and tell me what the selected item is",
        "lee lo que se ve en la app de al lado",
    ],
    "app_act": [
        "pulsa el botón de importar en la app de al lado",
        "señálame dónde se cambia el idioma en esa app",
        "fill the search box of the docked app with 'whisper' and press enter",
    ],
    "web_guidance": [
        "hazme un diálogo modal animado para confirmar el borrado",
        "make this data table responsive on small screens",
        "búscame cómo se hace hoy un tooltip anclado a un botón",
    ],
    "pizarra_create": [
        "monta el plan del lanzamiento en una pizarra",
        "hazme un mapa mental de las ideas para el TFM",
        "draw the system architecture on a whiteboard",
    ],
    "pizarra_read": [
        "mira lo que hay en la pizarra",
        "qué notas he seleccionado en el tablero",
        "summarise the board",
    ],
    "pizarra_edit": [
        "añade una nota amarilla con 'revisar precios' y conéctala con la de presupuesto",
        "pon en rojo todo lo urgente de la pizarra",
        "add a diamond for the go/no-go decision after QA",
    ],
    "pizarra_arrange": [
        "ordena las notas de la pizarra en una línea de tiempo",
        "organiza lo seleccionado como un árbol",
        "lay the board out as a flow",
    ],
    "sheet_create": [
        "hazme una hoja de cálculo para controlar los gastos del mes",
        "build me a tracker for the product launch tasks",
        "monta un presupuesto en una hoja con totales",
    ],
    "sheet_read": [
        "mira lo que hay en la hoja",
        "qué celdas tengo seleccionadas",
        "read the Historical tab",
    ],
    "sheet_write": [
        "añade una pestaña de previsión a partir de la de Histórico",
        "pon en negrita la cabecera y formato euro a la columna C",
        "add a bar chart of sales by month",
    ],
    "sheet_query": [
        "cuánto suma la columna Importe",
        "ventas totales por región",
        "how many rows are Done",
    ],
    "panel_create": [
        "hazme un panel con mis conversaciones por día y los tokens por modelo",
        "build me a sidebar panel that shows my usage and cost",
        "quiero una pestaña propia con un cambiador de tema",
    ],
    "panel_update": [
        "cambia el panel de uso para que el gráfico sea de barras",
        "rename the usage panel and move it to the top",
        "añade un filtro por fecha al panel",
    ],
    "panel_get": [
        "enséñame el código del panel de uso",
        "read the usage panel before changing it",
    ],
    "panel_list": [
        "qué paneles tengo en la barra lateral",
        "list my panels",
    ],
    "panel_delete": [
        "borra el panel de pruebas",
        "delete the poster panel",
    ],
    "panel_check": [
        "prueba que el panel se pinta sin errores",
        "check the new panel for console errors",
    ],
    "panel_versions": [
        "qué versiones tiene el panel de uso",
        "show the history of that panel",
    ],
    "panel_restore": [
        "vuelve a la versión anterior del panel",
        "restore version 2 of the usage panel",
    ],
    "miniapp_make": [
        "hazme un contador de lavadoras",
        "una ruleta con mis recetas para decidir qué ceno",
        "un tablero para los puntos de la partida",
        "quiero una app pequeña para apuntar cuándo riego las plantas",
        "make me a small app to track how much filament each spool has left",
    ],
    "miniapp_change": [
        "ponle un botón para deshacer",
        "a la app de lavadoras añádele una gráfica por meses",
        "que los botones del marcador sean más grandes",
        "the packing app should let me reuse last trip's list",
    ],
    "miniapp_list": [
        "qué miniapps tengo",
        "qué guarda la app de las lavadoras y qué versiones tiene",
        "list my small apps",
    ],
    "miniapp_data": [
        "apunta en la app de lavadoras una de color",
        "según la app, cuántas lavadoras puse en noviembre",
        "añade el cargador y los adaptadores a la app de la maleta",
        "add three points to Marta in the scoreboard app",
    ],
    "miniapp_keep": [
        "guarda esa app",
        "vuelve a la versión anterior de la app de la maleta",
        "llama Coladas a la app de lavadoras",
        "bring back the app I deleted",
    ],
    "panel_sources": [
        "qué datos puede leer un panel",
        "where do the Ágora tasks and spaces come from for a panel",
        "qué herramientas de Darwin puedo usar en un panel",
    ],
    "panel_db_query": [
        "qué ha guardado el panel de la GPU en su base de datos",
        "show me the last 20 rows of the notes table in my panel",
        "qué tablas tiene el panel del tablero",
    ],
    "panel_db_exec": [
        "crea en el panel una tabla de tareas y mete tres de ejemplo",
        "seed the panel database with some sample rows",
        "borra del panel las muestras de más de un mes",
    ],
    "panel_action_set": [
        "que el panel guarde una muestra de la GPU cada 5 minutos",
        "make the panel record the Hoard counts every hour",
        "pausa la acción programada del panel",
    ],
    "panel_action_list": [
        "qué acciones programadas tiene el panel y cuándo se ejecutaron",
        "did the panel's sampling action fail",
    ],
    "panel_action_run": [
        "toma ahora una muestra en el panel de la GPU",
        "run the panel action once to test it",
    ],
    "panel_from_template": [
        "créame el panel de GPU con su histórico",
        "quiero un panel con las tareas del Ágora por espacio",
        "make me a kanban board panel",
        "qué plantillas de panel hay",
    ],
    "loop_card_create": [
        "antes de optimizar los tests, mide cuánto ruido tiene el tiempo",
        "create a loop card for the benchmark: run it 5 times and find the noise",
        "qué métrica nos dice que esto mejora y cuánto varía",
    ],
    "loop_card_check": [
        "mide otra vez y dime si es mejora o ruido",
        "check the loop card after my change",
        "compara con la línea base de la tarjeta",
    ],
    "loop_card_list": [
        "qué tarjetas de bucle tengo",
        "list the loop cards of this project",
    ],
    "loop_card_get": [
        "enséñame la tarjeta de bucle completa",
        "show the loop card with its check history",
    ],
    "loop_card_delete": [
        "borra la tarjeta de bucle del benchmark",
        "delete that loop card",
    ],
    "loop_card_plan": [
        "antes de probar cambios, fija que solo cuenta una mejora del 10 %",
        "set the keep bar of this loop card to 5 percent and the tests as guard",
    ],
    "loop_arms": [
        "compara estas tres variantes del comando contra la línea base, con rondas emparejadas",
        "which of these build flags is really faster, measured against the control",
    ],
    "loop_improve": [
        "haz más rápido este script y quédate solo con lo que mejore de verdad",
        "run the improvement loop on the benchmark with three proposals",
    ],
    "prompt_mirror": [
        "cómo te pido las cosas y qué te corrijo siempre",
        "coach me: what do I keep repeating in my prompts",
    ],
    "goldfish_review": [
        "revisa este documento con ojos frescos, sin el contexto de la conversación",
        "redacta el diseño desde estas notas y que lo revisen peces",
        "get a blind second opinion from two other models on this plan",
    ],
    "brain_base": [
        "hazme una tabla de mis notas con etiqueta libro, con autor y estado",
        "open my tasks base grouped by status",
        "crea una base de Obsidian con las notas de la carpeta Proyectos",
    ],
    "decision_map": [
        "si cambia la unidad de medida, qué entregables hay que rehacer",
        "link this requirement to the decision and the deliverable it affects",
        "what depends on the requirement about the output format",
    ],
    "run_report": [
        "where did the time of that last turn go",
        "¿dónde se fue el coste del último turno?",
        "did that email actually go out before I send it again",
        "¿se envió el correo o quedó en duda?",
        "are there workers still running from a turn that ended",
        "show me what happened to the message I sent while it was working",
    ],
    "agora_read": [
        "¿qué se ha dicho hoy en el canal general del Ágora?",
        "qué agentes están activos, cuáles parados y cuáles desaparecidos en este servidor",
        "read the last messages of the #ideas channel",
        "¿me ha nombrado alguien en el Ágora? mira qué me espera",
        "show me the Agora task board of the atlas server",
        "busca en el Ágora lo que se decidió sobre la exportación",
    ],
    "agora_write": [
        "dile a codex en #general que la importación ya está lista",
        "responde a ese mensaje citándolo y menciona a claude",
        "react with a thumbs up to that message in the Agora",
        "da de alta a un agente nuevo en el servidor y dale de baja al que ya no viene",
        "abre una tarea en el tablero del Ágora y reclámala",
        "post the build log as a file in the channel",
    ],
    "family_memory_search": [
        "¿qué guardé sobre la caldera?",
        "busca en mis papeles el contrato del alquiler",
        "qué sabemos de Ada Lovelace en la familia",
        "what did I save about the bike trip?",
        "find my notes from last month's meeting minutes",
        "abre el documento que tengo guardado sobre el seguro",
    ],
    "procedures_list": [
        "qué procedimientos tienes guardados",
        "qué cosas haces ya sin gastar modelo",
        "which procedures do you have saved?",
        "what do you repeat often enough to automate?",
        "cuánto has ahorrado con los procedimientos",
    ],
    "procedures_get": [
        "enséñame los pasos de ese procedimiento",
        "por qué se paró el procedimiento de los precios",
        "show me what that saved procedure does step by step",
        "read the report of the last run of the procedure",
    ],
    "procedures_compile": [
        "convierte en procedimiento lo que hacemos cada semana",
        "mira mis conversaciones y compila lo que se repite",
        "turn what you just did three times into a procedure",
        "find repeated work in my chats and compile it",
    ],
    "teach_task": [
        "mira cómo apunto una factura y luego lo haces tú",
        "mira esto y apréndetelo",
        "ya está, así se hace",
        "te enseño a pedir el pienso en la web y lo repites cada mes",
        "watch me do this once and then do it with the other ones",
        "repite lo que te enseñé con otro caso",
    ],
    "procedures_run": [
        "ejecuta el procedimiento de precios con otro producto",
        "ensaya el procedimiento sin escribir nada",
        "run the saved procedure for tomorrow",
        "sigue el procedimiento que se quedó esperando mi respuesta",
    ],
    "procedures_edit": [
        "cambia el segundo paso de ese procedimiento",
        "que el procedimiento conteste también cuando diga esto otro",
        "add a check to the saved procedure",
        "crea un procedimiento con estos pasos",
    ],
    "procedures_disable": [
        "desactiva ese procedimiento",
        "vuelve a activar el procedimiento de la compra",
        "turn off the saved procedure and answer yourself",
    ],
    "procedures_versions": [
        "vuelve a la versión anterior del procedimiento",
        "qué ha cambiado en el procedimiento desde la primera versión",
        "roll that procedure back to version 1",
    ],
    "page_fields": [
        "saca el precio y la disponibilidad de esta página con selectores",
        "lee el campo total de este JSON",
        "extract the title and the price from this page without reading it all",
        "comprueba estos campos de la web",
    ],
    "assignment": [
        "guarda este encargo por pasos con el resultado que esperas de cada uno",
        "sigue el encargo donde se quedó",
        "haz lo mismo que la otra vez pero con estos datos nuevos",
        "what is left of the assignment we started yesterday?",
        "is there an earlier example of a report like this one we can reuse?",
        "keep this finished assignment as an example",
    ],
    "memory_review": [
        "¿hay recuerdos tuyos que se contradicen?",
        "qué recuerdos no están respaldados por la fuente que citan",
        "do any of your memories conflict with each other?",
        "check whether these figures appear in the source before saving them",
        "repasa la memoria y dime qué no cuadra",
        "which facts you learned have no backing?",
    ],
    "agent_message": [
        "tell the other agent's chat that the build is ready",
        "avisa al otro agente de que he terminado la migración",
        "send an urgent message to the reviewer session",
        "¿me ha escrito algún otro agente? mira mi bandeja de entrada",
        "reply to the agent that asked me about the schema",
        "check whether my message to the other chat was delivered",
    ],
    "model_hedge": [
        "the model sometimes takes two minutes before it says anything",
        "si el modelo no empieza a contestar en 15 segundos, pregunta también a la otra Spark",
        "which answers came from the hedge and after how long",
        "desactiva la petición de reserva del primer token",
        "if DeepSeek stays silent re-send the same request to the same server",
        "por qué no se reenvió la petición cuando el modelo se quedó callado",
    ],
    "turn_review": [
        "why did your last answer take so long",
        "¿por qué falló el último turno?",
        "review what you did in the previous turn before retrying",
        "qué herramientas usaste y cuáles fallaron en la última respuesta",
    ],
    "process_start": [
        "start the dev server and keep it running while I check the page",
        "arranca este script que me va pidiendo datos y déjalo abierto",
        "run the build in the background and tell me how it is going",
    ],
    "process_read": [
        "what has the server printed since the last time you looked",
        "lee la salida nueva del proceso",
    ],
    "process_write_stdin": [
        "answer yes to the installer prompt",
        "escribe la contraseña de prueba en el proceso que espera entrada",
    ],
    "process_stop": [
        "stop the server you started",
        "para el proceso que lanzaste hace un rato",
    ],
    "process_list": [
        "which processes did you start in this chat",
        "qué procesos tienes en marcha",
    ],
    "sandbox_probe": [
        "check that the sandbox really confines files and network",
        "comprueba qué aísla de verdad el sandbox en Windows",
        "is Code Mode able to read files outside the workspace",
    ],
    "page_prune": [
        "léeme solo la parte relevante de esta página sobre el tratamiento",
        "strip the menus and cookie banners and keep only what answers my question",
        "why does this page give me so little useful text",
        "shrink this long article to the paragraphs about pricing",
    ],
    "blender_scene": [
        "edita la pieza seleccionada en Blender y conserva el resto de la escena",
        "crea un asset articulado con tres clips y exporta solo las animaciones de su rig a GLB",
        "revisa topología, UV y pesos y enséñame vistas de los extremos de la animación",
        "consulta la API y el manual de Blender instalado antes de modificar Geometry Nodes",
        "run only the materials stage of this saved Blender recipe",
        "renderiza una escena 3D con un cubo con bisel y una esfera sobre un suelo",
        "build a 3D scene with a camera and a sun light and render it to a PNG",
        "exporta este modelo a STL con Blender sin abrir la interfaz",
        "comprueba si Blender está instalado y funciona en modo headless",
    ],
    # ── Local visual index of screenshots (src/visual_index/) ───────────────
    "visual_index_add": [
        "indexa estos PDFs para poder buscar tablas y diagramas por imagen",
        "add this report to the visual index",
        "make the scanned pages of this document searchable",
        "añade esta página web al índice visual",
    ],
    "visual_search": [
        "busca en mis PDFs la gráfica de ventas del tercer trimestre",
        "find the architecture diagram in my documents",
        "qué página del manual tiene la tabla de pesos",
        "search my screenshots for the error dialog",
    ],
    "view_tile": [
        "enséñame la franja del primer resultado",
        "léeme la tabla de ese resultado",
        "look at the second strip and tell me the values",
        "what does that chart say",
    ],
    "visual_index_list": [
        "qué hay en el índice visual",
        "list the collections of my visual index",
        "estado del embebedor del índice visual, ¿usa la GPU?",
        "check the visual index worker python (probe)",
    ],
    "visual_index_remove": [
        "quita este PDF del índice visual",
        "delete the docs collection from the visual index",
    ],

    "doc_lint": [
        "lint FAUSTUS.md and the README",
        "revisa que la numeracion de secciones del markdown no tenga huecos",
        "find broken links and impossible dates in this doc",
        "check the doc has its required sections and no skipped heading levels",
    ],
    "doc_claims_check": [
        "check if the README still matches the code",
        "revisa si FAUSTUS.md tiene referencias rotas al código",
        "which sections of this doc went stale after my last change",
        "verify the file paths and settings keys this doc cites actually exist",
    ],

    # ── Structural (AST-pattern) search/rewrite (ast-grep) ────────────────
    "structural_search": [
        "encuentra todos los except Exception que no tienen log adentro",
        "find every call to foo() where the second argument is None",
        "busca patrones de código con esta forma exacta en todo el proyecto",
        "find every bare except block with an empty body",
    ],
    "structural_rewrite": [
        "reemplaza foo(x, None) por foo(x) en todo el código",
        "rewrite every call matching this pattern across the codebase",
        "aplica este refactor estructural pero enséñame el diff antes",
        "preview what this AST rewrite would change before applying it",
    ],

    # ── Fan-out (R3, Reach wave) ─────────────────────────────────────────
    "fanout_run": [
        "prueba esto con Qwen local y con el modelo remoto y compara",
        "run this task on both models in parallel and tell me which one wins",
        "quiero comparar cómo resuelven esta tarea varios modelos a la vez",
        "race the cheap model against the expensive one on this fix",
    ],
    "fanout_status": [
        "cómo van los candidatos del fan-out",
        "is the model comparison run finished yet",
        "sigue corriendo esa comparación de modelos",
    ],
    "fanout_results": [
        "cuál de los modelos lo hizo mejor",
        "show me the fanout scoreboard",
        "por qué ganó ese candidato",
        "compare the diffs from each model's attempt",
    ],
    "fanout_apply": [
        "aplica la versión que hizo el modelo local",
        "go with the winning candidate's changes",
        "aplica ya el resultado ganador del fan-out",
    ],

    # ── PDF operations (R4, Reach wave) ─────────────────────────────────────
    "page_find": [
        "busca en la página dónde habla del precio de envío",
        "find the login link on this page",
        "does this page mention a refund policy",
        "localiza el botón de pagar en la web abierta",
    ],
    "check_score": [
        "puntúa esta revisión de despliegue con los checks que hemos hecho",
        "how healthy is this release given which checks passed and which could not run",
        "give the review a score but tell me how much was actually covered",
    ],
    "page_window": [
        "muéstrame el siguiente trozo de la página",
        "show me the next part of this page",
        "sigue leyendo la página donde lo dejaste",
    ],
    "pdf_ops": [
        "combina estos tres PDFs en uno solo",
        "split this PDF into one file per chapter",
        "rota la página 3 90 grados",
        "quita las dos últimas páginas de este PDF",
        "shrink this PDF, it's too big to email",
        "ponle una marca de agua que diga BORRADOR",
        "cuántas páginas tiene este documento",
        "redacta los nombres y DNI de este PDF antes de enviarlo",
        "black out every email address in this document for real",
        "compara las dos versiones del contrato y dime qué cambió",
        "what changed between these two PDFs, word by word",
    ],

    # ── Structural PDF navigation (tree-index RAG) ──────────────────────────
    "pdf_outline": [
        "muéstrame el índice de este PDF",
        "give me the table of contents of this document",
        "qué secciones tiene este PDF largo",
        "outline this PDF before we dig into it",
        "list the chapters of this contract",
    ],
    "pdf_read_section": [
        "léeme la sección 3.2 de este PDF",
        "what does chapter 4 of this document say",
        "read me just the termination clause section",
        "muéstrame el contenido del apartado de garantías",
    ],
    "pdf_find_section": [
        "encuentra la sección sobre resolución del contrato",
        "which chapter of this PDF covers pricing",
        "find where this document talks about liability",
        "busca en el índice el apartado de pagos",
    ],

    # ── Goal with completion by evidence (WP27, Creator) ────────────────────
    "goal_define": [
        "define qué significa que esto esté terminado",
        "set the acceptance criteria for this task before you start",
        "quiero un techo de coste para esta tarea, que pare si se pasa",
        "create a goal that only counts as done when the tests pass and the file exists",
    ],
    "goal_status": [
        "cómo va el objetivo del proyecto",
        "what's left before this goal is done",
        "muéstrame la evidencia acumulada de ese goal",
        "list the goals for this project",
    ],
    "goal_evaluate": [
        "comprueba de verdad si el objetivo está cumplido",
        "actually verify the acceptance criteria, don't just tell me it's done",
        "run the real check before you claim this is finished",
        "está esto realmente terminado o solo lo dices",
    ],
    "goal_evidence": [
        "aquí está el archivo que cumple ese criterio",
        "attach this artifact as evidence for the goal",
        "this URL is the proof for that criterion",
    ],

    # ── Plan tracker (P1) — a persisted plan instead of a reinjected attachment ─
    "plan_status": [
        "qué queda pendiente del plan",
        "how far along is the implementation plan",
        "dame el progreso del plan que subí",
        "plan status please",
    ],
    "plan_task": [
        "qué necesita la tarea actual del plan",
        "show me the acceptance criteria for WP03",
        "qué archivos toca este paso del plan",
        "what's the current task in the plan",
    ],
    "plan_done": [
        "marca esta tarea del plan como hecha",
        "this step of the plan is finished, here's the proof",
        "close out this task with evidence",
    ],
    "criteria_check": [
        "enlaza cada requisito del enunciado con la prueba que lo demuestra",
        "link requirement C03 to the test run that showed it",
        "which requirements of the task still have no evidence",
        "marca este requisito como no aplicable con el motivo",
    ],
    "plan_skip": [
        "salta esta tarea del plan, no la vamos a hacer",
        "skip this step, it's not needed",
        "mark this task as skipped, we changed the approach",
    ],
    "plan_next": [
        "sigue con la siguiente tarea del plan",
        "what's the next task",
        "move on to the next step of the plan",
        "continua implementando el plan",
    ],

    # ── Instincts (Lot I) — learned per-project behaviours with confidence ─
    "manage_instincts": [
        "what have you learned about how I like this project set up",
        "remember that I always want tests written before the fix",
        "that instinct about routing was wrong, forget it",
        "qué has aprendido de cómo trabajo en este proyecto",
        "recuerda que siempre quiero que confirmes antes de borrar archivos",
        "esa costumbre que aprendiste ya no aplica, retírala",
        "turn what you've picked up into a reusable skill",
        "show me the instincts you've picked up so far",
    ],

    # ── Fix memory (Lot D) — past solved issues, recalled per project ──────
    "recall_fixes": [
        "have we run into this error before in this project",
        "how did we fix this the last time it came up",
        "search past fixes for anything about the login timeout",
        "hemos tenido este error antes en este proyecto",
        "cómo arreglamos esto la última vez",
    ],

    # ── The project's own published source: has this file moved since this copy ──
    "project_origin": [
        "has this file changed upstream since the version we have here",
        "was this already fixed in a later version of the project",
        "compare this file with the latest published version of the project",
        "what did the project change in this file after our copy was taken",
        "mira si esto ya se arregló después en el repositorio publicado",
        "qué ha cambiado en este fichero aguas arriba desde nuestra versión",
        "compara este fichero con la última versión publicada del proyecto",
        "which repository does this project folder say its source is",
    ],

    # ── Prior art (GIT-08) — reuse, adapt or write, verified live ──────────
    "prior_art": [
        "before we build this, does something like it already exist",
        "is there a library for parsing this format instead of writing our own",
        "ya existe alguna librería para esto o lo escribimos nosotros",
        "no reinventes la rueda, mira si hay algo en GitHub para esto",
        "should I write my own markdown parser or use an existing one",
        "find me a maintained project we could depend on for this",
        "check if that repo you mentioned is actually still maintained",
        "busca alternativas de código abierto antes de que lo programemos",
        "verify that this GitHub repo is real and not abandoned",
        "qué repos existen para hacer esto, compáralos",
    ],

    # ── Autonomous bug hunter -- src/bug_hunt.py ────────────────────────────
    "bug_hunt": [
        "busca bugs en src/foo.py",
        "find edge-case bugs in this function",
        "hunt for bugs in the payment module",
        "stress test this function with weird inputs",
        "genera tests de casos límite para esta función y dime si hay bugs reales",
    ],

    # ── CI failure analyzer (lot C) ─────────────────────────────────────
    "ci_failures": [
        "why did the last CI run fail",
        "qué falló en el último pipeline de github actions",
        "read the actual test failure from the failed workflow run",
        "which file broke the build this time",
        "check run 12345 and tell me what broke",
        "propose a fix for what's failing in CI",
    ],

    # ── Night shift (lot E) — unattended queue under a budget ───────────────
    "night_shift": [
        "run these tasks overnight and tell me in the morning",
        "queue this up for tonight, don't wait for me",
        "trabaja en esto durante la noche y hazme un resumen mañana",
        "set up a night shift with a two hour budget",
        "how did the night shift go",
        "stop the night shift, I need the machine now",
        "turno nocturno con un máximo de 8 tareas",
    ],
    "night_shift_queue": [
        "que lo haga esta noche",
        "déjalo para esta noche y mañana lo miro",
        "termina este documento mientras duermo",
        "finish this overnight",
        "qué tienes apuntado para esta noche",
        "quita el informe de esta noche",
    ],
    "night_shift_pick": [
        "qué vas a hacer esta noche",
        "what would you pick to finish tonight",
        "por qué no has elegido la memoria",
    ],
    "night_shift_plan": [
        "apaga el turno de noche",
        "que el turno de noche empiece a las dos",
        "esta noche no hagas nada",
        "cómo va el turno de noche",
        "turn the night shift off",
    ],
    "night_shift_deliveries": [
        "qué has hecho esta noche",
        "enséñame las piezas del turno de noche",
        "what did you finish last night",
    ],
    "night_shift_decide": [
        "quédate con el informe de anoche",
        "descarta esa pieza, el tono no me gusta",
        "conserva solo los dos primeros cambios",
        "keep the first piece from last night",
    ],

    # ── Lot F: code_history — git history understanding ────────────────────
    "code_history": [
        "who has changed this file the most",
        "how often does this function change",
        "quién ha tocado este archivo últimamente",
        "qué archivos suelen cambiar junto con este",
        "es arriesgado modificar esta función",
        "muéstrame el historial de este símbolo",
    ],

    # ── Lot C: the model managing its own context in a long run ─────────────
    "context_status": [
        "how full is your context window right now",
        "which tool outputs are taking the most room in context",
        "cuánto contexto te queda libre",
        "qué resultados ocupan más espacio en tu contexto",
    ],
    "context_pin": [
        "keep that test output in context, don't let compaction fold it",
        "make sure you never lose the error message from the first run",
        "fija ese resultado para que no se compacte",
        "no olvides la salida del primer comando, mantenla en contexto",
    ],
    "context_unpin": [
        "you can let go of that pinned output now",
        "stop keeping the old log in context",
        "ya puedes soltar ese resultado fijado",
        "quita la fijación de esa salida",
    ],
    "context_drop": [
        "free up your context, drop the big outputs you already used",
        "forget the long file listing, you don't need it anymore",
        "libera contexto quitando las salidas que ya no necesitas",
        "saca ese log enorme del contexto",
    ],
    "context_note": [
        "summarize those search results into a short note and free the space",
        "replace the old test runs with a summary of what failed",
        "resume esos resultados en una nota y libera el contexto",
        "sustituye las lecturas de ficheros por un resumen de lo importante",
    ],

    # ── Swarm map — one instruction over many items in parallel ─────────────
    "swarm_map": [
        "do this for each of these 40 companies",
        "summarise every file in this list, one line each",
        "check all these URLs and tell me which are down",
        "para cada empresa de la lista, busca su sector y su tamaño",
        "haz lo mismo con cada uno de estos elementos en paralelo",
        "classify these 200 reviews as positive or negative",
        "extrae nombre, precio y fecha de cada uno de estos textos",
    ],
    "swarm_status": [
        "how far along is the batch",
        "how many items have failed so far",
        "cuánto le queda al lote que lancé",
        "va bien el procesamiento en paralelo",
    ],
    "swarm_results": [
        "show me the results of the batch",
        "which items failed in that run",
        "enséñame la tabla de resultados del lote",
        "dame la siguiente página de resultados",
    ],
    "swarm_cancel": [
        "stop the batch, it's taking too long",
        "cancel that run over the list",
        "para el lote que está en marcha",
        "cancela el procesamiento de la lista",
    ],
    # ── Lot P: research podcast — src/research_podcast.py ───────────────────
    "research_podcast": [
        "make a podcast out of that research report",
        "I want to listen to the report as a conversation",
        "turn the deep research into audio with two hosts",
        "haz un podcast del informe de investigación",
        "quiero escuchar la investigación mientras conduzco",
        "convierte el informe en un audio con dos voces",
    ],
}
# Annotations and guided review (src/annotation_schemas.py).
from src.annotation_schemas import INDEX_EXAMPLES as _ANNOTATION_EXAMPLES  # noqa: E402
EXAMPLES.update(_ANNOTATION_EXAMPLES)
