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

1. Lee el expediente, las dependencias y las decisiones de la orden. Usa `hub_station_catalog` o `hub_station_chain` si necesitas identificar el siguiente puesto.
2. Abre la pieza recibida y comprueba que contiene los detalles exigidos. Usa `hub_piece_validate` con el perfil de la pieza y `hub_eyes_look` si hace falta una vista. Distingue lo comprobado de lo que queda sin medir o ver.
3. En el relevo, conserva el origen, la versión y los detalles obligatorios. Al encontrar un defecto, devuelve los pasos, la vista o la pose al puesto que lo introdujo.
4. Usa las herramientas nativas del Hub si están disponibles. Para una herramienta que no aparezca, llama al `hub.cmd` instalado mediante la ruta absoluta del encargo: `hub.cmd tool <nombre> --args-file <argumentos.json> --json`.

## Pitfalls

- Un resultado sin medir sigue pendiente de comprobación. Si la vista omite un detalle, indica qué vista permitiría comprobarlo.
- Repite la comprobación cuando cambie la revisión de la pieza que abre el siguiente puesto.

## Verification

- La pieza abre por la vía del puesto receptor y cada requisito queda comprobado o declarado pendiente.
- La decisión de conservar corresponde a la persona.
