---
name: estudio-datos-a-informe
description: "Convierte un CSV o una tabla en un XLSX comprobado y un informe corto con la fuente de cada cifra. Use when asked for a data-to-report handoff, recuentos por estado, cifras con fuentes o un informe de una página a partir de datos."
version: 1.0.0
category: writing
tags: [estudio, datos, informe, csv, xlsx, docx, tabla, cifras, fuente, recuento, spreadsheet, report, data_query, data_report]
apps: [nightingale, writer]
accepts: [data-table]
produces: [data-table, editable-report]
status: published
source: imported
---

## When to Use

Cuando una orden pide pasar de un CSV o una tabla a un informe breve, con un conjunto comprobable para que la siguiente persona pueda reproducir las cifras.

## Procedure

1. Consulta las herramientas publicadas por el puesto de datos. Usa `hub_call_app` para `data_ingest`, `data_profile` y `data_query`. Trabaja sobre el conjunto y la versión confirmados. Calcula con las herramientas del puesto y declara la llamada y el error si una operación queda bloqueada.
2. Prepara la tabla con `data_transform` y expórtala con `data_export`. Usa `hub_piece_validate` con el perfil `spreadsheet` y la identidad del conjunto en `requirements.dataset` cuando el requisito incluya procedencia.
3. Si necesitas `data_report`, consulta su disponibilidad. Requiere el módulo Cálculo y el conjunto registrado con `data_register` para Laplace. Activar el módulo cambia un ajuste. Si el encargo autoriza ese cambio, decláralo y conserva cómo deshacerlo. Si solo necesitas resumir una tabla pequeña, usa los resultados de `data_query`.
4. Compón el informe editable en el puesto de escritura con `wh_create_writing` y expórtalo con `wh_publishing_export`. Usa `wh_update_writing` para corregir el texto o el título antes de la exportación final. Atribuye cada cifra a la consulta, el conjunto, la versión y el registro disponible. Si el editor o exportador introduce un título provisional como «Section 1 -», corrígelo en la fuente editable y vuelve a exportar.
5. Abre el DOCX exportado con `hub_eyes_look` en modo documento. Contrasta `facts.pages`, los encabezados y la legibilidad con el encargo.

## Pitfalls

- Aplica «a la primera» únicamente a las filas cerradas cuando la métrica mida entregas. Explicita el denominador y la definición de revisión.
- Redacta el informe para su destinatario. Deja el historial de llamadas en el recibo del trabajo.
- Conserva el estado de publicación y las puertas de la orden durante la preparación del informe.

## Verification

- Relee cada cifra desde su consulta. Comprueba el resultado del XLSX y abre la exportación final para verificar el título, las fuentes y el número de páginas.
