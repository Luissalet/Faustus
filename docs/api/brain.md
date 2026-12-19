# Segundo cerebro — `/api/brain/*`

El segundo cerebro es una bóveda markdown que Faustus crea y mantiene por su
cuenta bajo `DATA_DIR/brain/vault/<owner>/` (o `brain_vault_dir` si se fija):
memorias, notas personales y entidades tipadas espejadas en ficheros
editables a mano, más notas libres, un grafo de notas y relaciones de entidad
con ventanas de validez. Implementación: `src/brain/` (`db.py`,
`frontmatter.py`, `wikilinks.py`, `render.py`, `vault.py`, `notes.py`,
`temporal.py`, `entities.py`, `extract.py`, `wiki.py`). Esta página describe
las tres superficies que exponen esas mismas funciones: las rutas HTTP
(`routes/brain_routes.py`), el servidor MCP `brain`
(`mcp_servers/brain_server.py`) y la herramienta de agente `brain`
(`src/agent_tools/brain_tools.py`). Ver FAUSTUS.md §176 para el porqué y la
verificación en vivo.

**Autenticación.** Como el resto de los datos propios de una persona: toda
ruta exige `require_user` y trabaja sobre la bóveda de quien llama
(`owner = effective_user(request)`), salvo `PUT /settings`, que cambia un
ajuste de instalación (admin, `require_admin`). Un `ValueError` de
`src.brain.*` (una ruta inválida, un id de entidad o de papelera
desconocido, una fecha mal formada) se traduce a `400`; una nota inexistente,
a `404`.

## Rutas HTTP

Prefijo `/api/brain` en todas.

### Estado y sincronización

| Método | Ruta | Parámetros | Respuesta |
| --- | --- | --- | --- |
| `GET` | `/status` | — | `{enabled, vault_dir, notes, entities, relations, last_sync, extraction:{pending, llm_enabled}, wiki:{enabled}}` |
| `POST` | `/sync` | — | el informe de `vault.sync` (ver abajo) |

`last_sync` es el último informe de `vault.sync` guardado (`vault.last_sync`)
o `null` si nunca se sincronizó. El informe de sincronización, en ambas
rutas:

```json
{"at": "2026-09-23T10:00:00Z", "exported": 12, "imported": 3, "created": 1,
 "suppressed": 0, "conflicts": [], "guard_tripped": false, "errors": [],
 "duration_ms": 134, "notes": []}
```

`conflicts` y `errors` son listas de objetos/cadenas descriptivas; `notes`
es una lista de anotaciones de la propia pasada (p. ej. que el guardián de
borrado saltó); `guard_tripped: true` significa que una sincronización tenía
más ficheros espejados desaparecidos de golpe de los que
`brain_vault_delete_guard_ratio` permite, y no actuó sobre ninguno de ellos
en esa pasada.

### Notas

| Método | Ruta | Parámetros | Respuesta |
| --- | --- | --- | --- |
| `GET` | `/tree` | — | `{"folders": [str], "notes": [{"path","title","kind","source","updated_at","size"}]}` |
| `GET` | `/note` | `path` (vault-relativa) | `notes.read_note` (ver forma abajo) |
| `PUT` | `/note` | body `{"path","content"}` | `notes.write_note` → `{"note": <read_note>, "applied": {...}}` |
| `POST` | `/note` | body `{"title","folder"?,"content"?}` | `read_note` de la nota creada (`folder` por defecto `"Notes"`) |
| `POST` | `/note/rename` | body `{"path","new_title","update_links"?}` | `{"note": <read_note>, "updated_links": int}` |
| `DELETE` | `/note` | `path` | `{"trash_id", "effect"}` (`effect`: `suppressed`\|`removed`\|`hidden`) |

`read_note` (forma compartida por `GET /note`, `PUT /note`, `POST /note`,
`GET /daily` y la restauración de papelera):

