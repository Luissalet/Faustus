---
name: android-emulator-qa
description: Exercise a real Android application through the visible emulator using fresh element readbacks, bounded actions and a measured return state. Use when testing Android, an emulador Android, ADB or a mobile user journey while preserving the user's data.
version: 1.0.25
category: testing
tags: [android, emulator, adb, mobile, qa, restoration]
status: published
source: imported
---

## When to Use

Run short journeys through native Android MCP or authorized ADB. Use accessibility text for labels and navigation, and inspect pixels for visual polish.

## Procedure

1. Agree on one outcome and owner. Claim the device for the exact task before input. Project, actor, space and resources must match. Report a rejected binding to its owner even if a separate device lock succeeds. Use the exact identity and parameters. Keep work scoped to the task. Start an independent native chat after the prior turn ends, preserving history and using the revision-checked actor binding.

2. Discover Android MCP tools once and load only those needed. Use the injected global skill even when project-local skills_list is empty. Keep the running emulator visible if requested, including inside Android Studio.

   Check the execution host. A model on a Spark can plan or review while Windows runs ADB. Resolve the serial on the emulator host or its connected Android tool. If neither is reachable, send acceptance checks to the device owner through the task thread and request the receipt in step 9.

3. Match the MCP device ID to its ADB serial. Use the absolute SDK executable and explicit serial. Verify boot and package version.

   For update, storage and foreground probes, read [Installation and foreground](references/device-readback.md#installation-and-foreground). Confirm the expected foreground before coordinate input and after installation, app switches or dialogs.

4. Record the baseline tab, game, save, language, filters and counters. Use observed values to verify restoration.

5. Use advertised tools and fresh references; labelled View nodes can be actionable tabs. After navigation or any layout change, get a new element listing before choosing the next control. A reference is scoped to that observation. A click followed by an element listing can be a sequential batch when the batch schema supports it; choose the next target only after inspecting that readback. Do not queue multiple navigations using references from one old tree. Record the action and the visible result. A dispatch acknowledgement may precede rendering: use a bounded fresh observation for a pending transition before repeating a mutation. For mobile_batch_commands, use listElementsAtEnd=false and an explicit mobile_list_elements_on_screen with format=text; automatic full JSON trees can exhaust the model context. Read the exact query and results after typing and after IME submit, which can autocorrect names. If only hiding the visible keyboard, use Back. Refresh before tapping uncovered results. Add `--expect-ime hidden` to the foreground guard before tapping where the keyboard covered a result.

   For duplicate targets, field text, focus, keyboard and obscured controls, read [Target and field readbacks](references/device-readback.md#target-and-field-readbacks).

6. Keep a small action budget, normally twelve inputs for a smoke journey. If an action leaves the state unchanged, inspect focus, keyboard, a modal or scroll position before trying again. Two unsuccessful attempts at the same outcome end blind retries. Use an observed text field, a small scroll in its actual container or documented Back when appropriate. If the route remains blocked, report the last confirmed state and stop inputs. Do not reset storage or change unrelated preferences as a shortcut.

   For service readbacks, capture fallback and keyboard dismissal, read [Service recovery and keyboard dismissal](references/device-readback.md#service-recovery-and-keyboard-dismissal).

7. Read the actual result, including uncertainty and source labels. In a game guide, a method labelled as a reference from another edition is not a confirmed local method. Record the selected edition and the displayed qualifier with the condition. For resized images, convert image coordinates to device pixels using the reported dimensions. Distinguish textual readback, saved images and inspected pixels. The mobile server permits its working directory and host temporary directory; a project temp folder may not qualify. Relative output paths belong to that server, not necessarily the chat workspace. Verify the real file before citing it.

8. Before declaring success, get a fresh compact listing after the last navigation. Repeat `--require-label` with `--list` to require the intended screen/modal title, requested condition and source note in one hierarchy when all fit in the observed rectangle. Use `--wait-tree-ms` during a transition. The result includes the matched nodes and any missing labels. Capture this state and inspect its actual pixels; file creation alone proves no content. If pixels are unavailable to the model, mark text-only and checkpoint for visual review. Return via observed controls, close the modal or keyboard, and confirm the destination, game, save, filters and counters from a fresh read. State any intended difference from baseline. Never edit saved data or settings to manufacture restoration.

9. After the final readback, release ownership and post one receipt with the execution host, serial, installed version and SHA if verified, route, observed condition, inputs, restored baseline and failures. Finish when the receipt meets the acceptance checks. Keep a failure receipt for follow-up. A model answer without device observations is a plan.

## Pitfalls

A connected server is not proof that the project exposes it. A project workspace must lie inside its configured root; a UI-only task can use that root without editing repository files, whereas code changes require a properly configured isolated worktree. Keep registration, binding and workspace failures separate from emulator failures. Do not reconnect a healthy device to fix a coordinator error. Do not claim physical ARM64 testing from an x86 emulator, successful tapping as visual verification, or build availability as installation proof.

## Generated Images and Sharing

Distinguish app preview, generated image, Android share sheet and recipient delivery. An export button or code proves no PNG. Inspect the attached-image thumbnail for the full composition, including groups outside the preview's scroll viewport; it does not certify original dimensions, bytes or every label.

Use a named disposable QA fixture. A blank template omits selections; answers preserve their marks. Cancel the share sheet for a prepare-without-sending test, confirm the busy state clears, remove only the fixture and verify the return state. Selecting a recipient is a separate action.

If retrieval is blocked, preserve its reason and report the unverified layer. Do not evade the restriction through another surface, protocol or capture method. Android generation does not certify a web download.

## Verification

A useful receipt has before/after observations, a mapped device identity, a confirmed package/build, current references for every input, and the requested visible result. A second independent readback must confirm the return state. Compare action count, failed tools, inference rounds and elapsed time with the prior run when improving efficiency; fewer UI clicks alone do not prove the whole workflow got faster. Leave unresolved failures explicitly open.
