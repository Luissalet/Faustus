---
name: studio-nikias-print-color
description: Colour a closed printable mesh from a reference of the same pose in Nikias, check printability and export a painted 3MF with its ordered filament palette. Use when a figure or base must be printed in several filaments and the colours come from an approved coloured model.
version: 1.1.0
category: engineering
tags: [studio, nikias, color, 3mf, multicolor, print, palette, filament, color-impresion, colores, figura, impresion-3d]
apps: [nikias]
accepts: [closed-print-mesh]
produces: [coloured-3mf]
status: published
source: imported
---

## When to Use

The colour step of the figure branch (`studio-figure-print-and-slice` calls it).

- **Receives:** a closed STL at final size, and a coloured reference of the same pose, scale and origin (a GLB with flat colours per part).
- **Delivers:** a painted `orca` 3MF for multicolour slicing, a standard `color` 3MF for exchange, the ordered palette, three views of the coloured result, and the printability check. A one-colour print can use a standard 3MF with a single palette entry.

## Procedure

1. **Reach the station.** Check `hub_app_status {app:"nikias"}` and use `hub_start_app` if it is down. Read the live catalogue with `hub_app_tools` and call `hub_call_app {app:"nikias", tool, arguments, reason, timeout_s}`. Without MCP, use the absolute path to `hub.cmd` and select the intended Hub profile. Keep the call arguments and replies with the order.
2. **Project.** `project_create {source:<closed STL>, name}`.
3. **Reference.** `source_add {project_id, path:<coloured GLB>, name}`; keep `source_id`.
4. **Colour.** `color_start {project_id, mode:"model", colors:<n>, source_id}` with the number of filaments specified by the order. Poll `job_status {job_id}`.
5. **Printability.** `print_check {project_id}`.
6. **Export.** For multicolour printing, call `result_export {project_id, formats:["orca","color"], variants:false, folder}`. Use the returned file ending in ` OrcaSlicer.3mf` for slicing. Keep the standard `color` file for exchange. For a one-colour order, use `colors:1` when colouring and export `formats:["color"]`.
7. **Look.** `figure_look {project_id, what:"color", views:["iso","iso_back","left"], size:500}` and open the image.
8. **Hand off.** Register the slicing input with `hub_agora_piece_add` as `coloured-3mf`, linked to the closed mesh revision. Pass the palette and views with it. Keep the printed slot numbers from the colour list: palette index 0 is slot 1. Supply one resolved filament profile per slot to `hub_print_slice`, in palette order, with the matching RGB. Follow `studio-figure-print-and-slice` to verify deposition. Stop Nikias if you started it for this job.

## Pitfalls

- The reference and the closed mesh must share pose, scale and origin. Colour moved onto a mesh closed by another tool came out shifted (90th percentile distance 0.101 against 0.0069 when both came from the same model).
- The `orca` export carries filament painting per triangle. The standard `color` export carries surface appearance, which OrcaSlicer 2.3.1 can slice as a single filament even when the mesh looks multicoloured. The `bambu` export identifies itself as a project file. Use `orca` for multicolour Hub slicing with external presets.
- Each colour is a filament change: merge near-identical colours before exporting.
- The printability check here does not replace the mesh inspection in Vulcan (`asset_inspect`), which counts non-manifold edges.

## Verification

- The three views opened: each colour sits on its part (cape, trousers, tube, map, base), with no bleeding across edges.
- `print_check` and Vulcan `asset_inspect {path, target:"fdm-print"}` results written in the report with their numbers.
- The palette and registered 3MF agree. On the sliced multicolour result, `piece.slice_report.colour_check` confirms the intended slots and RGB in model extrusion with an empty `differences` list. A missing comparison or a colour defect goes back to the station for correction.