```json
{"path": "Notes/Ideas de café.md", "title": "Ideas de café", "kind": "note",
 "source": null, "frontmatter": {"tags": ["cafe"]},
 "user_zone": "texto editable…", "generated": "", "content": "texto completo del fichero",
 "links": [{"target": "Otra nota", "path": "Notes/Otra nota.md", "resolved": true, "label": null}],
 "backlinks": [{"path": "Daily/2026-09-23.md", "title": "2026-09-23", "context": "…"}],
 "tags": ["cafe"], "updated_at": "2026-09-23T10:00:00Z", "editable": true}
```

Una nota espejada (`kind` `memory`/`personal`/`entity`/`project`/
`objective`/`concept`/`daily`/`home`, `source` no nulo) tiene `generated`
relleno con las secciones que la última sincronización escribió; `PUT /note`
sólo puede cambiar la zona editable — el título de una nota `mem:` deriva de
su propio texto y renombrarla se rechaza (`notes.rename_note` lanza
`ValueError`, traducido a 400) salvo cambiando el propio texto.

### Papelera

| Método | Ruta | Parámetros | Respuesta |
| --- | --- | --- | --- |
| `GET` | `/trash` | — | `{"items": [{"id","path","title","source","effect","deleted_at"}]}` |
| `POST` | `/trash/{trash_id}/restore` | — | `read_note` de la nota restaurada |

Restaurar deshace el efecto según la fuente: una memoria vuelve a estar
`suppressed=False`, una entrada personal se vuelve a añadir a `memory.json`,
una entidad se vuelve a mostrar (`hidden=False`) y una nota libre borrada se
vuelve a escribir tal cual estaba.

### Búsqueda, grafo, etiquetas, enlaces sin resolver

| Método | Ruta | Parámetros | Respuesta |
| --- | --- | --- | --- |
| `GET` | `/search` | `q`, `limit` (por defecto 20, tope 200) | `{"results": [{"path","title","kind","snippet","score"}]}` |
| `GET` | `/graph` | `center?`, `depth` (0-5, por defecto 1), `kinds?` (coma), `scope` (`notes`\|`entities`, por defecto `notes`) | `{"nodes":[…], "edges":[…]}` |
| `GET` | `/tags` | — | `{"tags": [{"tag","count"}]}` |
| `GET` | `/unresolved` | — | `{"links": [{"target","from":[paths]}]}` |

`GET /search` usa FTS5 (bm25 + impulso por título), insensible a acentos.
Con `scope=entities`, `/graph` devuelve `entities.graph(owner)` (ignora
`center`/`depth`/`kinds`); con `scope=notes` (por defecto), el grafo local o
global de notas — `center` es una ruta de nota, `depth` cuántos saltos desde
ella (0 = sólo el nodo), y un enlace `[[destino]]` que no resuelve a ninguna
nota aparece como un nodo de tipo `"unresolved"` en vez de desaparecer.

### Nota diaria

| Método | Ruta | Parámetros | Respuesta |
| --- | --- | --- | --- |
| `GET` | `/daily` | `date?` (`YYYY-MM-DD`; hoy si se omite) | `read_note` (se crea si no existía) |

### Entidades

| Método | Ruta | Parámetros | Respuesta |
| --- | --- | --- | --- |
| `GET` | `/entities` | `q?`, `type?` | `{"entities": [EntitySummary, …]}` (tope 200) |
| `POST` | `/entities` | body `{"name", "type"?, "aliases"?, "summary"?, "mentions"?: [source_ref], "relations"?: [{"rel", "to" \| "to_id" \| "value", "to_type"?, "valid_from"?, "evidence"?}]}` | `{"entity": EntitySummary, "created": bool, "relations": [...], "path"}` |
| `GET` | `/entities/{entity_id}` | `as_of?` (ISO) | `profile(entity_id, as_of)` + `path` (ver abajo) |
| `PATCH` | `/entities/{entity_id}` | body: cualquiera de `name`, `type`, `aliases`, `summary`, `hidden` | la entidad actualizada, enriquecida |
| `POST` | `/entities/merge` | body `{"keep","merge"}` | la entidad resultante (`keep`), enriquecida |

