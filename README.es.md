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

- Abre aplicaciones conectadas y sus lienzos de proyecto en la pestaña App junto a una conversación. Trabaja en el mismo lienzo con el agente y deshaz sus cambios de código desde la pestaña cuando la opción esté disponible. El servidor MCP `app_dock` ofrece `app_open`, `app_view` y `app_act`.
- El trabajo que nadie ha escrito se para cuando no sirve: la misma petición de una app, una tarea programada o un trabajo desatendido con el mismo fallo tres veces seguidas recibe una respuesta inmediata en lugar de gastar modelo, espera cada vez más y vuelve sola cuando su causa se arregla. Studio enseña qué se ha parado, por qué y qué hacer, con un botón para probar ahora; `GET /api/stalled` y la herramienta MCP `stalled_requests` dan lo mismo.
- Las conversaciones que abren las apps, las tareas y los trabajos quedan marcadas como suyas: `GET /api/sessions?origin=mine` las deja fuera y `GET /api/sessions/origins` las cuenta por app.
- Pide una app pequeña con una frase: un contador de lavadoras, una ruleta con tus recetas, un marcador para la partida. Faustus la hace, la prueba y te la da funcionando en la conversación. Si la guardas, abre en su ventana, está en la Mesa del Hub y en el móvil, guarda sus datos, también sin conexión, y lee y escribe en tus otras apps. Cambiarla es pedirlo, con versiones y vuelta atrás. Consulta [las miniapps](docs/api/miniapps.md).
- Cambia entre modelos locales y de API en cada conversación; conecta proveedores en la nube con una configuración guiada que prueba la conexión. **Solo modelos gratis** en el selector deja lo que no cuesta nada por token: todo lo que se sirve en esta máquina o en la red local y las variantes `:free` de las pasarelas en la nube. Los agentes obtienen la misma lista con `GET /api/models?free_only=true`.
- Pega capturas, sube adjuntos y menciona archivos del espacio de trabajo con `@`.
- Lo que Faustus toca se abre junto a la conversación en su propia forma: un capítulo como página, una hoja de datos como tabla, el código con lo que cambia, una pieza 3D girando. Los cambios propuestos van en su sitio con el motivo al margen, y se conservan o descartan uno a uno con el teclado (J, K, A, X, Z), también los que proponen las apps. Consulta [al lado de la conversación](docs/ui/beside.md).
- Ten archivos, resultados, fuentes, contexto del proyecto, actividad de los agentes y capturas del navegador en un panel lateral redimensionable.
- Anota el plan del agente, un fichero Markdown o HTML, un documento o una web local servida en vivo desde `localhost` (con recarga en caliente): selecciona texto o elige un elemento, deja comentarios, cambios propuestos, borrados y preguntas, y envíalos todos al agente en un solo mensaje (`/anotar`). Revisa los cambios sin commitear o el diff de una rama con notas por línea y un orden de lectura guiado por capítulos (`/revisar`).
- Sal de una conversación mientras el servidor sigue con su turno. Consulta la posición en la cola, la actividad, el uso de herramientas y las aprobaciones pendientes. Si el turno sigue disponible tras un corte, Studio puede reconectar y recuperar los eventos posteriores a su último cursor. Los controles de parada y dirección pueden apuntar a un turno concreto.
- Para una respuesta con Esc y síguela después desde donde quedó. Mientras Faustus trabaja, dirígelo con Intro o deja el siguiente mensaje en cola con Alt+Intro, donde puedes editarlo, quitarlo o enviarlo ya.
- Abre un hilo lateral desde cualquier pasaje y conecta referencias, documentos y notas a un turno de forma explícita.
- Sigue una conversación larga sin que tu servidor de modelos la lea otra vez: lo que un chat tiene delante no cambia de un turno a otro, lo que cambia va al final, y al empezar a escribir en un chat que el servidor ya había soltado, se lee en esos segundos y no después de enviar.
- Lee una respuesta o una salida de herramienta largas en cinco niveles de detalle (completo, frases clave, idea clave, una línea por sección y temas) con un deslizador o las teclas 1-5, y abre el original de cualquier fragmento. El servidor MCP `text_fold` ofrece `fold_text` y `fold_read`.
- Busca y navega con **Ctrl+K**. Inglés y español, temas, densidad, tamaño de texto y movimiento reducido.
- Instala Studio en el móvil como PWA con notificaciones. En el móvil, el enlace a una cosa de otra app lleva a ella si el ordenador está abierto al móvil (el Hub, Sistema → Viaje). Las conversaciones, documentos, notas y calendario que ya has abierto se leen también sin conexión, y un mensaje escrito sin conexión sale al recuperarla. En Windows puedes abrir una ventana flotante de pregunta rápida desde cualquier aplicación de Windows.
- Los diagramas Mermaid de una respuesta se ven dibujados con los colores del tema: copia o descarga el SVG, mira el código o ábrelos a pantalla completa con zoom.
- Mantén pulsado `Ctrl+K`, o el micrófono de la barra de arriba, y habla a toda la familia: conserva o descarta lo que espera, apunta algo, abre una app, pregunta qué caduca. Se ve lo entendido antes de cambiar nada y se deshace con un toque. Lo que es para Faustus llega al compositor.
- Dicta manteniendo pulsado `Ctrl+Espacio` (o el micrófono): al soltar se transcribe. Una pulsación corta sigue grabando hasta la siguiente y Esc lo descarta.

