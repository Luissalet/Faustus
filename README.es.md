<p align="center">
  <img src="assets/branding/faustus-wordmark.png" alt="Faustus" width="300">
</p>

<p align="center">Una estación de trabajo de IA autoalojada para modelos locales, proveedores en la nube y equipos de agentes.</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="#inicio-rápido">Inicio rápido</a> ·
  <a href="#qué-puedes-hacer">Capacidades</a> ·
  <a href="#arquitectura">Arquitectura</a> ·
  <a href="website/setup.md">Guía de instalación</a>
</p>

![Faustus Studio](assets/screens/studio.png)

## Qué es Faustus

Faustus reúne chat, agentes de programación, investigación, escritura, flujos de imagen y vídeo, voz y conocimiento de proyecto en un solo espacio de trabajo. Es un fork personal de [Odysseus](https://github.com/odysseus-dev/odysseus), con backend en Python/FastAPI e interfaz en React/TypeScript (Studio).

Usa modelos locales con Ollama, llama.cpp y otros servidores compatibles con OpenAI, o conecta APIs en la nube. Configura un orquestador y sus agentes especialistas dentro de una conversación. Mantén juntos el trabajo, las fuentes, los archivos generados y el contexto del proyecto, y mira qué se está ejecutando en lugar de adivinar si un modelo se ha colgado.

«Local primero» significa que tú eliges dónde ocurre la inferencia. Las APIs en la nube y los clientes oficiales autenticados usan la facturación o la cuota de suscripción de su proveedor; la inferencia local usa tu propio hardware. Elegir un proveedor remoto le envía el contexto necesario para esa petición.

Esta página es el resumen. [FAUSTUS.md](FAUSTUS.md) describe las capacidades en detalle, y los documentos de API y de diseño están en [docs/](docs/).

## Inicio rápido

Instala Docker y Docker Compose y después:

```bash
git clone https://github.com/Luissalet/Faustus.git
cd Faustus
cp .env.example .env
docker compose up -d --build
```

En PowerShell, usa `Copy-Item .env.example .env` en lugar de `cp`.

Abre **http://localhost:7000**. Cambia `APP_BIND` y `APP_PORT` en `.env` para ajustar la dirección o el puerto de Compose en el anfitrión. En la primera configuración, fija `ODYSSEUS_ADMIN_PASSWORD` en `.env` o consulta la contraseña generada en `docker compose logs odysseus`. Compose incluye los servicios de búsqueda y de almacén vectorial. Conecta un modelo de lenguaje por separado.

1. Conecta tu servidor de modelos en Ajustes o en Cookbook. Para un Ollama que corre en el anfitrión de Docker, configura su dirección con la [guía de instalación](website/setup.md).
2. Crea un proyecto y adjunta los archivos, documentos o fuentes que deba conocer.
3. Empieza una conversación. Elige **Chat** para conversar o **Agente** para herramientas y acciones.
4. Usa **Actividad** para seguir conversaciones en marcha, flujos, renders y aprobaciones.
5. Añade motores de imagen y vídeo, servicios de voz o clientes de agentes externos cuando los necesites.

En Windows sin Docker, `Start-Faustus-Desktop.bat` abre la aplicación de escritorio y `Start-Faustus.bat` arranca el servidor y abre Studio en el navegador. Los dos preparan las dependencias que falten en el primer arranque, usan el puerto `7000` y aceptan `-Port` para cambiarlo. El lanzador web también acepta `-NoBrowser`. Consulta la [guía de instalación](website/setup.md) para instalación nativa, GPU, HTTPS y variables de entorno. Haz una copia de la carpeta de datos antes de actualizar. En una copia del repositorio es `data/` por defecto. Cámbiala con `APP_DATA_DIR` en Compose u `ODYSSEUS_DATA_DIR` en instalaciones nativas.

## Qué puedes hacer

### Chat y un banco de trabajo persistente

- Abre aplicaciones conectadas y sus lienzos en la pestaña App junto a una conversación, trabaja en el mismo lienzo que el agente y deshaz sus cambios de código. El servidor MCP `app_dock` ofrece `app_open`, `app_view` y `app_act`.
- Pide una app pequeña con una frase: un contador de lavadoras, una ruleta con tus recetas, un marcador para la partida. Faustus la hace, la prueba y te la da funcionando en la conversación. Si la guardas, abre en su ventana, está en la Mesa del Hub y en el móvil, guarda sus datos, también sin conexión, y lee y escribe en tus otras apps. Cambiarla es pedirlo, con versiones y vuelta atrás, y «apunta una lavadora de color» escribe en ella sin abrirla. Consulta [las miniapps](docs/api/miniapps.md).
- Cambia entre modelos locales y de API en cada conversación; conecta proveedores en la nube con una configuración guiada que prueba la conexión. **Solo modelos gratis** deja lo que no cuesta nada por token (`GET /api/models?free_only=true`).
- Pega capturas, sube adjuntos y menciona archivos del espacio de trabajo con `@`.
- Lo que Faustus toca se abre junto a la conversación en el panel lateral: una hoja de datos como tabla, una página o una imagen como se ve, el código con lo que cambia, una pieza 3D que se puede girar. Los cambios van con su motivo y se conservan, descartan o deshacen uno a uno, también los que proponen las apps. Consulta [al lado de la conversación](docs/ui/beside.md).
- Anota un plan, un archivo Markdown o HTML, un documento o una web local servida en vivo desde `localhost`, y envía todas las notas al agente en un solo mensaje (`/anotar`). Revisa los cambios sin confirmar o el diff de una rama con notas por línea y un orden de lectura por capítulos (`/revisar`).
- Sal de una conversación mientras el servidor sigue con su turno, con su puesto en la cola, sus herramientas y sus aprobaciones a la vista, y con el turno que espera al modelo distinguido del que trabaja; tras un corte, Studio reconecta y recupera lo que faltaba.
- Para una respuesta con Esc y síguela después desde donde quedó. Mientras Faustus trabaja, dirígelo con Intro o deja el siguiente mensaje en cola con Alt+Intro, donde puedes editarlo, quitarlo o enviarlo ya.
- Abre un hilo lateral desde cualquier pasaje y conecta referencias, documentos y notas a un turno.
- Sigue una conversación larga sin que tu servidor de modelos la lea otra vez: lo que un chat tiene delante no cambia de un turno a otro, y un chat que el servidor ya había soltado se lee mientras empiezas a escribir.
- Lee una respuesta o una salida de herramienta largas en cinco niveles de detalle con un deslizador o las teclas 1-5, y abre el original de cualquier fragmento (servidor MCP `text_fold`).
- Busca y navega con **Ctrl+K**. Inglés y español, temas, densidad, tamaño de texto y movimiento reducido. Los diagramas Mermaid se dibujan en la respuesta.
- Dicta manteniendo pulsado `Ctrl+Espacio`: al soltar se transcribe. Una pulsación corta sigue grabando hasta la siguiente y Esc lo descarta.
- Habla con todas las apps de la familia con **Ctrl+Alt+H**, o con «Hablar con las apps» en el buscador: lo dices o lo escribes, ves a qué app va cada paso y qué va a hacer, confirmas lo que cambia algo y lo deshaces.
- Decide un cambio pendiente con el teclado: con el foco en él, J y K se mueven, A conserva, X descarta y Z deshace.
- Instala Studio en el móvil como PWA con notificaciones. Las conversaciones, documentos, notas y calendario que ya has abierto se leen sin conexión, y lo que escribes así sale al recuperarla. El enlace a una cosa de otra app lleva a ella si el PC está abierto al móvil (el Hub, Sistema → Viaje). En Windows, una ventana flotante de pregunta rápida se abre desde cualquier programa.
- El trabajo que nadie ha escrito se para cuando no sirve: la petición de una app, una tarea programada o un trabajo desatendido con el mismo fallo tres veces seguidas recibe una respuesta inmediata en lugar de gastar modelo, y vuelve sola cuando su causa se arregla. Studio enseña qué se ha parado, por qué y qué hacer (`GET /api/stalled`, `stalled_requests`).
- Las conversaciones que abren las apps, las tareas y los trabajos salen aparte de las tuyas y contadas por app (`GET /api/sessions?origin=mine`, `GET /api/sessions/origins`). Tras un reinicio salen todas las tuyas; de las de las apps, las cien últimas.

### Programación, herramientas y equipos de agentes

- Define un orquestador y sus trabajadores desde el chat, eligiendo modelos, roles y restricciones de herramientas. Delega en conversaciones hijas con asignación de archivos, progreso, cancelación y redirección, y pon a cada forma de delegar un nombre que el coordinador pueda elegir.
- Importa instrucciones, memorias, servidores MCP, skills y definiciones de agentes de Claude Code, Codex CLI y Cursor, con vista previa y nueva sincronización.
- Usa el Consejo para primeras rondas a ciegas, crítica y síntesis entre varios modelos, con un ejecutor designado para las acciones.
- Usa skills, servidores MCP, archivos, shell, navegador y control del escritorio con los permisos configurados. En Windows, el control del escritorio maneja los controles de una ventana en segundo plano cuando lo permiten.
- Instala procedimientos de una biblioteca de skills incluida para ingeniería, investigación, planificación, escritura, marketing y diseño de interfaces, con sus licencias citadas. La herramienta `web_guidance` busca en una copia local de la guía de plataforma web moderna del equipo de Chrome, y `explain-with-diagram` responde a «¿cómo funciona X?» con un diagrama dentro de la respuesta.
- Crea un benchmark personal desde conversaciones valoradas, compara modelos sobre casos fijos y optimiza secciones de prompt o skills con ediciones medidas y reversibles. Consulta los [ciclos de mejora](docs/api/improvement_cycles.md).
- En el [Dojo](docs/DOJO.md), pasa exámenes fijos con modelos locales, revisa los intentos, guarda lecciones y sigue los grados por puesto. Los [exámenes prácticos](docs/DOJO-PRACTICALS.md) dan a Faustus un encargo en una casa de prueba y puntúan lo que queda en sus apps.
- Pide algo de tus papeles, cuentas, gente, recetas, casa o presentaciones sin decir la app: el turno empieza con las herramientas de las apps de las que habla la petición, y un encargo que cruza varias se relee en cada una antes de contestar.
- Envía [usuarios de prueba](docs/api/test_users.md) a tus apps: alguien que no las ha visto nunca intenta un encargo en una copia de usar y tirar. Te quedan un vídeo corto del atasco, una lista de fallos medibles y, si un cambio probado ayuda, una rama con él.
- Conecta agentes de programación oficiales de línea de comandos como trabajadores, eligiendo suscripción o API para cada uno. Cambia a mitad de conversación el agente que trabaja un hilo, o encárgale una tarea con «Pasar a…» y recibe el resultado en el mismo hilo. Un hilo puede tener su propio worktree de git, con su diff, commit, push y pull request (servidor MCP `thread_agents`).
- Sigue cada turno en marcha como un bucle de planear, actuar y observar, con la herramienta en curso, los pasos dados, el tiempo y los tokens, y una lista de comprobación según el tipo de trabajo.
- Maneja Faustus desde cualquier cliente AG-UI 1.0 con `POST /api/agui`, o lanza tareas desatendidas en un contenedor con [integrations/harbor](integrations/harbor/).
- Revisa la evidencia de las herramientas, las comprobaciones de sintaxis, los tests del proyecto y los resultados de revisión. Los puntos de control en un git paralelo dan diffs y restauración sin tocar el repositorio del proyecto.
- Trabaja con repositorios desde el panel de Git y lleva incidencias tipadas en un tablero de proyecto que los agentes pueden leer y actualizar.
- Un enrutador de modelos elige en cada turno un modelo local o remoto según la velocidad medida y el historial, y nunca pasa a una ruta de pago sin permiso explícito. Consulta la [API del enrutador](docs/api/model_router.md).
- Compara dos catálogos MCP guardados en **Ajustes → Herramientas → Huella de herramientas**: altas y bajas, cambios de esquema y tokens estimados.

### Conocimiento de proyecto y memoria

- Los proyectos guardan archivos, documentos, fuentes, objetivos e instrucciones. El motor de contexto recupera, ordena y presupuesta material de ellos, del historial y de la memoria, y enseña con qué se construyó cada turno. **Qué se compactó** enseña qué conservó un resumen de la conversación.
- El segundo cerebro es una bóveda markdown de notas y entidades tipadas con enlaces wiki, retroenlaces, relaciones con fechas y vistas de grafo y de galaxia, sincronizada en los dos sentidos con el sistema de archivos. Lo que ratificas manda sobre lo que archivan los agentes, y una revisión lista contradicciones y contenido caducado. Otros agentes usan el mismo almacén por el servidor MCP `brain`. Consulta la [API del cerebro](docs/api/brain.md).
- Mira los [hechos agrupados](docs/api/memory-pack-groups.md) de las reglas aprendidas y [prueba la recuperación de recuerdos](docs/api/bench.md#memoria-entre-sesiones) con conversaciones ficticias.
- Los arreglos pasados (`recall_fixes`) se ordenan por relevancia y por lo bien que aguantaron.
- Busca en los chats por palabras, por significado o las dos cosas, con fechas y personas (`search_chats`), y en el historial importado de otros asistentes.
- Biblioteca → Familia busca pasajes en toda la familia, abre cualquier dirección `hoard://` y guarda un pasaje con su origen. También lista los ejemplos de procedimientos que mandan otras apps, que se pueden comparar, reanudar y continuar en un chat.
- El agente puede buscar en la memoria central de la familia (`family_memory_search`) y la cita con enlaces que abren la app dueña en el sitio exacto. Cada lectura del cerebro, documentos, recuerdos y conceptos puede quedarse en local, compararse en segundo plano con la memoria central (`shadow`) o, en recuerdos y conceptos, contestarla ella (`mopple`), con la lectura local como respaldo.
- Guarda un encargo por pasos, con el resultado esperado de cada uno y sus comprobaciones. Sigue tras un corte sin repetir pasos y sirve de punto de partida para otro.

### Investigación, documentos y trabajo diario

- Investiga con seguimiento de fuentes, comprobación de citas y exportación de informes; las respuestas enseñan los enlaces junto a lo que afirman. [Lee una página dinámica](docs/api/reach-browser.md) en una visita y mira qué ha cambiado.
- Trabaja con Faustus en la misma hoja de cálculo: fórmulas en español o inglés que llenan las celdas que necesitan, filtros por lista, desplegables, resúmenes que siguen a los datos y gráficos, con ida y vuelta a `.xlsx`.
- Escribe y edita documentos y expórtalos como archivos fuente, HTML, PDF o DOCX. Los informes de investigación también se exportan como Markdown, texto y JSON.
- Lo que escribe no suena a máquina: antes de darte un documento o de mandar un correo busca en él frases de molde y las corrige, dos veces como mucho, y si has calculado tu voz en el Hub escribe con ella.
- Notas, tareas y calendarios; correo por IMAP/SMTP y calendarios por CalDAV. Notas de reunión a partir de una grabación, con decisiones y tareas.
- El turno de noche: de noche, Faustus coge hasta tres cosas que dejaste a medias, las termina sin tocar tus datos, comprueba cada pieza y por la mañana te las enseña para conservarlas, descartarlas o seguir con ellas. Di «que lo haga esta noche» sobre cualquier cosa, también «conviértelo en presentación, audio o vídeo». Una vez al día sugiere juntar dos. Cede cuando usas Faustus y se apaga en **Ajustes**. Consulta [el turno de noche](docs/api/night_shift.md).
- Los agentes leen lo que sueles conservar y descartar en cada sitio antes de cambiarlo; el Hub lo aprende de tus decisiones.
- Tareas programadas con zonas horarias, ventanas de ejecución e historial de cada ejecución. Consulta las [tareas programadas](docs/api/scheduled_tasks.md).
- Habla con Faustus desde Telegram o desde un chat contigo mismo en X, y lee y envía en servicios de chat de equipo. Consulta las [conexiones de canales](docs/api/channel_connections.md). Otros agentes leen y escriben conversaciones con el servidor MCP `conversations`.
- Reproducción, cola, búsqueda y biblioteca de Spotify con tu propia aplicación de desarrollador.

### Imágenes, vídeo y audio

- Planifica y ejecuta recetas aprobadas de ComfyUI para imágenes, edición con referencia y vídeo corto, y edita una imagen adjunta describiendo el cambio. Con varios motores, los renders se reparten según disponibilidad, cola y capacidad.
- Los artefactos generados conservan su receta, semilla, licencia del modelo y huella de la entrada. El servidor recoge los renders aunque no haya ningún chat abierto.
- Convierte y redimensiona imágenes, extrae audio, transcribe y subtitula vídeo local.

ComfyUI es un servicio aparte; los pesos de los modelos, los nodos personalizados y sus licencias no vienen incluidos. Consulta las [recetas de medios](config/media_workflows/) y la [documentación de trabajadores](website/fable-workers.md).

### Flujos de trabajo duraderos

Compón disparadores, condiciones, esperas, aprobaciones humanas, pasos de medios, pasos de script e informes guardados en un lienzo. El servidor hace avanzar los flujos iniciados y despierta los pasos con temporizador, y un resultado tardío no pisa una cancelación ni un intento más nuevo. Los pasos de script se ejecutan en Docker con permisos ligados al código y al comando exactos. Consulta la [configuración de skills con script](docs/design/workflow-script-skills.md).

### Enseñar una tarea

Haz una tarea una vez y Faustus aprende a repetirla. En **Enseñar una tarea**, o diciendo «mira esto» en el chat, Baird abre la página y mira cómo la haces. Faustus separa después los datos del caso de lo fijo, cambia los clics por la herramienta de la app cuando la hay, y la ensaya con otro caso sin guardar nada. Si vale, le pones nombre y la pides en el chat o la programas. Las contraseñas no se guardan. También vale para tus programas de Windows, con **Pantallas de este PC** activado en Baird. Consulta [enseñar](docs/api/teach.md).

### Procedimientos

Lo que se resuelve tres veces de la misma manera se convierte en un programa con una comprobación en cada paso. Desde entonces, una petición que encaja se contesta sin modelo, también desde el panel de una app, programada o con el modelo descargado. Si un paso no se cumple, el modelo sigue desde ahí y lo que hace pasa a ser la versión siguiente, probada con los casos anteriores. La pantalla Procedimientos enseña los pasos en palabras, los tokens ahorrados y las versiones; se puede editar, ensayar, apagar o volver atrás. Consulta los [procedimientos](docs/api/procedures.md).

### Elegir las herramientas

Con todas las apps conectadas hay miles de herramientas y en un turno caben unas pocas. Las elige en milisegundos, en la CPU, un modelo pequeño que lee la petición, los mensajes anteriores, la app que tienes delante y lo que resolvió peticiones parecidas. El repositorio no lo incluye: lo entrena Pygmalion, y sin él las herramientas se eligen por palabras y descripciones. Ajustes → Herramientas lo enseña y deja probar una petición. Consulta [cómo se eligen](docs/api/tool_router.md).

### Voz

Una sesión de voz con reconocimiento en inglés y español, respuestas habladas, interrupción y una esfera reactiva, con la misma conversación y los mismos permisos que lo escrito. Elige una voz del navegador, del sistema o local, o el [servicio de voz compartido](docs/api/shared-voice.md). El dictado natural limpia muletillas y autocorrecciones y conserva el texto original; en el escritorio de Windows, un atajo global dicta en cualquier programa. Las [notas de voz](docs/ui/voice-notes.md) graban o abren audio desde el chat y aguantan una desconexión. Boltagon reconoce la voz para toda la familia; sin él, Faustus usa el reconocimiento local, que puede requerir [`requirements-voice.txt`](requirements-voice.txt). Consulta la [guía de voz](docs/design/voice-jarvis.md) y la [API de voz local](FAUSTUS.md#api-de-voz-local).

### Ágora

Los proyectos tienen un espacio compartido donde los agentes toman tareas, debaten, revisan el trabajo y registran decisiones, con roles y un tablero de tareas. Cada agente tiene su página de actividad, instrucciones, memoria, rutinas y uso, y los cambios que propone a sus propias instrucciones esperan tu decisión. Sigue, cierra o archiva hilos, fija mensajes y enlaza páginas del cerebro con `[[Page]]`. Conserva o descarta piezas en **Tus decisiones pendientes**; con el inicio de sesión activado hace falta una sesión vigente de administrador. Consulta la [API del Ágora](docs/api/agora.md).

### Aplicaciones Hoard

Faustus se conecta mediante plugins y MCP a una familia de aplicaciones locales independientes (los Hoards): finanzas, enlaces, personas, datos, diseño, comparación de modelos, clústeres de GPU y otras, cada una en su repositorio. En Conectores, descarga una con un botón o enlaza una carpeta; el Hoard Hub las arranca cuando hacen falta. Una app instalada recibe su conector sola: sus herramientas siguen en la lista con la app cerrada, y usar una la abre. Cuando una app pasa a formar parte de otra, sus herramientas salen una vez, en su nueva casa, y los nombres antiguos siguen funcionando. La pestaña App junto al chat fija aplicaciones y las busca por nombre o función.

Las skills de cada app se ofrecen al agente cuando interviene, y el [catálogo de flujos de agente](docs/AGENT-FLOWS.md) lista sus procedimientos. Los presets de [plugins](plugins/) copian los manifiestos de las apps; se actualizan con `python scripts/sync_family_plugins.py --apps-dir <carpeta> --write`. Cómo edita, reintenta y se rinde el panel dentro de una app está en la [API de integración del panel](docs/api/hoard_copilot.md). `FAUSTUS_APP_DISCOVERY=0` desactiva el descubrimiento de aplicaciones y del clúster en un perfil aislado.

### Ejecución en otras máquinas

Faustus puede usar máquinas DGX Spark como backend de modelos. En **Ajustes → Sparks**, configura la dirección del servicio, activa las Sparks para los chats nuevos y elige una receta. Los administradores pueden arrancar o parar una receta con `POST /api/sparks/deploy`.

Con la cola de la familia delante del modelo, un turno tuyo entra al momento y el trabajo que nadie espera se pausa a medias y sigue sin perder una palabra. Si un turno tiene que esperar, la conversación dice su puesto y su tiempo; con el modelo descargado, lo dice al momento. Lo que escribes desde el móvil cuenta como tuyo.

El Hoard Hub puede trasladar el servidor de Faustus del PC a una DGX Spark y traerlo de vuelta, para usarlo desde el móvil o el portátil con el PC apagado.

## Arquitectura

| Área | Código |
| --- | --- |
| Aplicación HTTP y persistencia | [app.py](app.py), [routes](routes/), [core](core/) |
| Interfaz Studio y su estado | [studio/src](studio/src/) |
| Aplicación de escritorio | [desktop](desktop/) |
| Transporte y enrutado de modelos | [llm_core.py](src/llm_core.py), [model_router.py](src/model_router.py) |
| Motor de contexto y segundo cerebro | [context_engine](src/context_engine/), [brain](src/brain/) |
| Despacho de trabajadores y supervisión de procesos | [dispatch.py](src/dispatch.py), [external_worker.py](src/external_worker.py) |
| Consejo | [council](src/council/) |
| Flujos de trabajo duraderos | [workflows](src/workflows/) |
| Motores de medios | [media_runs.py](src/media_runs.py) |
| Artefactos | [artifact_store.py](src/artifact_store.py) |
| Servidores MCP integrados y plugins | [mcp_servers](mcp_servers/), [plugins](plugins/) |
| Tests de regresión y de interfaz | [tests](tests/), [studio/checks](studio/checks/) |

Los nombres internos como `odysseus`, `ODYSSEUS_*`, las rutas de API existentes y las claves de almacenamiento se conservan por compatibilidad. El nombre del producto es Faustus.

## Desarrollo y verificación

Ejecuta estas comprobaciones desde la raíz del repositorio con el entorno de Python del proyecto y las dependencias de desarrollo que describe [tests/README.md](tests/README.md).

```bash
python -m pytest
npm ci
npx tsc --noEmit
npm run build
python -m src.doctor
```

La suite cubre aislamiento por propietario, persistencia, concurrencia, cancelación, migración, integración HTTP y comprobaciones de interfaz sin navegador visible. Los motores que dependen de hardware y las integraciones con cuentas necesitan comprobaciones en su entorno configurado.

## Capturas

<details>
<summary>Cables de contexto, requisitos y flujos de trabajo</summary>

![Panel de cables de contexto sobre una conversación](assets/screens/studio-wires.png)

![Requisitos con versiones y evidencia](assets/screens/requirements.png)

![Lienzo de flujos de trabajo en simulación estructural](assets/screens/workflows.png)

</details>

<details>
<summary>Actividad, agentes y automatizaciones</summary>

![Actividad: estado y resultados de las tareas](assets/screens/activity.png)

![Agentes: configuración de trabajadores](assets/screens/agents.png)

![Automatizaciones: tareas activas y en pausa](assets/screens/automations.png)

</details>

## Seguridad y datos

Mantén `AUTH_ENABLED=true` en cualquier despliegue accesible por red y `LOCALHOST_BYPASS=false` fuera del desarrollo local.

Los lanzadores gestionados de Windows escuchan solo en localhost y funcionan por defecto con un único usuario sin inicio de sesión. No expongas públicamente puertos de modelos, de ComfyUI ni de servicios internos sin autenticación. Mantén las credenciales y los archivos privados de `data/` fuera de Git.

Los ajustes enmascaran las credenciales guardadas de los proveedores. Protege `.app_key` en la carpeta de datos, que contiene la clave con la que se cifran los secretos guardados.

Los permisos de herramientas, las restricciones por agente, las aprobaciones, el sandbox y la supervisión de procesos son controles independientes. El contenido externo puede marcarse como no fiable. Faustus analiza los servidores MCP de terceros y las skills importadas como parte del proceso de aprobación.

Consulta el [modelo de amenazas](THREAT_MODEL.md), la [política de seguridad](SECURITY.md) y las [notas de seguridad de la instalación](website/setup.md#security-notes).

## Créditos y licencia

Faustus se basa en [Odysseus](https://github.com/odysseus-dev/odysseus). Consulta [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md) para los demás créditos, [CONTRIBUTING.md](CONTRIBUTING.md) para contribuir y [LICENSE](LICENSE) para la licencia **AGPL-3.0-or-later**.