`POST /entities` crea la entidad o encuentra la que ya tiene ese nombre o alias
(`entities.upsert_entity`), le añade las fuentes de `mentions` (por ejemplo
`note:<ruta>`) y afirma cada relación de `relations` hacia otra entidad (`to` por
nombre, creada si falta con `to_type`; `to_id`) o hacia un valor literal (`value`).
Es idempotente: el mismo cuerpo dos veces deja una entidad, una mención por fuente
y una arista por relación; `summary` se actualiza salvo que esté bloqueado a mano.
Es la ruta por la que otra aplicación (las reglas del bus de la familia) escribe
entidades. La página de la bóveda se escribe en segundo plano, así que `path`
puede venir `null` en la primera respuesta.

Cada fila de `/entities` y la entidad devuelta por `GET /entities/{id}`,
`PATCH` y `merge` llevan `mentions` (lista de `source_ref`) y `relations`
(las vigentes, `include_closed=False`) además de los campos propios de
`entities.get_entity`. `GET /entities/{id}` añade además `"path"`: la ruta
de la nota de la bóveda que espeja esa entidad (`Entities/<Tipo>/<Nombre>.md`)
o `null` si aún no se ha exportado. `profile(id, as_of)`:

```json
{"entity": {"id","name","type","aliases",…},
 "facts": [{"source_ref","text","valid_from","valid_until","valid_now","created_at"}],
 "relations": [{"rel","dst_name","valid_from","valid_until","valid_at": true, …}],
 "history": [ /* relaciones cerradas, con sus ventanas */ ],
 "timeline": [{"at","kind","text","source_ref"}],
 "summary": "…", "summary_sources": ["mem:ab12cd34", …]}
```

`PATCH`/`merge` re-exportan la nota de la entidad afectada a la bóveda de
inmediato (best-effort — un fallo de exportación no rompe la respuesta).

### Hechos bitemporales

`GET /api/brain/facts` con `entity_id?`, `rel?`, `as_of?` (tiempo del mundo, ISO), `known_at?` (tiempo de registro, ISO), `include_closed?`, `limit?` (1-500). Sin fechas devuelve la vista vigente; con `as_of` lo que era cierto entonces (incluye relaciones cerradas; el intervalo es semiabierto `[valid_from, valid_until)`: una relacion cerrada justo en `as_of` ya no cuenta); con `known_at` lo que el cerebro creia entonces; ambos se combinan. Respuesta: `{mode, as_of, known_at, count, truncated, facts, functional_relations}`; cada hecho trae `valid_from`, `valid_until`, `recorded_at`, `superseded_at` (cuando empezo su retirada actual; vacio si esta vigente o restaurada), `status`, `superseded_by`. Fecha no ISO: 400. Un valor nuevo de una relacion funcional (`works_at`, `lives_in`, `located_in`) cierra el anterior sin borrarlo.

### Historial de un hecho
`GET /api/brain/fact-history` con `subject` (id, nombre o alias), `attribute` (por ejemplo `works_at`, «trabaja en») y `limit?` (1-200). Respuesta: `{subject, attribute, current, events, history_line, changes}`. Cada evento trae `id`, `value`, `valid_from`, `valid_until`, `recorded_at`, `status`, `supersedes` (el evento que reemplazó), `superseded_by` (el que lo reemplazó), `evidence`, `source` y `source_session`. Sujeto desconocido o atributo vacío: 400. Misma lectura en la herramienta MCP `brain_fact_history`.

### Línea de tiempo

| Método | Ruta | Parámetros | Respuesta |
| --- | --- | --- | --- |
| `GET` | `/timeline` | `entity?`, `q?`, `limit` (por defecto 200, tope 1000) | `{"events": […]}` |

