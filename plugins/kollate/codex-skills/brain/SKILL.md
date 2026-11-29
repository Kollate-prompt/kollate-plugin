---
name: brain
description: Add this conversation to a Brain
---
When the user requests this action, run `the script` with `brain --source codex`.
The script reads the current session from CODEX_THREAD_ID or CODEX_SESSION_ID.
It works offline and does not require permission to use the network or open a browser.

Present the URL printed by the script as a clickable Markdown link. The user selects an existing Brain or creates a new one with Create and add
in the signed-in picker. Do not claim the conversation was added or excluded
just because a link was generated. This command does not start capture or upload history.
Never guess the session ID or select the newest transcript. If the script cannot identify
this conversation, report its message. Do not run record, resume, connect, or backfill.

**Where the script is.** This file is `<plugin>/codex-skills/brain/SKILL.md`; the script is `<plugin>/hooks/kollate.py`, two folders up. Take the absolute path you loaded this file from and build the script path from it. Do not use `${CLAUDE_PLUGIN_ROOT}` - Codex does not set it, and a command with it in fails with "can't open file '/hooks/kollate.py'". If you do not know where this file came from, the plugin is the newest folder under `~/.codex/plugins/cache/kollate/kollate/` (`%USERPROFILE%\.codex\plugins\cache\kollate\kollate\` on Windows).

**Run it.** Never use `python3` or a bare `python` - on Windows `python3` is a do-nothing Microsoft Store stub and the user often has no Python on PATH. Use Codex's bundled Python by full path. Windows: `& "$env:USERPROFILE\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" "<plugin>\hooks\kollate.py" brain --source codex` (if that file is absent, use the newest `*\dependencies\python\python.exe` under `%USERPROFILE%\.cache\codex-runtimes\`). macOS/Linux: `python3 "<plugin>/hooks/kollate.py" brain --source codex`. If the script says it needs a terminal, it prints a ready-to-paste command whose Python is already an absolute path - show that line to the user exactly.

