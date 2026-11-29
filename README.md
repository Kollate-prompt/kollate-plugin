# Kollate for Claude Code

Captures your Claude Code conversations into your organisation's Kollate workspace, so the
work your team does with Claude stops evaporating when a session ends.

## Install

One command. Put your own Kollate address at the end — it is the address you sign in at, and it
is shown on the Connect page inside Kollate.

```bash
curl -fsSL https://raw.githubusercontent.com/Kollate-prompt/kollate-plugin/main/install.sh | bash -s -- https://your-kollate-address
```

Then **quit Claude Code completely and open it again** — plugins load at startup, so a session
that is already running will not see this one. Finally, inside Claude Code:

```
/kollate:connect
```

Your browser opens the Kollate sign-in you already use. Approve, and this machine is
connected. **You are never shown a key, never paste one, and never edit a file.**

<details>
<summary>Doing it by hand instead</summary>

```bash
claude plugin marketplace add Kollate-prompt/kollate-plugin
claude plugin install kollate
```

Then set **Kollate URL** from `/plugin` → configure `kollate`. (Newer builds accept
`--config endpoint=https://your-kollate-address` on the install line; older ones reject it,
which is why the script writes the setting directly.)

Claude Code will mention that one userConfig option is still unset. That is the setup key, which
only machines with no browser need — ignore it unless you are on one.
</details>

### The Claude desktop app

The same install works. Two things to know:

- **Quit and reopen the app itself** after installing — not the window. Plugins load at startup,
  and until you do, `/kollate:connect` will not appear when you type it.
- **Cloud sessions are not captured.** If the session shows a cloud icon and asks you to pick a
  repository, it is running on Anthropic's infrastructure rather than on your machine, and
  nothing on your machine can see it. Local sessions capture normally.

## What gets captured

From the moment you connect, and never before it:

- your turns and Claude's replies, as text, in order
- nothing else - no thinking blocks, no tool output, no attachments, no file contents

Conversations from before you connected are ignored entirely. Connecting does not reach
backwards through your history.

## Where it goes

To the Kollate workspace you signed in to, attributed to you. Your organisation's admins can
read your captured conversations - that is what "organisational memory" means, and it is
worth knowing rather than discovering.

## Add a conversation to a Brain

Starting with plugin 0.4.92:

| Action | Claude Code | Codex |
|---|---|---|
| Add to a Brain | `/kollate:brain` | `$kollate:brain` |
| Exclude from a Brain | `/kollate:no-brain` | `$kollate:no-brain` |

Run the command in the conversation you want to organize. Open the returned link and sign in
if needed. Choose the workspace if the conversation was saved in more than one, then select
an existing Brain or enter a name and choose **Create and add**. A new Brain is private to you
until you share it. Excluding uses the same picker and keeps the conversation out of the chosen
Brain even when its automatic rules match.

These commands require an already saved conversation. They do not start recording or backfill
history, and generating the link does not change membership. The link is generated offline;
the signed-in picker needs a connection. If the host cannot identify the current conversation,
use the saved conversation's Brains menu in Kollate.

After updating the plugin, restart Claude Code or Codex to discover the new commands.

## Turning it off

Disconnect the machine from **Connect** in Kollate. It stops being accepted immediately, on
its very next turn. Or remove the plugin:

```bash
claude plugin uninstall kollate
```

## Requirements

- Python 3 and `curl`, both of which macOS and Linux already have
- Claude Code

## How it behaves

- **It never slows your session.** The hook hands off and exits in well under 50 ms; delivery
  happens behind you.
- **It never loses a turn.** If Kollate cannot be reached, nothing is marked as delivered, and
  the next turn sends it again. Delivering the same turn twice stores it once.
- **It fails silently.** A capture plugin that interrupts your work to complain about a network
  problem is worse than one that quietly catches up later.

## Where your credential lives

In Claude Code's plugin data directory, readable only by you (`0600`), and it survives plugin
updates. It is never passed as a command-line argument, where any other user on the machine
could read it out of the process list.

## Tests

```bash
./tests/run-all.sh            # everything that needs no database
./tests/run-all.sh out.log    # and keep the log
```

| Suite | What it proves |
|---|---|
| `endpoint_resolution.sh` | The workspace address resolves in the right order, including on a surface with no settings screen |
| `claude_capture.sh` | Claude Code: parsing, delivery, watermark, and the things that must never be captured |
| `codex_capture.sh` | Codex: the same, plus its own record shape, its scaffolding, and the frozen hook command string |
| `live_transcripts.sh` | The real hook over this machine's own newest transcript from each tool |
| `hook_budget.sh` | The hook stays off the keystroke path, and its work survives being cut off |

`capture_flow.sh` is not in that runner: it needs a local Supabase and `psql`, so it cannot be the
thing anybody runs to check a change quickly. Run it separately when the server contract changes.

## Codex

Codex will not run a hook until somebody approves it, and says nothing when it skips one. After
installing, start Codex, run `/hooks`, and trust Kollate's. `$kollate:status` says whether the hooks
have ever actually run.

**The hook command strings must never change casually.** Codex pins hook trust to a hash of each
hook definition: a version bump keeps the trust, an edited command revokes it everywhere at once,
silently — no prompt, no error, and no `hook:` line at all. `codex_capture.sh` freezes them for
that reason. Changing one is a release note plus a `/hooks` re-approval for every installed
machine.

**One hook file, one command per event, the same bytes on every system.** Codex has no per-OS
field (`command_windows` and a per-OS object in the manifest were both tested on Windows 11 and
silently ignored, 2026-09-11); it runs a hook command through a shell on macOS and Linux but not
on Windows, so an `A || B` interpreter probe never executes there; and it re-syncs the marketplace
from git whenever the repository changes, so a per-OS file chosen by an installer was reverted by
the next push (13.09). The command is therefore `hooks/kollate-hook.cmd` — a file Windows runs as a
batch script and everything else runs through its `#!/bin/sh` line — which finds `kollate.py`
beside itself and hands over to `py -3` or `python3`. No Failed line, nothing to repoint, and the
plugin-screen route and the installers install the identical thing.

**Codex sandboxes a skill's command; it does not sandbox a hook.** Capture is unaffected —
hooks run with full access, which is how delivery works at all. The commands are another
matter: Codex's default mode ("Auto") lets a command write only inside the project and gives
it no network, and everything Kollate changes lives in `~/.kollate`. The installer therefore
adds that one directory to `sandbox_workspace_write.writable_roots` in `~/.codex/config.toml`
(merging into whatever is already there, keeping a `.kollate-backup` beside it), which is what
makes `$kollate:pause`, `resume`, `stop` and `record` work from inside a session. `connect`,
`update` and `backfill` need the network as well, so under Codex they say so and print the
command to run in a terminal instead. Nothing here ever reports success for a change that did
not reach disk.