Con `entity` (un id), la línea de tiempo es la de `profile(entity)["timeline"]`
recortada a `limit` y en orden descendente; sin `entity`, la línea de tiempo
cruzada de `temporal.timeline(owner, query=q, limit=limit)` — memorias
creadas, validadas desde/hasta, corregidas u olvidadas, y cambios de
relación, con `q` filtrando por texto.

### Pasadas en segundo plano, disparadas a mano

| Método | Ruta | Parámetros | Respuesta |
| --- | --- | --- | --- |
| `POST` | `/extract` | body `{"limit"?}` | `{"entities","relations","checked","llm_used","llm_skipped","errors": [str]}` |
| `POST` | `/wiki/refresh` | body `{"entity_id"?}` | `{"refreshed","skipped","errors": [str], ...}` |

`POST /extract` corre primero `entities.revalidate_if_needed` (silenciosa
ante error) y luego `extract.extract_pending(owner, limit=limit)`; el `errors`
de la capa de datos es un entero — la ruta lo traduce a la lista de cadenas
que espera el adaptador de Studio (`["N item(s) failed to extract"]` o `[]`).
`POST /wiki/refresh` con `entity_id` refresca sólo esa entidad
(`wiki.refresh_entity`, un resumen: `refreshed: 1` si `updated`/`fallback`,
`skipped: 1` si `locked`/`unchanged`/`disabled`/`deferred`); sin `entity_id`,
`wiki.refresh_stale(owner)` sobre todas las que lo necesiten, con `checked` y
`deferred` (cuántas se saltaron porque el modelo de utilidad estaba ocupado o
no residente — `background_llm_gate`, nunca carga ni descarga un modelo).

### Ajustes

| Método | Ruta | Body | Respuesta |
| --- | --- | --- | --- |
| `GET` | `/settings` | — | instantánea de los ajustes de abajo |
| `PUT` | `/settings` (admin) | cualquiera de los ajustes de abajo | la instantánea actualizada |

```json
{"memory_temporal_parse": true, "memory_temporal_supersede": true,
 "brain_enabled": true, "brain_vault_dir": "", "brain_vault_sync_seconds": 120,
 "brain_entity_extraction": true, "brain_llm_extraction": true,
 "brain_wiki_summaries": true, "brain_context_source": true,
 "owner_display_name": ""}
```

`brain_vault_delete_guard_ratio` (0.3) y `brain_llm_extraction_batch` (12)
existen como ajustes (`src/settings.py`) pero no se leen ni escriben por
estas rutas — se cambian con el mecanismo genérico de ajustes.

### Preguntas de varios saltos (`graph_ask`)

| Método | Ruta | Body | Respuesta |
| --- | --- | --- | --- |
| `POST` | `/ask` | `{"question", "plan_only"?, "max_steps"? (1-8, 6), "top_k"? (1-12, 6), "alpha"? (0-1, 0.5)}` | ver abajo |

Responde una pregunta que necesita dos o tres saltos sobre lo que sabe el
Cerebro (`src/brain/graph_ask.py`, `graph_plan.py`, `graph_index.py`). El
modelo de la instalación planifica la pregunta como un pequeño programa de
operadores `Retrieval(s,p,o)`, `Math`, `Deduce` y `Output` ligados por alias
(`s=o1`); los pasos que no dependen unos de otros corren a la vez, cada paso
posterior se reescribe con los resultados ya obtenidos, y cada recuperación
mira a la vez las aristas del grafo y los fragmentos de texto vinculados a las
entidades (un índice mutuo entidad ↔ fragmento sobre `entities`, `relations` y
`mentions`), fusionados con una suma ponderada min-max (`alpha` es el peso del
grafo). Nunca escribe en el Cerebro.