### Programación, herramientas y equipos de agentes

- Define un orquestador y sus trabajadores desde el chat, eligiendo modelos, roles y restricciones de herramientas.
- Delega en conversaciones hijas con asignación de archivos, progreso, cancelación y redirección. Las rutas de delegación con nombre y descripción permiten al coordinador elegir cómo trabaja cada agente sin ver los identificadores de modelo. Cada ruta define el modelo, el servidor, el esfuerzo, el perfil de agente, la categoría de herramientas y las skills.
- Importa instrucciones, memorias, servidores MCP, skills y definiciones de agentes de Claude Code, Codex CLI y Cursor. Previsualiza cada elemento y vuelve a sincronizar para incorporar los cambios.
- Usa el Consejo para primeras rondas a ciegas, crítica y síntesis entre varios modelos, con un ejecutor designado para las acciones.
- Usa skills, servidores MCP, herramientas de archivos, shell, control del navegador y control del escritorio con los permisos configurados.
- Conecta agentes de programación oficiales de línea de comandos como trabajadores mediante el sistema de ejecutores y despacho, eligiendo de forma explícita suscripción o API para cada uno.
- Cambia a mitad de conversación el agente que trabaja un hilo, entre el modelo propio de Faustus y un agente de línea de comandos como Claude Code o Codex, que recibe los mensajes del compositor con el contexto del hilo y retoma su propia sesión en los turnos siguientes. «Pasar a…» encarga una tarea concreta a otro agente, el propio Faustus incluido (un subagente con el modelo del hilo u otro), con un resumen del hilo y devuelve el resultado al mismo hilo. Con Faustus en una Spark, los agentes de línea de comandos instalados en el PC se ejecutan allí por el Hub, y la lista de agentes dice dónde está cada uno. Un hilo puede tener su propio worktree de git en una rama propia, con su diff, commit, push y pull request. Los mismos controles están en el servidor MCP `thread_agents`.
- Sigue cada turno en marcha como un bucle del agente en directo: un anillo con planear, actuar y observar que se ilumina con los eventos del propio turno (texto del modelo, llamada a herramienta, resultado), con la herramienta en curso, la vuelta, el tiempo y los tokens, los pasos con el nombre legible de cada herramienta y un resumen de sus argumentos, y una lista de buenas prácticas según el tipo de trabajo del turno (código, investigación, ficheros u operaciones). Faustus marca la lista a partir del uso de las herramientas y de lo que responde el agente. Las conversaciones normales no tienen lista. Las tarjetas de subagentes llevan el mismo anillo y el servidor MCP `thread_agents` lo devuelve con `thread_loop`.
- Revisa la evidencia de las herramientas, las comprobaciones de sintaxis, los tests del proyecto y los resultados de revisión. Los puntos de control en un git paralelo dan diffs y restauración sin tocar el repositorio del proyecto.
- Trabaja con repositorios desde el panel de Git y lleva incidencias tipadas en un tablero de proyecto que los agentes pueden leer y actualizar.
- Un enrutador de modelos elige en cada turno un modelo local o remoto según la velocidad medida y el historial, y nunca pasa a una ruta de pago sin permiso explícito. Consulta la [API del enrutador](docs/api/model_router.md).

