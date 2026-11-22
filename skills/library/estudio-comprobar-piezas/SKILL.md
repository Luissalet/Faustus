---
name: estudio-comprobar-piezas
description: "Comprueba piezas de una orden con hub_piece_validate y hub_eyes_look y da un veredicto por detalle. Use when asked to inspect or validate production pieces, comprobar piezas, mirar una pieza o contrastar un entregable con su encargo."
version: 1.1.0
category: testing
tags: [estudio, comprobar, validar, piezas, órdenes, encargo, mirar, veredicto, hub_piece_validate, hub_eyes_look, inspection, validation]
status: published
source: imported
---

## When to Use

Cuando te pidan comprobar una pieza de una orden del estudio, mirar una lámina, revisar un documento o verificar una cifra contra su fuente. También sirve para revisar varias piezas de una orden antes de un relevo.

## Procedure

1. Localiza la orden, su encargo y la revisión de cada pieza. Usa las herramientas nativas del Hub. Si no hay conexión MCP, llama a la herramienta con `hub.cmd tool <nombre> --args-file <fichero.json>` desde la ruta configurada del Hub.
2. Ejecuta `hub_piece_validate` con `piece_id`, `space_id` y el perfil que corresponda a la pieza o al encargo. Conserva el resultado literal `pass`, `fail` o `unmeasured`, junto con la causa. Si el perfil no mide las cifras del informe, contrasta cada cifra con la fuente y deja constancia de esa comprobación.
3. Usa `hub_eyes_look` con el archivo de esa revisión. Indica si el personaje está de frente o de espaldas y describe los lados desde su punto de vista. Atribuye lo que devuelve la herramienta y, si has inspeccionado los píxeles, identifica esa observación por separado.
4. Da un resultado por detalle. Si una vista no permite verlo, indícalo como `unclear` y pide otra vista si hace falta. Si una palabra puede referirse a un objeto o a un color, lee primero el encargo. Por ejemplo, «rosa y costa» en la tinta de un mapa puede referirse a la rosa de los vientos. Declara cualquier ambigüedad que siga abierta en el encargo.
5. Si te piden qué ha cambiado, localiza la pieza anterior por ruta o id. En un trabajo de una orden, consulta `revision_comparisons` en `hub_agora_job`. Abre las dos revisiones y coteja el mismo detalle en vistas equivalentes. Para cada cambio cita ambas piezas o revisiones y la observación, el recorte o la medida que lo demuestra. Si falta la anterior, no abre o no muestra ese detalle, escribe «sin referencia anterior» en esa fila y describe únicamente lo comprobado en la pieza actual.

## Pitfalls

- `unmeasured` indica que una comprobación quedó sin medir. Una esquina que queda fuera de plano tampoco permite calificar el detalle.
- En una revisión de solo lectura usa `hub_piece_validate`. La variante `hub_piece_validate_record` anota en la orden. Las decisiones de conservar o cancelar corresponden a la persona.
- Si falla una llamada, indica qué herramienta usaste, sus argumentos relevantes y el error. Conserva la incertidumbre de cada observación.
- Un nombre de archivo, una descripción previa o el encargo pueden ayudar a localizar la revisión anterior. Para afirmar que algo estaba, ha desaparecido o se mantiene, compruébalo en ambas piezas.

## Verification

- Comprueba que cada veredicto técnico coincide con el recibo y que cada detalle visual señala la pieza, la revisión y la vista que lo sustenta.
- Respeta la extensión pedida, incluso si son dos líneas por pieza. Para cifras, indica la fuente de cada valor.