Siempre 200 con un `status`: `ok`, `degraded` (el plan no era utilizable y se
hizo una búsqueda plana, o algún paso falló), `no_model` (no hay modelo
configurado), `empty` (el Cerebro no tiene nada que consultar) o `error`.
Campos: `answer`, `values`, `plan` (texto), `steps` (por paso: operador,
tripletas, evidencia con `source_ref`, valores), `levels`, `sources`,
`model_calls`, `ms`. Con `plan_only` devuelve sólo el plan. El modelo sale del
endpoint `brain_ask` si existe, luego el de utilidad y por último el global.
La parte de planificación y de fusión adapta técnicas de KAG (Apache-2.0); la
atribución está en `THIRD_PARTY_NOTICES.md`.

### JSON Canvas (`.canvas`)

| Método | Ruta | Body / query | Respuesta |
| --- | --- | --- | --- |
| `POST` | `/canvas/export` | `{"scope"? (notes\|entities), "center"?, "depth"? (0-6, 1), "kinds"?, "tags"?, "group_by"? (kind\|folder\|tag\|none), "layout"? (auto\|force\|layers), "mode"? (file\|text), "include_unresolved"?, "limit"? (300, máx. 2000), "excerpt_chars"?, "save"?, "name"?}` | `{ok, canvas, stats, errors, path, saved_to, truncated, file_name, ...}` |
| `GET` | `/canvas/export.canvas` | los mismos como query | el `.canvas` como descarga |
| `POST` | `/canvas/import` | `{"canvas" (objeto o texto JSON), "name", "folder"? (Canvas), "dry_run"?, "prune"?}` | `{created, updated, unchanged, linked_existing, refs_unresolved, edges_written, edges_duplicate, edges_via_index, stale, pruned, written, notes, index_note, canvas_path}` |
| `DELETE` | `/canvas/import?name=&purge=` | — | `{removed, cleaned, canvas_file_removed}` |
| `POST` | `/canvas/validate` | `{"canvas"}` | `{ok, errors, nodes, edges}` |

`src/brain/canvas.py`. La exportación coloca los nodos sin solapes (fuerza
dirigida sin azar o columnas por distancia al centro, encajadas en una
rejilla), agrupa y colorea por tipo y etiqueta las aristas. La importación
escribe en `Canvas/<name>/` y es idempotente por id de nodo (frontmatter
`canvas` + `canvas_id`); las flechas van a un bloque gestionado
`%% canvas:<name> %%` de la nota de origen, salvo cuando el origen es una nota
que genera el Cerebro: entonces van a la nota índice del lienzo.

### Hechos ratificados

Una marca «ratificado» dice que el propietario ha confirmado un hecho, una
entidad o una nota; lo ratificado manda sobre lo que archivan los agentes. La
marca vive en su propia tabla (`src/brain/ratified.py`), clave `(owner, ref)`,
con `ref` = `rel:<id>` (un hecho), `ent:<id>` (una entidad) o `note:<ruta>`.

| Método | Ruta | Cuerpo | Respuesta |
| --- | --- | --- | --- |
| `POST` | `/ratify` | `{ref, note?}` | `{ref, ratified: true, ratified_at, note}`; `{ref, off: true}` quita la marca y devuelve `{ref, ratified: false, removed}` |
| `GET` | `/ratified` | — | `{ratified: [{ref, ratified_at, note}], count}` |

Qué cambia al ratificar: un hecho funcional (`works_at`, `lives_in`,
`located_in`) ratificado no lo cierra un valor posterior sin ratificar —los dos
quedan abiertos y aparecen como contradicción—; la fuente de Context Engine
trata una entidad o nota ratificada como palabra del propietario
(`human_explicit` / `user_instruction`) y, en la tarjeta de una entidad, deja
fuera el valor sin ratificar que contradice a uno ratificado; `/facts`, los
perfiles de entidad (`relations[].ratified`, `entity.ratified`) y
`GET /note` (`ratified`) llevan la marca. Renombrar una nota conserva su marca.

### Revisión: contradicciones y caducidad

