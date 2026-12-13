# Leer una página dinámica y consultar cambios

En **Investigación → Web → Leer una página web**, escribe la URL y pulsa **Leer página**.
Para una agenda que se carga con JavaScript, escribe por ejemplo `main li` en **Extraer por selector CSS**
y `#listo` en **Esperar un elemento visible**. Faustus abre la página una vez y toma el texto visible
cuando aparece la señal. Puedes añadir el enlace final a la consulta sin iniciar una investigación.

Sin selector se devuelven líneas visibles del cuerpo. Con selector, cada coincidencia con texto visible
ocupa una posición, empezando en 1. Si se omite la señal, se espera al primer resultado con texto.
Si se indica la señal, se obtiene la lista en ese momento, aunque esté vacía.

## API, agente y MCP

Usa `POST /api/reach/browser` o la herramienta del agente `reach_browser` con estos campos.
La herramienta MCP `browse_and_extract` del servidor `research_prune` llama a la misma API de Faustus
y añade `action` automáticamente. Requiere la aplicación en marcha.

```json
{
  "action": "extract",
  "url": "https://example.org/agenda",
  "selector": "main li",
  "wait_for": "#listo",
  "timeout_s": 25
}
```

La respuesta incluye la URL final sin credenciales, consulta ni fragmento, título, estado HTTP,
fecha de consulta y texto en `items`. El contenido viene de la página y se marca con
`untrusted_content`. La sesión usa el perfil de Reach, `research` por defecto. El plazo de espera
admite de 1 a 60 segundos. Hace falta Playwright con un navegador Chromium compatible.

## Comparar sin repetir el texto

Pulsa **Consultar cambios**, o repite la petición con `since` igual a la `revision` anterior.
Se realiza una nueva visita bajo demanda. La comparación afecta a las filas seleccionadas.

- `view: full` incluye la lectura actual. Se devuelve también si cambió el origen, el perfil
  o los selectores, o si ya no está disponible la referencia anterior y el texto cambió.
- `view: unchanged` devuelve `items` vacío.
- `view: changes` devuelve en `items` solo el texto nuevo y su posición. `removed` indica
  las posiciones anteriores que desaparecieron y `moved` las que cambiaron de lugar.
  Cuando una fila se edita se retira la anterior y se incluye la nueva. Las repeticiones
  se emparejan por orden de aparición.

El comparador conserva en memoria las huellas de las 128 últimas lecturas completas,
separadas por titular, perfil y consulta. La respuesta se limita a 100 filas y al espacio
de salida de la herramienta. Si aparece `truncated: true`, acota el selector. Una lectura
parcial carece de revisión para evitar que un recorte parezca una eliminación.
