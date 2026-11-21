---
name: studio-figure-print-and-slice
description: Turn a posed character and its base into a closed printable figure at a stated size with Phidias, colour it with Nikias, inspect it with Vulcan and slice it through Hoard Hub, checking model extrusion and layers. Use when a production order asks for a printable figure or diorama and its file checked in a slicer.
version: 1.1.0
category: engineering
tags: [studio, figure, print, phidias, nikias, vulcan, slicer, stl, 3mf, gcode, figura, peana, laminado, impresion-3d, cierre]
apps: [phidias, nikias, vulcan]
accepts: [posed-figure-mesh, closed-print-mesh, coloured-3mf]
produces: [closed-print-mesh, coloured-3mf, mesh-validation]
status: published
source: imported
---

## When to Use

The figure station, one of the three siblings from the editable model. For mesh measurement and revision comparison in general see `print-ready-3d-model`.

- **Receives:** a posed model with flat colours per part (GLB) where the figure already stands on its base: boots on the step, cape anchored to the torso, the prop held by both hands; plus the brief with the size and details to keep.
- **Delivers:** a closed STL at size, a painted 3MF and ordered palette for multicolour printing (or a standard one-colour 3MF), Vulcan's inspection, and a registered G-code with its log, deposition check and three layer images.

## Procedure

1. **Pose for print** (in Blender, headless): join what must touch, thicken what is thinner than the nozzle allows, keep the detail to keep (the cut corner) as geometry, not texture. Export the posed GLB with colours.
2. **Close in Phidias.** `hub_start_app {app:"phidias"}` if down; calls via `hub_call_app {app:"phidias", ...}`. `project_create {source:<posed GLB>, name}`; `project_set {project_id, size_mm:160, ground:false, min_edge_mm:0.85, max_faces:400000}`; `sculpt_start {project_id}`, poll `job_status`; `close_start {project_id}`, poll `job_status`; `result_export {project_id, result:"closed", format:"stl", folder}`. About a minute on the CPU.
3. **Colour** with `studio-nikias-print-color`, using the same posed GLB as the reference. For multiple filaments, request Nikias `result_export {project_id, formats:["orca","color"], variants:false, folder}` and use the registered piece for the returned ` OrcaSlicer.3mf` file. For a one-colour order, use the standard `color` 3MF with a single palette entry and a matching filament preset. If the input is still unregistered, use `hub_agora_piece_add` (`kind:"coloured-3mf"`, same order and closed mesh lineage).
4. **Inspect in Vulcan.** `hub_call_app {app:"vulcan", tool:"asset_inspect", arguments:{path, target:"fdm-print", lang:"es"}}` on the STL and on the colour 3MF: non-manifold edges, dimensions, wall thickness.
5. **Slice through the Hub.** Resolve each machine, process and filament preset's `inherits` chain and save the flattened JSONs with the order. Pass absolute paths and list the filaments in the exported palette's slot order, with matching RGB values. Call `hub_print_slice {agent, space_id, piece_id, task_id, machine, process, filaments, expected_filaments}`. Use the registered 3MF's `piece_id`, the slicing job's `task_id` from the same order, and the intended number of filaments (one for a one-colour print). Leave `arrange` enabled for a model without verified bed placement, such as a standard one-colour export. Without MCP, use `hub.cmd tool hub_print_slice` with a JSON arguments file and the intended Hub profile.
6. **Read the result.** Keep the G-code, receipt and slicer log. For multicolour, require `piece.slice_report.colour_check` with no `differences`. Compare its expected and actual slot/RGB values and each slot's `model_filament_mm` under `measures.filaments`. Purge, tower and support do not prove colour was deposited on the figure. A difference automatically records a defect on the G-code piece. Return it for correction with the affected slots, expected and deposited colours, and source revision. Keep the undo tokens in returned order for `hub_agora_order_undo`.
7. **Look at the layers.** Open or render the G-code layers near the bottom, the prop and the top. Check contacts, supports and where the model receives each required colour.

## Pitfalls

- Colour transferred onto a mesh closed by a different tool shifts; keep one lineage from pose to colour.
- A standard multicolour 3MF can look right in the viewer and slice to a single filament. Use the painted `orca` file for multicolour. A correct filament count alone cannot detect two swapped profiles.
- Vulcan does not sample wall thickness above 250,000 triangles; decimate a copy for that check or say it is unmeasured.
- The closing can fill a cut corner or merge fingers into the prop; compare against the posed model.

## Verification

- STL size equals the brief; Vulcan reports 0 non-manifold edges on the STL (write the count on the 3MF too).
- Slicer exit code 0, a G-code file, layer count and filament changes in the receipt, three layer images opened, and support or geometry warnings recorded.
- For a multicolour print, the deposition comparison covers each intended slot and reports no colour differences. For a one-colour print, confirm that the single intended filament deposits on the model.
- Views of the coloured result opened; the detail to keep is visible in the mesh.
- Report whether a physical print was made. Send the checked piece to the person's decision page if the order calls for it.