| Método | Ruta | Parámetros | Respuesta |
| --- | --- | --- | --- |
| `GET` | `/review` | `soon_days?` (por defecto 14) | `{contradictions, expired, counts: {contradictions, unsettled, expired, soon, ratified}}` |
| `POST` | `/review/resolve` | `{action, ref, value?, until?, note?}` | `{action, ref, changed: [ref], entities, new_ref?, expires_at?}` |

*Contradicción*: una relación funcional con dos valores abiertos a la vez
(`add_relation` cierra el desfasado cuando la cronología lo decide; si no, los
deja abiertos). Cada una trae `entity`, `rel`, `options[]` (`ref`, `value`,
ventana, `evidence`, `method`, `ratified`; el ratificado primero) y
`settled_by_ratification`. *Caducado*: un hecho con `valid_until` ya pasado que
sigue `active`, o una nota con `caduca`, `expires` o `valid_until` en su
frontmatter; `state` es `expired` o `soon` (caduca dentro de `soon_days`).

Acciones de `resolve`: `keep` (ratifica ese hecho y archiva los otros valores
vigentes de la misma entidad y relación), `archive` (un hecho pasa a
`retracted` y una nota va a la papelera), `update` (`value` sustituye al valor,
el anterior
queda cerrado como `superseded` y el nuevo ratificado) y `renew` (`until` es la
nueva fecha de caducidad y una cadena vacía la quita). Renovar la caducidad
de una nota conserva su contenido. Un dato mal formado es 400.

### Galaxia

`GET /galaxy` con `limit?` (por nube, hasta 1000) y `kinds?` (lista separada por
comas de `project`, `agent`, `session`, `output`, `entity`). Devuelve
`{nodes, links, counts, warnings, radius, kinds}`: cada nodo trae `id`
(`<tipo>:<id>`), `kind`, `label`, `pos` (x, y, z), `size` y, en las entidades,
`ratified` y `ref`; cada enlace es un par de ids (sesión → proyecto y agente,
salida → sesión o proyecto, entidades entre sí por sus relaciones). La
disposición la calcula el servidor y es determinista: proyectos sobre una
esfera, agentes en una interior, cada sesión o salida orbitando a su padre, las
entidades en una cáscara exterior. Una fuente que no se puede leer vacía su
nube y se dice en `warnings`. `src/brain/galaxy.py`.

## Servidor MCP `brain`

`mcp_servers/brain_server.py`. La bóveda sobre la que trabaja la fija la
variable de entorno `ODYSSEUS_MCP_BRAIN_OWNER` (o `ODYSSEUS_BRAIN_OWNER`);
sin ella, las herramientas de lectura caen a nivel de instalación pero
`brain_write_note`, `brain_append_note`, `brain_sync`, `brain_remember` y `brain_ratify` se rechazan en vez de
escribir en la bóveda de nadie en particular.

