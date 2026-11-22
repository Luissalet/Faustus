# Automatic workspace checkpoints

Before the first write, edit, patch, mutating command or writing delegation of a turn, Faustus tries to save the workspace in its shadow Git repository. Studio shows that attempt in the turn's checks. A successful checkpoint still supports file diffs and restoring the turn.

The automatic attempt shares a three-second budget across the workspace lock, filesystem scans and Git commands. If it runs out of time or exceeds the size limit, the turn continues with an explicit notice in the activity and chat history. The turn has no restore point of its own. Earlier checkpoints remain available. For a small task in a large project, a [narrower workspace](CLI-WORKSPACE-SCOPE.md) can make an automatic snapshot practical.

An automatic attempt preserves existing history when the shadow repository is already above its configured cap. Explicit checkpoint operations keep the existing size and retention behaviour.