- Instala procedimientos de una biblioteca de skills incluida para ingeniería, investigación, planificación, escritura, marketing y diseño de interfaces, con sus licencias citadas. Once skills forman una secuencia de captación de financiación para empresas emergentes. Las skills de interfaces abarcan una biblioteca de comportamiento y controles de estilo anime, dibujos animados y pixel art. Faustus usa la skill de accesibilidad en las tareas que construyen interfaces e incluye una copia local de la guía de plataforma web moderna del equipo de Chrome. Busca por capacidad con la herramienta `web_guidance`, el servidor MCP integrado o `GET /api/web-guidance/search`. `scripts/update_web_guidance.py` actualiza la copia local. La skill `explain-with-diagram` responde a «¿cómo funciona X?» o «compara esto» con un diagrama SVG, una página HTML corta o un bloque `chart` dentro de la respuesta.
- Crea un benchmark personal de texto desde conversaciones valoradas, compara modelos sobre casos fijos y optimiza secciones de prompt o skills con ediciones medidas y reversibles. Consulta los [ciclos de mejora](docs/api/improvement_cycles.md).
- En el [Dojo](docs/DOJO.md), pasa exámenes con entradas fijas y modelos locales, revisa los intentos registrados, guarda las lecciones y sigue los grados por puesto. Los [exámenes prácticos](docs/DOJO-PRACTICALS.md) dan a Faustus un encargo en una casa de prueba y puntúan lo que queda en sus apps.
- Pide algo de tus papeles, cuentas, gente, recetas, casa o presentaciones sin decir la app: el turno empieza con las herramientas de las apps de las que habla la petición, y un encargo que cruza varias se relee en cada una antes de contestar.
- Envía [usuarios de prueba](docs/api/test_users.md) a tus apps: alguien que no las ha visto nunca intenta un encargo en una copia de usar y tirar, viendo solo la pantalla. Te quedan un vídeo corto del atasco, una lista de fallos medibles y, si un cambio probado ayuda, una rama con él.
- En **Ajustes → Herramientas → Huella de herramientas → Comparar catálogos guardados** se comparan dos respuestas `tools/list` de MCP: altas y bajas, cambios de esquema y descripción, parámetros obligatorios, colisiones, bytes y tokens estimados, sin conectar con los servidores ni guardar nada. También `POST /api/tools/footprint/compare` y la herramienta MCP `tool_footprint` de harness.

### Conocimiento de proyecto y memoria

- En Memoria → Reglas aprendidas → Ver el paquete → Probar pregunta, [consulta los hechos agrupados](docs/api/memory-pack-groups.md) sin guardar cambios.