| Herramienta | Argumentos | Qué hace |
| --- | --- | --- |
| `brain_search` | `query`, `limit?` (1-50) | Notas libres + entidades que casan el texto. Sólo lectura. |
| `brain_read_note` | `path` | Una nota completa: frontmatter, etiquetas, enlaces, backlinks. Sólo lectura. |
| `brain_write_note` | `path?`, `title?`, `folder?`, `content` | Con `path`, reemplaza la zona editable de una nota que existe (la sección generada se conserva); sin `path`, crea una con `title` bajo `folder` (por defecto `Notes`). |
| `brain_append_note` | `path`, `content` | Añade texto al final de la zona editable de una nota, sin borrar lo que ya había. |
| `brain_entity` | `entity_id?` \| `name?`, `as_of?` | El perfil completo de una entidad (hechos, relaciones, línea de tiempo). Sólo lectura. |
| `brain_timeline` | `entity_id?` \| `name?`, `query?`, `limit?` (1-500) | La historia de una entidad, o la línea de tiempo cruzada si no se da entidad. Sólo lectura. |
| `brain_facts_as_of` | `entity_id?` \| `name?`, `rel?`, `as_of?`, `known_at?`, `include_closed?`, `limit?` | Relaciones con ambos ejes de tiempo (vigente por defecto; `as_of` = mundo, `known_at` = lo que se sabia). Solo lectura. |
| `brain_graph_neighbors` | `path?`, `depth?` (1-4), `scope?` (`notes`\|`entities`) | El grafo local alrededor de una nota, o el grafo entero de entidades si no se da `path`. Sólo lectura. |
| `brain_graph_ask` | `question`, `plan_only?`, `max_steps?`, `top_k?`, `alpha?` | Responde una pregunta de dos o tres saltos: plan por operadores, pasos en paralelo, grafo y texto fusionados. Usa el modelo global; sólo lectura. |
| `brain_canvas_export` | `scope?`, `center?`, `depth?`, `kinds?`, `tags?`, `group_by?`, `layout?`, `mode?`, `limit?`, `name?`, `save?`, `include_canvas?` | El grafo (o un subgrafo) como JSON Canvas 1.0; con más de 40 nodos el documento sólo va en línea con `include_canvas`. |
| `brain_canvas_import` | `canvas?` \| `path?`, `name?`, `folder?`, `dry_run?`, `prune?`, `undo?`, `purge?` | Importa un `.canvas` como notas y enlaces (o lo deshace con `undo`). Se rechaza sin propietario configurado. |
| `brain_sync` | — | Sincroniza la bóveda ahora mismo (importa ediciones manuales, reexporta, reindexa). |
| `brain_remember` | `name`, `type?`, `aliases?`, `summary?`, `mentions?`, `relations?` | Archiva una entidad y sus hechos: crea o encuentra la entidad por nombre o alias y afirma `relations` (`[{rel, to \| to_id \| value, valid_from?, valid_until?, evidence?}]`). Idempotente. Se rechaza sin propietario configurado. |
| `brain_ratify` | `ref?`, `note?`, `off?` | Marca `rel:`/`ent:`/`note:` como ratificado, o quita la marca con `off`; sin `ref` lista lo ratificado. Se rechaza sin propietario configurado. |
| `brain_review` | `action?`, `ref?`, `value?`, `until?`, `note?`, `soon_days?` | Sin `action`: contradicciones y contenido caducado o a punto de caducar. Con `action` (`keep`, `archive`, `update`, `renew`) y `ref`: resuelve un elemento. Resolver se rechaza sin propietario configurado. |
| `brain_galaxy` | `kinds?`, `limit?` | La galaxia: nubes de proyectos, sesiones, agentes, salidas y entidades con posiciones 3D y enlaces. Sólo lectura. |

`brain_entity`/`brain_timeline` aceptan `name` como alternativa a
`entity_id`: se resuelve con la primera coincidencia de
`entities.list_entities(owner, q=name, limit=1)`, y si no hay ninguna la
herramienta devuelve un mensaje de error nombrado (`no entity matches
'<name>'`) en vez de un perfil vacío.

### Memoria compartida desde Claude o Codex

El servidor MCP `brain` basta para leer y escribir el Cerebro desde fuera de
Faustus: `brain_search`, `brain_read_note`, `brain_write_note`,
`brain_append_note`, `brain_entity`, `brain_facts_as_of` y `brain_timeline`
leen; `brain_write_note`, `brain_append_note` y `brain_remember` escriben notas
y hechos; `brain_ratify` y `brain_review` los confirman y resuelven. Es el mismo
almacén que ve la pantalla Cerebro, así que lo que un agente externo archiva
aparece en la revisión y en la galaxia, y lo que el propietario ratifica allí lo
respeta el agente externo al leerlo.

Se conecta como cualquier servidor MCP por stdio. `ODYSSEUS_MCP_BRAIN_OWNER` dice
de quién es la bóveda (sin él las herramientas de escritura se rechazan por su
nombre) y `ODYSSEUS_DATA_DIR`, si Faustus usa una carpeta de datos distinta de la
predeterminada, apunta a ella.

