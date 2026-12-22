---
name: estudio-produccion
description: Use when preparing or checking a studio handoff. Consulta puestos y dependencias, comprueba la pieza con el Hub y devuelve defectos reproducibles.
version: 1.0.0
category: planning
tags: [estudio, production, handoff, evidence]
status: published
source: imported
---

## When to Use

Cuando recibas un encargo del estudio que parte de una orden, deja una pieza a otro puesto o requiere comprobar un resultado.

## Procedure

1. Lee el expediente, las dependencias y las decisiones de la orden. Usa `hub_station_catalog` si necesitas identificar el siguiente puesto: con `from_type` y `to_type` propone la cadena.
2. Abre la pieza recibida y comprueba que contiene los detalles exigidos. Usa `hub_piece_validate` con el perfil de la pieza y `hub_eyes_look` si hace falta una vista. Distingue lo comprobado de lo que queda sin medir o ver.
3. En el relevo, conserva el origen, la versión y los detalles obligatorios. Al encontrar un defecto, devuelve los pasos, la vista o la pose al puesto que lo introdujo.
4. Usa las herramientas nativas del Hub si están disponibles. Para una herramienta que no aparezca, llama al `hub.cmd` instalado mediante la ruta absoluta del encargo: `hub.cmd tool <nombre> --args-file <argumentos.json> --json`.

## Trabajador confinado

Reclama, actualiza y entrega por el conector del Ágora con el `task_id`, el
`space_id` y el `agent` del lanzamiento. Usa las rutas de lectura para las
entradas y las rutas de escritura para las salidas. `ls` y `glob` pueden listar
ambos grupos. Si el lanzamiento declara herramientas de una aplicación,
llámalas con `hub_call_app`. Usa un fichero de entrada declarado y una ruta
absoluta de salida para el XLSX. Si el catálogo de este turno omite la
herramienta, pide su esquema con `lookup_tools`. Para importar o exportar tablas,
el módulo Datos debe estar activo antes de lanzar el trabajador.
Si el ámbito señala argumentos que sobran o faltan, corrige las claves que
nombra el mensaje antes de repetir la llamada.

Para un XLSX con una hoja por tabla, llama a `data_export` con `mode: "sheets"` y
`format: "xlsx"`: `dataset` es la primera hoja (`sheet_name`, `totals`) y
`extra_sheets` lleva el resto, cada una con `dataset` y, si quieres, `version`,
`sheet_name` y `totals`. Todos los conjuntos deben ser de tu encargo. Con
`mode: "flat"` no se admiten `sheet_name`, `totals` ni `extra_sheets`. `lang`
(`"es"` o `"en"`) fija el idioma de la fila de totales y de los errores. El recibo
de `data_export` sirve para `data_export_undo`.

Para un DOCX, crea una sesión con `wh_document_new` y guarda en una ruta nueva
con `wh_document_save_new`. Declara también la carpeta para lectura y reabre el
DOCX con `wh_document_open`. Coteja el texto con `wh_document_text` y cierra las
sesiones con `wh_document_close`. Para retirar el fichero creado, llama a
`wh_document_save_undo` con el token del recibo mientras sigan en ejecución el
mismo trabajador y el motor documental. Conserva el fichero si forma parte de la
entrega.

Para dar título, encabezados, listas o tablas al DOCX, declara también
`wh_document_import` y llámalo con `html` (`h1`-`h6`, `p`, `ul`/`ol`/`li`, `table` con
`thead`/`tbody`/`tr`/`th`/`td`, `strong`, `em`, enlaces `http(s)`). Devuelve una sesión
nueva, o reemplaza el contenido de una tuya si pasas `sessionId`. No admite imágenes,
estilos, scripts ni `assets`; el mensaje nombra la etiqueta o el atributo que sobra.
`colspan` y `rowspan` van de 1 a 50, `start` de 0 a 10 000 y el HTML no pasa de 512 KB.
Después guarda con `wh_document_save_new`.

Registra el XLSX con `hub_agora_piece_add`, indicando también su `order_id`.
Con el id de pieza devuelto, ejecuta `hub_piece_validate_record` con el perfil
`spreadsheet`, los requisitos de filas y columnas y el `output_path` absoluto.
En `requirements.columns`, indica cada columna con `name` y `type`.
La carpeta puede estar declarada solo para escritura. La comprobación usa la
revisión almacenada por el Ágora. Para medir directamente el XLSX en esa carpeta,
usa `hub_piece_validate` con `path` y el perfil `spreadsheet`. Entrega con
el identificador de pieza y el resultado de la comprobación. Las puertas se
deciden en las páginas de la persona.

## Pitfalls

- Un resultado sin medir sigue pendiente de comprobación. Si la vista omite un detalle, indica qué vista permitiría comprobarlo.
- Repite la comprobación cuando cambie la revisión de la pieza que abre el siguiente puesto.

## Verification

- La pieza abre por la vía del puesto receptor y cada requisito queda comprobado o declarado pendiente.
- La decisión de conservar corresponde a la persona.
