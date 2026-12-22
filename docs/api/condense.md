# Condensar a mano — `/api/session/{id}/condense*`

CONTRATO_CABLES2 F3. Un botón manual, distinto de la compactación
automática: el usuario elige un rango explícito de turnos ya cerrados
("esto ya está resuelto, pliégalo") y lo colapsa en una única fila de
resumen, con deshacer completo.

Implementación: `src/condense.py` (lógica + acceso a BD, sin FastAPI),
`routes/condense_routes.py` (rutas).

## Cómo se relaciona con la compactación automática

`src.context_compactor.maybe_compact` compacta el **prompt** de un turno
cuando se acerca al límite de contexto del modelo — automático, disparado
por presupuesto, opera sobre mensajes ya filtrados por `build_chat_context`.

`condense()` opera sobre `session.history` directamente, por índice de
fila — manual, disparado por el usuario, y **persiste**: de verdad reduce
lo que cada turno futuro tiene que reenviar, vía
`SessionManager.fold_messages` (el mismo camino de escritura durable que
usa `context_compactor._update_session_history`). Los mensajes se quedan en
la conversación, marcados (`core/message_folds.py`); lo que cambia es lo que
lee el modelo.

Ambos comparten el mismo prompt de auto-resumen, la misma resolución de
modelo/endpoint y la misma puerta de privacidad: `condense()` llama a
`src.context_compactor.summarize_rows(rows, endpoint_url=..., model=...,
headers=..., owner=...)`, la función que `maybe_compact` extrajo para este
mismo fin — un rango condensado a mano y uno compactado automáticamente se
leen igual de cara al modelo.

## Reglas del rango

- `0 <= start < end <= len(history) - 2` — **la última fila de la historia
  nunca es elegible**: es el turno vivo con el que el usuario está a mitad
  de conversación, no historia asentada.
- El rango cubre al menos 2 filas.
- Ninguna fila del rango puede llevar ya `metadata.condensed` (ya
  condensada a mano) ni `metadata.compacted` (ya plegada por compactación
  automática), ni estar cubierta por un resumen — condensar una fila condensada anidaría resúmenes en
  silencio; el arreglo es expandirla primero (`error_class:
  "condense.nested"`, 409).

Owner-scoped como `src.side_threads`: una sesión ajena responde
exactamente igual que una inexistente (404). Errores planos: `{"error":
str, "error_class": "condense.<motivo>"}` — nunca anidados bajo `detail`.

## Deshacer

`expand()` quita la fila de resumen y sus mensajes vuelven a mandarse al
modelo (`SessionManager.unfold_messages`). Vale para cualquier resumen con
`metadata.fold_id`: el de un rango condensado a mano y el de una
compactación, sola o con `/compact`.

Los rangos condensados con versiones anteriores guardaban la única copia de
sus filas en `metadata["condensed_from"]`; `expand()` las reconstruye tal
cual y las reinserta donde estaba el resumen.

## Rutas

| Método | Ruta | Body / Query | Respuesta |
|---|---|---|---|
| GET | `/api/session/{id}/condense/preview` | query `start`, `end` | `{"rows", "tokens_before", "tokens_after_estimate", "turns": [{"index","role","excerpt"}]}` |
| POST | `/api/session/{id}/condense` | `{"start", "end"}` | `{"summary_index", "removed", "tokens_before", "tokens_after"}` |
| POST | `/api/session/{id}/condense/{index}/expand` | — | `{"restored": n}` |

`GET .../condense/preview` no hace ninguna llamada a LLM — solo valida el
rango y estima tokens (`src.model_context.estimate_tokens`), para que el
`CondenseDialog` del Studio lo pueda llamar en cada edición de `start`/
`end` sin coste.

`POST .../condense` es async: llama a `summarize_rows` (una llamada real al
modelo de utilidad de la sesión). Si falla — el modelo, la red, la puerta
de privacidad — no degrada en silencio: propaga `condense.summary_failed`
(502) y la historia queda intacta.

`error_class` conocidos: `condense.not_found` (404), `condense.
range_invalid` (400), `condense.nested` (409), `condense.summary_failed`
(502), `condense.not_condensed` (404), `condense.persist_failed` (500).

## Fila de resumen

La fila va justo detrás del rango y es `role="system"`, con `content` de la
forma `[Condensed: turns {start+1}–{end+1}]\n{resumen}` y
`metadata`:

```json
{
  "condensed": true,
  "summarized_count": 3,
  "fold_id": "...",
  "range": [start, end],
  "model": "...",
  "created_at": "..."
}
```

`summary_index` en la respuesta de `POST .../condense` es el índice de esa
fila en la NUEVA historia — `end + 1`, porque el rango no se mueve. Ese mismo índice es el que `POST .../condense/{index}/
expand` espera.