Claude Code:

```
claude mcp add faustus-brain -e ODYSSEUS_MCP_BRAIN_OWNER=<usuario> -- <python de Faustus> <carpeta de Faustus>/mcp_servers/brain_server.py
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.faustus-brain]
command = "<python de Faustus>"
args = ["<carpeta de Faustus>/mcp_servers/brain_server.py"]
env = { ODYSSEUS_MCP_BRAIN_OWNER = "<usuario>" }
```

## Herramienta de agente `brain`

`src/agent_tools/brain_tools.py`. Una sola herramienta, `action` como
discriminador; el dueño viene siempre del contexto de ejecución del turno,
nunca de un argumento del modelo (misma disciplina que `context_recall` y
`manage_memory`).

| `action` | Argumentos | Resultado |
| --- | --- | --- |
| `search` | `query`, `limit?` | notas + entidades que casan |
| `read` | `path` | una nota, en `output` su zona editable |
| `write` | `path?`, `title?`, `folder?`, `content` | crea o edita una nota |
| `append` | `path`, `content` | añade sin borrar lo que había |
| `entity` | `entity_id?` \| `name?`, `as_of?` | el perfil de una entidad |
| `timeline` | `entity_id?` \| `name?` \| `query?`, `limit?` | la historia de una entidad o la cruzada |
| `neighbors` | `path?`, `scope?`, `depth?` | el grafo local de notas o el de entidades |
| `daily` | `date?` | la nota diaria de hoy o de `date` |
| `facts` | `entity_id?` \| `name?`, `rel?`, `as_of?`, `known_at?`, `include_closed?` | relaciones bitemporales (ver Hechos bitemporales) |
| `remember` | `name`, `type?`, `aliases?`, `summary?`, `mentions?`, `relations?` | archiva una entidad y sus hechos |
| `ratify` | `ref?`, `off?`, `note?` | marca o desmarca `rel:`/`ent:`/`note:` como ratificado; sin `ref` lista lo ratificado |
| `review` | `soon_days?` | contradicciones y contenido caducado |
| `resolve` | `how` (`keep`, `archive`, `update`, `renew`), `ref`, `value?`, `until?` | resuelve un elemento de la revisión |

Las acciones de sólo lectura (`search`, `read`, `entity`, `timeline`,
`neighbors`, `facts`, `review`) pasan la puerta de contexto externo (`src/context_tool_gate.py`,
tabla de reglas de §175) sin pedir tarjeta de aprobación; `write`, `append` y
`daily` sí la piden, con el mismo trato que `manage_memory`. Editar una nota
espejada por `write`/`append` sólo toca su zona editable — la sección
generada de la última sincronización se conserva igual que en las rutas HTTP
y en el servidor MCP.

La herramienta de agente `graph_ask` (`src/agent_tools/graph_ask_tool.py`,
capacidad de lectura privada, sin tarjeta de aprobación) recibe los mismos
argumentos que `POST /ask` como JSON y devuelve la misma respuesta; el dueño
sale del contexto del turno.

## Fuente del Context Engine

`src/context_engine/adapters/brain.py` (`BrainSource`, `source_id="brain"`,
sección `retrieved_memory`) no es una superficie que se llame directamente:
compone, para el paquete de contexto de un turno, una tarjeta por cada
entidad mencionada por nombre o alias en el mensaje
(`entities.entities_in_text`) y las mejores notas libres para la consulta
(`notes.search`). Apagada del todo bajo `allow_personal_memory=False`
(Incógnito) y, además, tras su propio ajuste `brain_context_source`
(independiente de `brain_enabled`). `source_ref`: `ent:<entity_id>` o
`note:<ruta>`. Una entidad o nota ratificada se gradúa como palabra del
propietario (`human_explicit` / `user_instruction`) y gana a una archivada por
un agente cuando las dos chocan.