- En Cookbook → Optimizar, [prueba la recuperación de recuerdos](docs/api/bench.md#memoria-entre-sesiones) en seis conversaciones ficticias. Revisa qué hechos faltan entre los primeros resultados, con su fecha y sesión, sin cargar un modelo ni leer memorias personales.
- Los proyectos guardan archivos, documentos, fuentes, objetivos e instrucciones con independencia del nombre de la carpeta en la barra lateral.
- Los arreglos pasados (`recall_fixes`, `GET /api/fix-memory`) se ordenan por relevancia × standing: el resultado del arreglo fija su confianza inicial y decae cada semana con la misma curva que los instintos.
- El motor de contexto recupera, ordena y presupuesta material de las fuentes del proyecto, el historial y la memoria, y enseña con qué se construyó cada turno. El almacenamiento persistente amplía lo que se puede recuperar, no la ventana de contexto nativa del modelo.
- Biblioteca → Familia muestra también ejemplos de procedimientos recibidos de otras aplicaciones, con la ejecución, los criterios y las salidas. Se puede reanudar el archivado en su proyecto y abrir la revisión que devuelve el catálogo de archivos. En «Preparar un fragmento de lectura», pulsa «Ver líneas» para consultar el texto numerado de la revisión archivada o de una salida compartida antes de enviarlo.
- Guarda un encargo por pasos, con el resultado esperado de cada uno. Se retoma tras un corte sin repetir envíos y sirve de punto de partida para otro con datos nuevos.
- Desde un ejemplo archivado se puede comparar otra revisión con los mismos casos y criterios y volver a abrir el resultado desde la ficha. También puedes elegir un archivo del proyecto y solicitar un fragmento entre dos líneas de su revisión original. «Enlace a este ejemplo» abre su ficha incluso cuando sale de la lista de recientes. «Continuar este ejemplo en el chat» lleva la procedencia, el último resultado y el paso pendiente al borrador. El agente puede recuperar los criterios originales y consultar el procedimiento actual en el banco central.
- Biblioteca → Familia permite buscar pasajes en la esfera activa y pegar una dirección para ver dónde se abre. El servidor MCP de memoria ofrece ambas operaciones con `family_library`. Las notas de la bóveda tienen una dirección que se puede copiar y abrir en Studio o con `brain_read_note`. «Relacionado en la familia» muestra los elementos enlazados a una fuente o dirección. Desde una fuente de la biblioteca o del chat puedes guardar el pasaje en la memoria central con la dirección de origen. «Usar en un chat» abre un borrador con el pasaje y su dirección exacta. Repetir el guardado en el mismo ámbito recupera el mismo recorte. Los trabajadores de Studio pueden resolver direcciones, buscar en la familia y consultar «Hoy» a través del Hub.
- El segundo cerebro es una bóveda markdown de notas y entidades tipadas con enlaces wiki, retroenlaces, relaciones con fechas y una vista de grafo, sincronizada en los dos sentidos con el sistema de archivos. Los hechos, entidades y notas se pueden ratificar, y lo ratificado manda sobre lo que archivan los agentes; una revisión lista contradicciones y contenido caducado con acciones rápidas; y una vista de galaxia muestra proyectos, chats, agentes, salidas y entidades como nubes de puntos navegables. Otros agentes leen y escriben el mismo almacén por el servidor MCP `brain`. Consulta la [API del cerebro](docs/api/brain.md).
- Busca en el historial importado de otros asistentes junto al conocimiento local.
- `search_chats` busca en los chats por palabras o por significado, con fechas y `person` (solo los chats que la nombran).

- Los ajustes `brain_backend`, `rag_backend`, `memory_backend` y `context_backend` valen `local` por defecto. En modo `shadow`, Faustus responde en local y compara en segundo plano con la memoria central. El panel **Memoria central** del cerebro muestra las comparaciones de cada carril, también disponibles en `mopple_lanes` de `GET /api/brain/status`. En modo `mopple`, los recuerdos personales y los conceptos del proyecto pueden venir de la memoria central. Si no responde dentro del plazo (`mopple_read_timeout_ms`, 800 ms por defecto), falla o devuelve una respuesta vacía, Faustus usa la lectura local. Las notas y los documentos siguen en comparación en sombra.
- El asistente puede usar `family_memory_search` como fuente si el Hub y la memoria central responden y `agent_family_memory` está activado. El proyecto del chat o la esfera activa acotan la búsqueda. Studio abre las citas `hoard://` en la app correspondiente y pide confirmación si tiene que iniciarla.

### Investigación, documentos y trabajo diario

- En Investigación → Web, [lee una página dinámica](docs/api/reach-browser.md) en una visita, espera a un selector CSS y consulta los cambios. La misma operación está disponible en Reach y MCP con `browse_and_extract`.

- Investiga con seguimiento de fuentes, comprobación de citas y exportación de informes; las respuestas enseñan los enlaces a las fuentes junto a lo que afirman.
- Trabaja con Faustus en la misma hoja de cálculo: fórmulas en español o inglés que llenan las celdas que necesitan, filtros por lista, desplegables, resúmenes que siguen a los datos y gráficos, con ida y vuelta a `.xlsx`.
- Escribe y edita documentos y expórtalos como ficheros fuente, HTML, PDF o DOCX. Los informes de investigación también se exportan como Markdown, texto y JSON.
- Notas, tareas y calendarios; correo por IMAP/SMTP y calendarios por CalDAV.
- Conexiones de mensajería para leer y enviar en servicios de chat de equipo. Consulta las [conexiones de canales](docs/api/channel_connections.md).
- Habla con Faustus desde Telegram o desde un chat de mensajes directos contigo mismo en X (requiere X Chat XDK y una identidad de cifrado para usar cifrado de extremo a extremo). En un grupo de Telegram cada mensaje llega al agente con su autor y lo que el grupo pidió recordar sobre esa persona (`/remember`, `/about`, `/forget`); los agentes leen las mismas personas y notas con la herramienta MCP `telegram_people`.
- Otros agentes de programación pueden listar y leer conversaciones de Faustus y WhatsApp, consultar o esperar eventos y enviar mensajes con el servidor MCP `conversations`. Obtén la configuración del cliente en `GET /api/conversations-mcp/config`.
- Controla la reproducción, los dispositivos, la cola, la búsqueda, las listas, los álbumes y la biblioteca de Spotify mediante tu propia aplicación de desarrollador de Spotify.
- Notas de reunión a partir de una grabación: resumen, decisiones, tareas y la transcripción con tiempos.
- Lo que escribe no suena a máquina: antes de darte un documento o de mandar un correo busca en él frases de molde y las corrige, dos veces como mucho, y si has calculado tu voz en el Hub escribe con ella.
- El turno de noche: de noche, Faustus coge hasta tres cosas que dejaste a medias (un documento con apartados vacíos, una petición sin respuesta, un encargo parado, un capítulo en una app), las termina sin tocar tus datos, comprueba cada pieza y por la mañana te las enseña para conservarlas, descartarlas o seguir con ellas. Di «que lo haga esta noche» sobre cualquier cosa, también «conviértelo en presentación, audio o vídeo». Una vez al día sugiere juntar dos, como una grabación y la presentación del viernes. Cede cuando usas Faustus, para a su hora o al acabar el presupuesto y se apaga en **Ajustes**. Ver [el turno de noche](docs/api/night_shift.md).
- Los agentes leen lo que sueles conservar y descartar en cada sitio antes de cambiarlo; el Hub lo aprende de tus decisiones.
- Tareas programadas con zonas horarias, ventanas de ejecución e historial de cada ejecución. Consulta las [tareas programadas](docs/api/scheduled_tasks.md).

### Imágenes, vídeo y audio

- Planifica y ejecuta recetas aprobadas de ComfyUI para imágenes, edición con referencia y vídeo corto, y edita una imagen adjunta describiendo el cambio.
- Con varios motores configurados, los renders se reparten según disponibilidad, cola y capacidad.
- Los artefactos generados conservan su receta, semilla, licencia del modelo y huella de la entrada. El servidor recoge los renders aunque no haya ningún chat abierto.
- Convierte y redimensiona imágenes, extrae audio, transcribe y subtitula vídeo local.

ComfyUI es un servicio aparte; los pesos de los modelos, los nodos personalizados y sus licencias no vienen incluidos. Consulta las [recetas de medios](config/media_workflows/) y la [documentación de trabajadores](website/fable-workers.md).

### Flujos de trabajo duraderos

Compón disparadores, condiciones, esperas, aprobaciones humanas, pasos de medios, pasos de script e informes guardados en un lienzo. El servidor hace avanzar los flujos iniciados y despierta los pasos con temporizador; los intentos llevan un arriendo para que un resultado tardío no pise una cancelación ni un intento más nuevo. Los pasos de script se ejecutan en Docker con permisos ligados al código y al comando exactos. Consulta la [configuración de skills con script](docs/design/workflow-script-skills.md).

### Enseñar una tarea

Haz una tarea una vez y Faustus aprende a repetirla. En **Enseñar una tarea**, o diciendo «mira esto» en el chat, Baird abre la página y mira cómo la haces; puedes ir diciendo qué cambia y qué es siempre igual. Al terminar, Faustus separa los datos del caso de lo fijo, cambia los clics por la herramienta de la app cuando la hay, y la ensaya con otro caso sin guardar nada. Enseña lo que hiciste junto a lo que haría. Si vale, le pones nombre y la pides en el chat o la programas. Las contraseñas no se guardan. Detalles en [docs/api/teach.md](docs/api/teach.md). También vale para tus propios programas: deja vacía la página y pulsa el atajo de Windows que enseña Baird, con **Pantallas de este PC** activado en sus ajustes.

### Procedimientos

Lo que se resuelve tres veces de la misma manera se convierte en un programa con una comprobación en cada paso. Desde entonces, una petición que encaja se contesta sin modelo, también desde el panel de una app, programada o con el modelo descargado. Si un paso no se cumple, porque ha cambiado una página o una app, el modelo sigue desde ahí y lo que hace pasa a ser la versión siguiente, probada con los casos anteriores. Las páginas se leen con reglas aprendidas de los casos buenos; los totales, recuentos y días que faltan se calculan. La pantalla Procedimientos enseña los pasos en palabras, los tokens ahorrados y las versiones; se puede editar, ensayar, apagar o volver atrás. Consulta los [procedimientos](docs/api/procedures.md).

### Elegir las herramientas

Con todas las apps conectadas hay miles de herramientas y en un turno caben unas pocas. Las elige en milisegundos, en la CPU, un modelo pequeño entrenado para eso: lee la petición, los mensajes anteriores, la app que tienes delante y lo que resolvió peticiones parecidas. Dice con cuánta seguridad, ofrece más herramientas cuando duda y ninguna cuando el mensaje solo pide una respuesta. Las de una app nueva se encuentran sin entrenar. El repositorio no incluye el modelo: lo entrena Pygmalion, y sin él las herramientas se eligen por palabras y descripciones. Ajustes → Herramientas lo enseña y deja probar una petición. Consulta [cómo se eligen](docs/api/tool_router.md).

### Voz

En el menú **+** del chat, [Nota de voz](docs/ui/voice-notes.md) permite grabar o elegir un audio y recuperar la toma en el mismo hilo tras una desconexión. Transcribe, añade el texto al borrador y envía desde Studio.

Una sesión de voz con reconocimiento en inglés y español, respuestas habladas, interrupción y una esfera reactiva. Elige una voz del navegador, del sistema o local, o usa el [servicio de voz compartido](docs/api/shared-voice.md) para leer texto en voz alta y escuchar las respuestas, que siguen disponibles por escrito. La entrada por voz pasa por el mismo flujo de conversación y de permisos que la escrita. El dictado natural limpia muletillas y autocorrecciones, usa el vocabulario del proyecto y conserva el texto original y el final en Ajustes de voz. En el escritorio de Windows, un atajo global dicta en cualquier programa. El servicio de voz a texto de la familia se pide primero a su dueño registrado (Boltagon's Hoard); si no responde, a la dirección del dueño anterior y después al reconocimiento local. El reconocimiento local puede requerir paquetes opcionales: [`requirements-voice.txt`](requirements-voice.txt) y [guía de voz](docs/design/voice-jarvis.md).

En **Ajustes → Voz**, guarda un servidor API local compartido sin credenciales para consultar su catálogo de voces. También puedes escribir la voz a mano. MP3 sigue siendo el formato predeterminado. Para un servidor PCM, elige WAV y guarda los cambios. Podrás medir cuánto tarda Faustus en recibir la primera muestra de una frase de prueba. [API y MCP](FAUSTUS.md#api-de-voz-local)

### Ágora

Los proyectos tienen un espacio compartido donde los agentes toman tareas, debaten, revisan el trabajo y registran decisiones, con roles y un tablero de tareas. Cada agente tiene su página de actividad, instrucciones, memoria, rutinas y uso, con acceso a los mensajes directos cuando están disponibles. Sus propuestas de cambio de instrucciones quedan a decisión de la persona. Cada servidor puede dirigir mensajes sin menciones a determinados agentes. Studio muestra los destinatarios, las herramientas y la rutina de los mensajes de agentes cuando están disponibles, y el número de pasos de las tareas en marcha. Abre un hilo desde un mensaje o un intervalo de mensajes con un título sugerido que puedes editar. Sigue, cierra o archiva hilos, fija mensajes y enlaza páginas del cerebro con `[[Page]]`. Las páginas del cerebro muestran retroenlaces a los mensajes y tareas del Ágora que las citan. Consulta la [API del Ágora](docs/api/agora.md).

Conserva o descarta piezas en **Tus decisiones pendientes**. **Desarrollo** muestra la consola del equipo, las tareas y las decisiones pendientes del espacio seleccionado. Escribe mensajes y decide sobre piezas en Studio o en su vista de Ágora en `/agora`. Con el inicio de sesión activado, las decisiones de producción requieren una sesión vigente de administrador de Studio.

### Aplicaciones Hoard

En la pestaña App junto al chat puedes fijar aplicaciones en este navegador, buscarlas por nombre o función y actualizar la lista de las que están en marcha. Si la búsqueda tiene un único resultado, pulsa Intro para abrirlo. El agente puede consultar el mismo catálogo sin abrir aplicaciones con `app_view` y `scope: "catalog"`.

Faustus se conecta mediante plugins y MCP a una familia de aplicaciones locales independientes (los Hoards): finanzas, enlaces, personas, datos, diseño, comparación de modelos, clúster de GPU y otras, cada una en su repositorio. En Conectores, descarga un Hoard con un botón o enlaza una carpeta existente; el Hoard Hub las arranca cuando hacen falta. Una app instalada recibe su conector sola, sin arrancarla: sus herramientas siguen en la lista con la app cerrada, y usar una la abre. Cuando una app pasa a formar parte de otra, sus herramientas salen una vez, en su nueva casa, y los nombres antiguos siguen funcionando. Conectores enseña qué aporta cada app. Faustus puede usar el modelo compartido con las aplicaciones conectadas. Sus procedimientos de agente están en el [catálogo de flujos de agente](docs/AGENT-FLOWS.md). Las skills de cada app se recogen al conectarla y se ofrecen al agente cuando interviene; Conectores y Skills las muestran junto a la biblioteca. Los presets de [plugins](plugins/) copian los manifiestos de las apps (`faustus-plugin.json`, más `compatibility/<id>/faustus-plugin.json` por cada app absorbida por otra, cuyo id antiguo sigue funcionando); se actualizan con `python scripts/sync_family_plugins.py --apps-dir <carpeta> --write`.

En el panel de lienzo de un Hoard, Faustus ofrece las herramientas de edición del conector tras verificar, por HTTP o por MCP (`FAUSTUS_MCP_SPACE_TIMEOUT_S`), que sirve el espacio de datos del proyecto abierto. Tras tres rechazos seguidos de ediciones, o si el conector indica su límite de reintentos, termina el turno con una explicación de una frase; si el conector rechaza un argumento por su nombre, actualiza el esquema antes de reintentar. Los parches admiten reemplazo plano (ruta, texto anterior y nuevo), se rechazan marcas reservadas de llamadas en los campos HTML y el diagnóstico de un corte da su categoría y recuentos, sin contenido ni rutas. Consulta la [API de integración del panel](docs/api/hoard_copilot.md).

Cuando el servidor del modelo aborta una respuesta por repetición, Faustus la reintenta una vez y descarta lo que recibió en el intento abortado. Un segundo aborto por repetición se comunica como error. Si el flujo del proveedor termina sin su señal de cierre, se marca como incompleto. Los argumentos de herramienta mal formados se rechazan. Configura `FAUSTUS_APP_DISCOVERY=0` para desactivar el descubrimiento y la adopción automáticos de aplicaciones y el descubrimiento del clúster en un perfil aislado.

### Ejecución en otras máquinas

Faustus puede usar máquinas DGX Spark como backend de modelos. En **Ajustes → Sparks**, configura la dirección del servicio, activa las Sparks como backend predeterminado para los chats nuevos y fija una receta preferida. Faustus usa esa preferencia para elegir entre las recetas que ya están sirviendo. Los administradores pueden arrancar o parar una receta mediante `POST /api/sparks/deploy`.

Con la cola de la familia delante del modelo, un turno tuyo entra al momento y el trabajo que nadie espera (títulos, memoria, tareas programadas, turno de noche) se pausa a medias y sigue sin perder una palabra. Si un turno tiene que esperar, la conversación dice su puesto y su tiempo; con el modelo descargado, hasta cuándo. Lo que escribes desde el móvil cuenta como tuyo, y se te dice igual. Si solo falla la cola, Faustus habla con el propio modelo.

El Hoard Hub puede trasladar el servidor de Faustus del PC a una DGX Spark y traerlo de vuelta. Mientras Faustus se ejecuta en la Spark, puedes seguir usándolo desde el móvil o el portátil con el PC apagado.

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
