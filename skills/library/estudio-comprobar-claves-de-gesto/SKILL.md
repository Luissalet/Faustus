---
name: estudio-comprobar-claves-de-gesto
description: "Compara las claves inicial y final de un gesto cuadro a cuadro y comprueba que se conserva la identidad. Use when asked to compare gesture keyframes, comprobar claves 0 y 48, mirar borradores de un gesto o revisar manos y mapa al desenrollar, voltear o pasar un objeto."
version: 1.0.0
category: testing
tags: [estudio, comprobar, claves, gesto, inicio, final, manos, mapa, identidad, espejado, voltear, desenrollar, keyframes, inspect_image, hub_eyes_look]
apps: [prospero]
accepts: [image]
status: published
source: imported
---

## When to Use

Cuando revises una pareja de claves de inicio y final de un gesto, por ejemplo dos imágenes de un personaje que abre, voltea o pasa un objeto. Comprueba qué cambia en el gesto y qué rasgos deben mantenerse entre ambas imágenes.

## Procedure

1. Identifica el gesto, el momento y los dos archivos de la misma pareja. Mira cada imagen con `hub_eyes_look` y compara el par en conjunto con `inspect_image` en modo `compare` o con las dos imágenes abiertas a la vez. Amplía manos y objeto antes de concluir.
2. Separa los objetos por forma, material y posición. Un mapa enrollado y un tubo de planos pueden aparecer juntos. Asocia cada uno a la mano o al lado del personaje e indica hacia dónde mira para justificar izquierda y derecha.
3. Compara manos, postura y marcas asimétricas. Un dibujo que pasa de un lado al otro al quedar espejado puede mostrar el volteo. Comprueba también capa, túnica, pelo, accesorios y marcas del objeto. Si cambia un rasgo que el encargo exige mantener, señala el defecto aunque el gesto se lea.
4. Devuelve una línea por pieza con el gesto esperado, lo que muestran las manos y el objeto, la continuidad de identidad y el veredicto solicitado. La revisión de las claves deja intactas la orden y sus puertas.
5. Si te piden qué ha cambiado frente a una revisión anterior, identifica esa pieza por ruta o id. En un trabajo de una orden, consulta `revision_comparisons` en `hub_agora_job`. Abre la clave anterior y la actual del mismo instante y coteja el detalle en vistas equivalentes. Cita ambas revisiones y el recorte o la medida que sustenta cada cambio. Si la anterior falta, no abre o no muestra ese detalle, escribe «sin referencia anterior» en esa fila y describe únicamente lo que se ve en la revisión actual.

## Pitfalls

- Contrasta las descripciones de visión con los píxeles y declara las discrepancias. Una descripción que diga que falta un accesorio puede corresponder a una oclusión o a una lectura equivocada.
- Si solo has podido abrir una de las dos claves, indica que falta comparar el par y qué observación queda pendiente.
- Las claves de inicio y final muestran un gesto dentro de la misma revisión. Para afirmar qué cambió entre revisiones, coteja el mismo instante en las dos.

## Verification

- Cada veredicto identifica el par y un cambio visible o un rasgo conservado. Revisa que las referencias a izquierda y derecha sigan el punto de vista del personaje.
