---
name: verified-blocks
description: Split a multi-step change into small blocks, each with a precondition checked before touching anything and a postcondition proved after, stopping at the first block whose postcondition fails, and close with a report of what each block proved (commands, tests, the screen looked at). Use when a change touches several files, a running service or the interface and "it should work" is not enough.
version: 1.0.0
category: engineering
tags: [verification, planning, preconditions, postconditions, tests, blocks, report]
status: published
source: imported
---

## When to Use

A change with more than one step where a later step depends on an earlier one: a feature across server and interface, a migration, a refactor that moves code, a fix in a running app. Skip it for a one-line edit whose test already covers it.

## Procedure

1. **Plan the blocks.** Write a short numbered list. Each block is one change that can be checked on its own (a function and its test, a route, a screen, a data step). For each block write three lines:
   - **Pre:** what must already be true before you start (the file has the function you will call, the service answers, the test suite is green, the data has the column). It must be something you can check with a command or a read, not a belief.
   - **Do:** the change, in one sentence.
   - **Post:** the observable fact that proves the block worked (this test passes, this route returns this shape, this button shows this text, this row exists), and the exact command or look that shows it.
2. **Check Pre before each block.** Run the check. If it fails, stop and fix the plan (a missing dependency is a new block before this one), not the check.
3. **Do the block, then prove Post.** Run the exact check you wrote. Read the output; do not infer it from the code you wrote. For interface blocks, open the page (headless browser) and look at the element, in light and dark if the change is visual.
4. **Stop at the first failing Post.** Do not start the next block on top of an unproved one. Fix, re-run the same Post, then continue. If a later block breaks an earlier Post, the earlier block is not done: re-run its check.
5. **Keep the evidence out of the repository.** Commands, outputs and screenshots go in the report, never as files committed with the change.
6. **Report by block.** For each block: Pre (checked how), what changed (files), Post (the command and the relevant line of its output, or what the screen showed). Then the full test run of the area touched and anything not proved, said plainly.

## Pitfalls

- A Post that cannot fail ("the code is there") proves nothing; name an output that would be different if the block were wrong.
- Blocks that are too big hide which step broke. If a Post needs more than one command to prove, the block is two blocks.
- Do not weaken a Post to make it pass. If the requirement was wrong, say so and change the plan with the person.
- A green unit test is not a running service: when the change is served (an API, a page), one Post must hit the running thing.

## Verification

Before saying the task is done: every block has a Post with its real output, the last full test run of the area is green, and the report lists anything that could not be proved and why.
