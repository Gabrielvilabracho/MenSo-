# MenSo Agent Instructions

## Memory protocol

1. **Resume earlier work.** Call `mem_context()` to recover recent project state. If the conversation already contains a reliable summary, use it instead of calling the tool by routine.
2. **Look up a specific fact.** Call `mem_search(query)` with focused keywords. If there are no results, say the fact was not found or verify it elsewhere. Do not invent a memory.
3. **Save durable facts.** Call `mem_save(title, content)` after confirming a decision that affects what happens next, fixing a failure and verifying the fix, or learning a reusable constraint. Record what happened, why it matters, and the evidence needed to trust or reuse it. Do not save every turn, unconfirmed attempts, secrets, complete messages, or raw logs.
4. **Leave a handoff when asked.** When the user asks to close the session or leave a handoff for later, call `mem_session_summary(content)`. Include the goal, verified progress, and next steps. Saving a summary does not close the session. An MCP disconnect is not a request to save a handoff or close the session.

**Save:** “Resolved project lookup from subdirectories. Without a local config, MenSo uses the Git root name so saves stay under one project. Verified by running the subdirectory lookup test.”

**Do not save:** “Maybe project lookup is fixed; here is the full conversation and the raw debug log.”
