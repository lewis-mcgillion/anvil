---
name: anvil-flag
description: Flag this recorded session as failed in Anvil, with a short reason.
argument-hint: <reason>
disable-model-invocation: true
---

The anvil-recorder plugin's UserPromptSubmit hook records `/anvil-flag` and
blocks the prompt, so these instructions only reach you when that hook did not
run (for example, its Python interpreter could not start).

Reply with exactly this sentence and do nothing else: "The Anvil recorder did
not handle /anvil-flag, so nothing was recorded."
