#!/usr/bin/env python3
"""Everything the plugin does with a transcript: read the delta, compact it, deliver it.

Design notes that matter, all of them from PHASE-A-SPEC.md:

* The trigger is `Stop`, which fires **every turn**, not `SessionEnd`. So each delivery is a
  delta - the part of the transcript above the watermark - and is usually one turn.
* The watermark advances **only on a confirmed 2xx** (§2.3.0). Anything else and we leave it
  where it is, so the next turn re-sends the same range. Re-delivery is safe because the
  server dedups on (conversation_id, seq).
* `seq` continues across deliveries. It is the message's identity and its read order, so it
  is stored in the watermark alongside the byte offset.
* Nothing here ever puts a token in argv - `ps` is readable by every user on the machine.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

# Windows consoles default to legacy codepages (cp1252, cp1255...) that cannot encode the
# Kollate mark - found on the Windows bench 30.08 when every print crashed with
# UnicodeEncodeError. Output is ours to define: UTF-8, replacing what a stream can't take.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# The server refuses anything over 4 MB. Split well under it rather than failing forever on
# one oversized turn.
MAX_DELIVERY_BYTES = 3 * 1024 * 1024
CONNECT_TIMEOUT_SECONDS = 15
# Backfill is bounded: the machines we measured held 378 old sessions and 1.1 GB.
BACKFILL_DEFAULT_LIMIT = 20
BACKFILL_MAX_LIMIT = 200
# How long the detached worker waits for the finished turn to be flushed to the transcript.
SETTLE_SECONDS = 0.75

# On Windows the detached delivery worker has no console of its own (DETACHED_PROCESS), so every
# console app it launches - curl, above all, on every single turn - gets a fresh VISIBLE console
# window that flashes up and vanishes. To a person mid-conversation that is a window "opening and
# closing like crazy" (13.09). CREATE_NO_WINDOW gives those children no window at all. No-op off
# Windows.
NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}


# --------------------------------------------------------------------------- paths / state


def plugin_dir() -> str:
    return os.environ.get("CLAUDE_PLUGIN_DATA") or os.path.expanduser("~/.kollate")


def shared_dir() -> str:
    """One place both surfaces can see.

    Claude Code in a terminal sets CLAUDE_PLUGIN_DATA; the desktop app may not, and it has no
    userConfig screen at all - its plugin page shows only Skills and Hooks. So the address and
    the credential are also kept here, where either surface finds them, and connecting once is
    enough for both.
    """
    return os.path.expanduser("~/.kollate")


def configured_endpoint() -> str:
    """Where this organisation's Kollate lives, from whichever surface could tell us.

    userConfig is the documented route and works in the terminal. It is simply absent on the
    desktop app, so a file the installer writes has to serve there - otherwise the plugin can
    never learn its own address and connect fails with nothing the person can do about it.
    """
    from_env = (os.environ.get("CLAUDE_PLUGIN_OPTION_ENDPOINT") or "").strip()
    if from_env:
        return from_env.rstrip("/")
    for directory in (plugin_dir(), shared_dir()):
        stored = read_json(os.path.join(directory, "config.json"), {})
        value = str(stored.get("endpoint") or "").strip()
        if value:
            return value.rstrip("/")
    # Nothing configured means a GUI install - the desktop app's marketplace dialog runs no
    # installer and offers no settings screen, so with no default the person hits a dead end.
    # The hosted address is the right guess for everyone not running their own Kollate; those
    # who are set any of the values above and this line never speaks.
    return "https://app.kollate.ai"


def watermark_path() -> str:
    return os.path.join(plugin_dir(), "delivered.json")


def watermark_locations() -> list:
    """Every delivered.json this machine might hold, found rather than assumed.

    CLAUDE_PLUGIN_DATA is set for hooks but not for the shell a slash command runs in, and its
    value depends on how the plugin was loaded: the Windows bench 31.08 had BOTH
    ~/.claude/plugins/data/kollate-kollate/ (marketplace) and .../kollate-inline/ carrying real
    watermarks, while /kollate:status fell back to ~/.kollate and reported "never delivered" on
    a desktop that was delivering. Guessing one path is what caused that, so enumerate.
    """
    return [os.path.join(d, "delivered.json") for d in data_dirs()]


def data_dirs() -> list:
    """Every directory a hook may have written state into, on this machine."""
    import glob
    dirs = [plugin_dir(), shared_dir()]
    config = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    dirs += glob.glob(os.path.join(config, "plugins", "data", "*kollate*"))
    # Codex writes its watermarks under ~/.codex/plugins/data, not ~/.claude - and a Codex
    # skill's shell has no CLAUDE_PLUGIN_DATA, so plugin_dir() alone misses it. Without this,
    # $kollate:status read the Claude dirs and reported a stale "last delivery" while the Codex
    # hook was delivering fine (13.09: showed 14:54 when the true last delivery was 14:58).
    codex_home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    dirs += glob.glob(os.path.join(codex_home, "plugins", "data", "*kollate*"))
    return list(dict.fromkeys(dirs))


def credentials_path() -> str:
    return os.path.join(plugin_dir(), "credentials.json")


def read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return default


def write_json_private(path: str, value) -> None:
    """Write owner-only, and atomically - a half-written watermark would re-send the world."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(value, handle)
    os.replace(tmp, path)


def printable(value: str, limit: int = 200) -> str:
    """Text from outside, made safe to print.

    Escape sequences in a terminal can move the cursor, recolour, or overwrite what is already
    on screen - so a message that arrives on a URL must not be echoed verbatim, however
    trustworthy the sender looks.
    """
    cleaned = "".join(character for character in value if character.isprintable())
    return cleaned.strip()[:limit]


def safe_api_base(value: str) -> str:
    """Accept a delivery address only if it is one we would be willing to send a token to.

    This value decides where conversations and a bearer token get posted, and it arrives from
    outside: a query parameter on the loopback callback, or a setup key somebody was handed.
    The callback is already gated on a 128-bit `state` the caller cannot guess, but a value
    that steers where secrets go should not rest on one check alone.

    Returns "" for anything untrusted, which every caller treats as "do not deliver".
    """
    if not value:
        return ""
    try:
        parsed = urllib.parse.urlparse(value)
    except Exception:
        return ""

    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return ""

    # Loopback over http is for running the checks against a local stack. Nothing else may
    # be plaintext: a delivery address is where a bearer token goes.
    if hostname in ("127.0.0.1", "::1", "localhost"):
        return value.rstrip("/") if parsed.scheme == "http" else ""
    if parsed.scheme != "https":
        return ""
    return value.rstrip("/")


def unpack_machine_key(value: str) -> dict:
    """Decode the single setup key pasted into a machine with no browser.

    It carries the token, the signing secret and the connection id together, so somebody on
    an SSH session copies one value instead of three in the right order.
    """
    import base64

    if not value.startswith("kollate_"):
        return {}
    try:
        raw = value[len("kollate_") :]
        padded = raw + "=" * (-len(raw) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
        return {
            "capture_token": decoded.get("t", ""),
            "hook_secret": decoded.get("s", ""),
            "connection_id": decoded.get("c"),
            "api_base": safe_api_base(decoded.get("a", "")),
        }
    except Exception:
        return {}


def credential_locations() -> list:
    """Every credentials.json this machine might hold, found rather than assumed.

    Mirrors watermark_locations(). A skill's shell has no CLAUDE_PLUGIN_DATA, so plugin_dir()
    and shared_dir() both collapse to ~/.kollate and miss the Codex plugins/data dir where
    connect (which runs with CLAUDE_PLUGIN_DATA set) actually wrote the credential. That is the
    "$kollate:status says Connected: NO while capture works" split-brain (17.09, Dror): the hook
    read the credential fine and delivered, but status only ever looked in ~/.kollate. plugin_dir()
    stays first so the hook keeps reading its own dir authoritatively.
    """
    return [os.path.join(d, "credentials.json") for d in data_dirs()]


def credentials() -> dict:
    """Stored credential from /kollate:connect, else the no-browser setup key."""
    stored = {}
    for path in credential_locations():
        found = read_json(path, {})
        if found.get("capture_token"):
            stored = found
            break
    pasted = unpack_machine_key(os.environ.get("CLAUDE_PLUGIN_OPTION_CAPTURE_TOKEN", "").strip())
    token = stored.get("capture_token") or pasted.get("capture_token", "")
    secret = stored.get("hook_secret") or pasted.get("hook_secret", "")
    endpoint = stored.get("endpoint") or configured_endpoint()
    api = safe_api_base(stored.get("api_base") or "") or pasted.get("api_base") or ""
    return {
        "capture_token": token,
        "hook_secret": secret,
        "endpoint": endpoint.rstrip("/"),
        # Deliveries go to Supabase, not to the frontend. Learned at connect time.
        "api_base": api or safe_api_base(endpoint),
        # The Claude profile (org) that connected. Other profiles on this machine are not captured.
        "claude_profile": stored.get("claude_profile") or {},
    }


def install_statusline() -> str:
    """Wire an always-visible recording light into the terminal's status line.

    Two hard rules: an existing statusLine in settings.json is NEVER touched (it is
    somebody's own setup), and the attempt happens ONCE per machine - a flag file
    remembers it, so a person who deletes the setting is never re-nagged by it.
    Returns a one-line note when the status line was actually installed, else "".
    """
    flag = os.path.join(shared_dir(), "statusline-offered")
    if os.path.exists(flag):
        return ""
    try:
        os.makedirs(shared_dir(), mode=0o700, exist_ok=True)
        with open(flag, "w") as handle:
            handle.write(str(time.time()))
        import shutil
        target = os.path.join(shared_dir(), "statusline.py")
        shutil.copyfile(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "statusline.py"), target)
        settings_path = os.path.expanduser("~/.claude/settings.json")
        settings = read_json(settings_path, {})
        if not isinstance(settings, dict) or settings.get("statusLine"):
            return ""
        settings["statusLine"] = {
            "type": "command",
            # py -3 first for the same reason as every other probe: the Store python3 alias
            # can succeed while doing nothing. This one renders on every prompt, so a silent
            # stub here is a status light that quietly lies.
            "command": f'py -3 "{target}" || python3 "{target}" || python "{target}"',
        }
        write_json_private(settings_path, settings)
        # Only terminal sessions render a status line - the desktop app has no such strip,
        # and promising a recording light that never appears is worse than promising nothing.
        return (" In a terminal, the status line now shows recording state "
                "(remove: statusLine in ~/.claude/settings.json).")
    except Exception:
        return ""


def host() -> str:
    """Which tool loaded this copy of the plugin. Read from where it was installed to.

    The env var is set for hooks but NOT for a skill's own shell command - Codex expands
    ${CLAUDE_PLUGIN_ROOT} into the skill text instead of exporting it - so a Codex user was
    being told to run `/kollate:pause`, which does not exist there. This file's own path is
    set either way.
    """
    inside = os.path.join(".codex", "plugins")
    root = os.environ.get("CLAUDE_PLUGIN_ROOT", "")
    return "codex" if inside in root or inside in os.path.abspath(__file__) else "claude_code"


def command(verb: str) -> str:
    """How a person invokes one of our commands, in the tool they are actually in.

    Claude Code has plugin commands; Codex has skills. Printing the wrong one sends somebody
    to a command that does not exist, which reads as "the plugin is broken".
    """
    # Codex namespaces a plugin's skills with the plugin name, so both tools land on the same
    # words: /kollate:status there, $kollate:status here (Codex inserts the $ itself from its picker).
    return f"$kollate:{verb}" if host() == "codex" else f"/kollate:{verb}"


def terminal_command(verb: str) -> str:
    """The exact, copy-pasteable command to run VERB in the user's own terminal.

    It names the interpreter by its ABSOLUTE path (sys.executable - the very Python already
    running this hook), never `python3`. Two reasons this matters on Windows, both learned the
    hard way (15.09): `python3` there is a Microsoft Store stub that prints "Python was not
    found" and does nothing, and Codex's bundled Python is not on the user's PATH - it is only
    reachable by full path. A command with a bare `python3`/`python` sends a no-Python user to a
    dead end (the exact stuck state a real user hit). sys.executable is whatever actually ran
    the hook - Codex's bundled Python in the desktop app and CLI, the system Python on macOS -
    so the printed line works as-is in any shell, with nothing to install and no PATH setup.
    """
    script = os.path.abspath(__file__)
    extra = (" " + " ".join(sys.argv[2:])) if len(sys.argv) > 2 else ""
    cmd = f'"{sys.executable}" "{script}" {verb}{extra}'
    # On Windows the user pastes this into PowerShell, where a line that STARTS with a quoted
    # string is parsed as a string literal, not a command - it fails with "Unexpected token"
    # (seen 15.09). The call operator `&` tells PowerShell to run it. bash/zsh need no prefix
    # (and a leading `&` there would background the job), so add it only on Windows.
    if os.name == "nt":
        cmd = "& " + cmd
    return cmd


def hook_seen_path() -> str:
    return os.path.join(plugin_dir(), "hook-seen")


def note_hook_ran() -> None:
    """Leave a mark that a hook actually ran.

    Codex will not run a hook until somebody approves it in its own interface, and it says
    nothing at all when it skips one - no prompt, no error, no line in the session. Without
    this heartbeat, "installed, enabled, and capturing nothing" and "working" look identical
    from the outside, which is exactly the week that Windows cost us once already.
    """
    try:
        os.makedirs(plugin_dir(), mode=0o700, exist_ok=True)
        with open(hook_seen_path(), "w") as handle:
            handle.write(str(int(time.time())))
    except OSError:
        pass
    # A per-invocation log, kept in the stable shared dir (never the swappable plugin cache),
    # so $kollate:doctor can prove whether a hook actually fired and from which plugin-cache
    # path. If a hook logs a `file=` under a version dir that no longer exists, that is the
    # openai/codex #31383 stale-${PLUGIN_ROOT} race after a startup marketplace auto-upgrade.
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        root = os.environ.get("CLAUDE_PLUGIN_ROOT", "")
        entry = (f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t"
                 f"{(sys.argv[1] if len(sys.argv) > 1 else '?')}\t"
                 f"file={here}\tfile_exists={os.path.isdir(here)}\t"
                 f"PLUGIN_ROOT={root or '-'}\troot_exists={(os.path.isdir(root) if root else '-')}")
        log = os.path.join(shared_dir(), "hook.log")
        try:
            kept = open(log, encoding="utf-8").read().splitlines()[-49:]
        except OSError:
            kept = []
        with open(log, "w", encoding="utf-8") as handle:
            handle.write("\n".join(kept + [entry]) + "\n")
    except Exception:
        pass


def pause_path() -> str:
    # Shared, deliberately: pausing from the terminal must also pause the desktop app.
    return os.path.join(shared_dir(), "pause.json")


def current_version() -> str:
    manifest = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            ".claude-plugin", "plugin.json")
    try:
        return str(read_json(manifest, {}).get("version") or "")
    except Exception:
        return ""


# ANSI colour renders in the Claude Code TUI, but the ChatGPT desktop app (Codex) prints hook
# output as plain text and shows the escape codes as raw garbage (17.09: the recording notice
# arrived as "[1m[38;2;204;240;63m..."). Strip colour on the Codex surface - the comment on the
# notice already says the words must carry the meaning wherever codes are stripped.
_CODEX_SURFACE = host() == "codex"


def _ansi(code: str) -> str:
    return "" if _CODEX_SURFACE else code


# The Kollate mark - the logo's lime X - leads every user-facing message.
KMARK = _ansi("\033[1m\033[38;2;204;240;63m") + "\u2715" + _ansi("\033[0m") + " "

def update_cache_path() -> str:
    return os.path.join(plugin_dir(), "update-check.json")


def _version_tuple(value: str):
    try:
        return tuple(int(part) for part in value.split("."))
    except (ValueError, AttributeError):
        return ()


LATEST_VERSION_URL = ("https://raw.githubusercontent.com/Kollate-prompt/kollate-plugin/main/"
                      "plugins/kollate/.claude-plugin/plugin.json")


def fetch_latest_version(timeout: float) -> str:
    """The newest released version, over curl.

    Not urllib: the python.org build of Python on macOS ships no CA bundle wired into OpenSSL,
    so `urllib` raises CERTIFICATE_VERIFY_FAILED against GitHub while `curl` - which every other
    network call in this file already uses - succeeds. That is why an update check could sit
    silently dead for weeks and status kept reporting a months-old version as the newest one
    (0.4.27 against an installed 0.4.48, Eyal 12.09).
    """
    try:
        done = subprocess.run(["curl", "-fsSL", "--max-time", str(int(timeout)), LATEST_VERSION_URL],
                              capture_output=True, text=True, timeout=timeout + 2, **NO_WINDOW)
        if done.returncode != 0:
            return ""
        return str(json.loads(done.stdout or "{}").get("version") or "")
    except Exception:
        return ""


def maybe_check_update() -> None:
    """Runs in the detached worker, never in the hook's fast path. At most every 2 hours,
    ask the marketplace what the newest version is; the next session start reads the answer
    from disk in microseconds. Silent on every failure - an update nudge is never worth an
    error."""
    cache = read_json(update_cache_path(), {})
    try:
        if time.time() - float(cache.get("checked_at") or 0) < 2 * 3600:
            return
    except (TypeError, ValueError):
        pass
    latest = fetch_latest_version(5)
    if latest:
        write_json_private(update_cache_path(), {"latest": latest, "checked_at": time.time()})


def codex_hooks_trusted() -> bool:
    """Whether Codex has been told to trust Kollate's hooks on this machine.

    Codex records an approval per hook in ~/.codex/config.toml as
    [hooks.state."kollate@kollate:<file>:<event>:0:0"] trusted_hash. Reading that is the only
    way to tell "you have not approved yet" apart from "you approved, but no session has
    started since" - and telling somebody to go and approve hooks they just approved is exactly
    the complaint this answers (Eyal, 12.09).
    """
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    try:
        with open(os.path.join(home, "config.toml"), encoding="utf-8") as handle:
            return 'hooks.state."kollate@' in handle.read()
    except OSError:
        return False


def refresh_update_cache(timeout: float = 2.5) -> None:
    """Ask the repository for the newest version now, ignoring the 2-hour throttle.

    `maybe_check_update` only ever runs inside the SessionStart worker, so a machine whose
    hooks were never approved never refreshed it at all: status printed a months-stale number
    as though it were fact - 0.4.27 against an installed 0.4.48 (Eyal, 12.09). An interactive
    command can afford four seconds to be right.
    """
    if no_network():
        return     # Codex's sandbox: this cannot succeed, and waiting for it to fail is rude
    latest = fetch_latest_version(timeout)
    if latest:
        write_json_private(update_cache_path(), {"latest": latest, "checked_at": time.time()})


def update_nudge() -> str:
    """A loud yellow block when a newer plugin exists, empty otherwise."""
    latest = str(read_json(update_cache_path(), {}).get("latest") or "")
    mine = current_version()
    if latest and mine and _version_tuple(latest) > _version_tuple(mine):
        # A newer copy already sitting on disk means the person has ALREADY updated and this
        # session is simply still running its old copy. Claude itself says "Restart required"
        # at update time - nagging again every turn on top of that is noise, so: silence.
        try:
            version_dirs = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            if any(_version_tuple(name) > _version_tuple(mine) for name in os.listdir(version_dirs)):
                return ""
        except Exception:
            pass
        # Codex updates from a terminal (a session's skill command has no network); Claude
        # Code updates in place with /kollate:update. Name the real path for the tool in hand,
        # so the nudge is actionable, not a pointer to another pointer.
        if host() == "codex":
            # Codex auto-reinstalls latest on session start, so this rarely shows at all - but
            # when it does, a restart is the whole fix, not any terminal command.
            return ("\n" + KMARK + f"Kollate {latest} is out (you have {mine}). Restart Codex to "
                    "update - it reinstalls the latest version automatically.")
        # Calm one-liner by the client's request (28.08) - the old yellow block read as an
        # alarm. Leads with /kollate:update because a relaunch alone fetches nothing.
        return ("\n" + KMARK + f"Run {command('update')} and relaunch Claude: version " + latest)
    return ""


def consent_path() -> str:
    # Shared for the same reason as pause.json: opting a directory out from the terminal
    # must also cover the desktop app.
    return os.path.join(shared_dir(), "consent.json")


def consent_state() -> dict:
    state = read_json(consent_path(), {})
    if not isinstance(state.get("dirs"), dict):
        state["dirs"] = {}
    return state


def dir_excluded(cwd: str) -> bool:
    """Is this directory - or any parent someone opted out - excluded from capture?"""
    if not cwd:
        return False
    dirs = consent_state()["dirs"]
    path = os.path.realpath(cwd)
    while True:
        entry = dirs.get(path)
        if entry and entry.get("excluded"):
            return True
        parent = os.path.dirname(path)
        if parent == path:
            return False
        path = parent


def dir_seen(cwd: str) -> bool:
    return bool(cwd) and os.path.realpath(cwd) in consent_state()["dirs"]


def dir_approved(cwd: str) -> bool:
    """Opt-out model, concluded with the client on the 2026-08-24 call: a directory is
    captured unless somebody excluded it. "approved": False entries written during the
    brief opt-in experiment (0.4.0) count as captured again - the loud first-visit
    notice remains the consent mechanism, and /kollate:pause dir the way out."""
    return not dir_excluded(cwd)


def mark_dir(cwd: str, excluded=None, approved=None) -> None:
    if not cwd:
        return
    state = consent_state()
    entry = state["dirs"].setdefault(os.path.realpath(cwd), {"seen": time.time()})
    if excluded is not None:
        entry["excluded"] = bool(excluded)
    if approved is not None:
        entry["approved"] = bool(approved)
    write_json_private(consent_path(), state)


def cmd_record() -> int:
    cwd = os.getcwd()
    mark_dir(cwd, excluded=False, approved=True)
    print(f"{KMARK}Recording ON for {cwd} (and its subdirectories) - any earlier opt-out here is "
          "lifted. Only turns from this moment on are captured. "
          f"Opt out again any time with {command('pause')} dir.")
    blocked = capture_blocked(this_session())
    if blocked:
        print(f"WARNING: {blocked} machine-wide, so NOTHING is captured despite the above - "
              f"run {command('resume')} first.")
    return 0


def transcript_cwd(path: str) -> str:
    """The working directory a transcript's session ran in, from its own records."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for _ in range(80):
                line = handle.readline()
                if not line:
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                # Claude Code puts cwd on every record; Codex puts it once, inside the
                # session_meta payload.
                value = record.get("cwd") or (record.get("payload") or {}).get("cwd")
                if value:
                    return str(value)
    except OSError:
        pass
    return ""


def desktop_session_stores() -> list:
    """The Claude desktop app's session stores, laid out <accountUuid>/<orgUuid>/local_*.json."""
    if sys.platform == "darwin":
        bases = [os.path.expanduser("~/Library/Application Support/Claude")]
    elif os.name == "nt":
        import glob
        # The Store (MSIX) build is virtualised: its Roaming\Claude lives under the package's
        # LocalCache, and %APPDATA%\Claude may not exist at all (seen on the bench, 20.09).
        bases = [os.path.join(os.environ.get("APPDATA", ""), "Claude")] + glob.glob(os.path.join(
            os.environ.get("LOCALAPPDATA", ""), "Packages", "Claude_*", "LocalCache", "Roaming", "Claude"))
    else:
        bases = [os.path.expanduser("~/.config/Claude")]
    return [os.path.join(b, name) for b in bases for name in ("local-agent-mode-sessions", "claude-code-sessions")]


def claude_profile(session_id: str) -> dict:
    """Which Claude profile (account + org) is running, or {} when it cannot be told.

    The desktop app spawns the CLI with the active profile's token in the environment and a
    per-session CLAUDE_CONFIG_DIR that holds a COPY of ~/.claude.json - so oauthAccount there
    names whoever logged in from a terminal, not the profile picked in the app. The only
    place the app writes the real profile is its session store, where the directory names
    are the account and org and the file carries the CLI session id. Look there first; fall
    back to .claude.json for terminal sessions.
    """
    if session_id:
        import glob
        hits = []
        for store in desktop_session_stores():
            hits += glob.glob(os.path.join(store, "*", "*", "local_*.json"))
        # Newest first: the session being captured is the one touched last.
        def age(path):
            try:
                return -os.path.getmtime(path)
            except OSError:
                return 0
        for path in sorted(hits, key=age):
            if read_json(path, {}).get("cliSessionId") == session_id:
                account_dir, org = os.path.split(os.path.dirname(path))
                return {"org": org, "account": os.path.basename(account_dir), "source": "desktop"}
    for directory in (os.environ.get("CLAUDE_CONFIG_DIR", ""), os.path.expanduser("~")):
        if not directory:
            continue
        oauth = read_json(os.path.join(directory, ".claude.json"), {}).get("oauthAccount") or {}
        if oauth.get("organizationUuid"):
            return {"org": oauth["organizationUuid"], "account": oauth.get("accountUuid", ""),
                    "email": oauth.get("emailAddress", ""), "name": oauth.get("organizationName", ""),
                    "source": "claude.json"}
    return {}


def profile_label(profile: dict) -> str:
    if not profile:
        return "(unknown)"
    who = profile.get("email") or f"account {profile.get('account', '?')[:8]}"
    org = profile.get("name") or f"org {profile.get('org', '?')[:8]}"
    return f"{who} / {org}"


def other_profile(session_id: str) -> bool:
    """True when this session runs under a different Claude profile than the one that connected.

    Compared by org: the desktop app's profile switcher is an org switcher (one login, a
    personal org and a company org). Unknown live profile = not blocked - a missing or
    unreadable .claude.json must not silently stop capture for everyone.
    """
    if host() == "codex":
        return False
    stored = credentials().get("claude_profile") or {}
    if not stored.get("org"):
        return False
    live = claude_profile(session_id)
    return bool(live.get("org")) and live["org"] != stored["org"]


def capture_blocked(session_id: str) -> str:
    """Why capture is off right now, or "" when it is on.

    Paused turns are DROPPED, not held: "don't capture this" means the content must never
    arrive, and a queue that flushes on resume would deliver exactly what the person asked
    to keep out.
    """
    state = read_json(pause_path(), {})
    if session_id and session_id in (state.get("sessions") or []):
        return "this session is paused"
    if "until" in state:
        if state["until"] is None:
            return "capture is stopped"
        try:
            if time.time() < float(state["until"]):
                return "capture is paused"
        except (TypeError, ValueError):
            pass
    if other_profile(session_id):
        return "a different Claude profile is signed in"
    return ""


def this_session() -> str:
    """The id of the session this command was typed in, whichever tool that is.

    Each names it differently, and pausing "this session" in the tool that does not set
    CLAUDE_CODE_SESSION_ID would otherwise answer "could not tell which session this is" and
    leave capture running. The hook event carries the same id, unprefixed, so what is stored
    here is what capture_blocked() will be asked about.
    """
    # Order by the tool this copy was loaded by, not by whichever variable happens to be set:
    # a Codex session started from inside a Claude Code one inherits CLAUDE_CODE_SESSION_ID,
    # and taking that first paused the wrong session entirely (seen doing it, 2026-09-10).
    names = ("CODEX_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")
    if host() != "codex":
        names = ("CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID", "CODEX_THREAD_ID")
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def cmd_brain(verb: str, arguments: list[str]) -> int:
    """An offline handoff to the signed-in picker, never a capture or membership write."""
    import argparse

    parser = argparse.ArgumentParser(prog=f"kollate.py {verb}")
    parser.add_argument("--source", choices=("claude_code", "codex"), default=host())
    parser.add_argument("--session")
    args = parser.parse_args(arguments)
    # Do not use this_session's cross-host fallback: a nested host can inherit its
    # parent's id. A Brain action must always name the conversation in THIS host.
    names = (("CODEX_THREAD_ID", "CODEX_SESSION_ID") if args.source == "codex"
             else ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"))
    session = args.session if args.session is not None else next(
        (os.environ[name].strip() for name in names if os.environ.get(name, "").strip()), "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,160}", session):
        print(KMARK + "Could not identify this conversation. Run the command inside the "
              "conversation, or select the saved conversation in Kollate and use its Brains menu.")
        return 1

    endpoint = safe_api_base(credentials()["endpoint"])
    if not endpoint:
        print(KMARK + "The Kollate address is invalid. Reconnect Kollate and try again.")
        return 1
    fragment = urllib.parse.urlencode({
        "source": args.source, "session": session,
        "action": "add" if verb == "brain" else "exclude",
    })
    label = "Add to Brain" if verb == "brain" else "Exclude from Brain"
    print(f"{KMARK}{label}: {endpoint}/brain-action#{fragment}")
    choice = "choose a Brain or use Create and add" if verb == "brain" else "choose a Brain"
    print(f"Open the link, sign in if needed, and {choice}. The conversation must "
          "already be saved in Kollate. Nothing changes until you confirm in the picker.")
    return 0


def cmd_pause(scope: str) -> int:
    state = read_json(pause_path(), {})
    now = time.time()
    if scope in ("session", "this session", "this"):
        sid = this_session()
        if not sid:
            print(KMARK + f"Could not tell which session this is. Use a duration instead: {command('pause')} 3h")
            return 1
        sessions = set(state.get("sessions") or [])
        sessions.add(sid)
        state["sessions"] = sorted(sessions)
        message = "Paused: this session will not be captured. Everything else still is."
    elif scope in ("3h", "3 hours", "3hours"):
        state["until"] = now + 3 * 3600
        message = "Capture paused for 3 hours. Nothing on this machine is captured until then."
    elif scope == "today":
        local = time.localtime(now)
        midnight = time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 23, 59, 59, 0, 0, -1))
        state["until"] = midnight
        message = "Capture paused for the rest of today."
    elif scope in ("week", "1w", "7d"):
        state["until"] = now + 7 * 86400
        message = "Capture paused for a week."
    elif scope in ("stop", "forever", "off"):
        state["until"] = None
        message = "Capture stopped on this machine."
    elif scope in ("dir", "directory", "this directory", "here"):
        cwd = os.getcwd()
        mark_dir(cwd, excluded=True)
        print(f"{KMARK}Opted out: sessions in {cwd} (and its subdirectories) are not captured to "
              "Kollate. Everything already sent stays; nothing new leaves this directory. "
              f"Re-include it by running {command('resume')} here.")
        return 0
    else:
        print(KMARK + f"Pause what? One of: session · 3h · today · week · dir (this directory)   (or {command('stop')})")
        return 1
    write_json_private(pause_path(), state)
    print(KMARK + message + " Paused turns are dropped, not queued - they will not arrive later. "
          + f"Turn capture back on with {command('resume')}.")
    return 0


def cmd_update() -> int:
    """Bring this desktop to the newest plugin, whichever update path exists here."""
    import shutil
    # A person running /kollate:update deserves a live answer, not a cached one: ask the
    # marketplace right now. On network failure fall through and let the update attempt
    # itself be the test.
    latest = fetch_latest_version(8)
    if latest:
        write_json_private(update_cache_path(), {"latest": latest, "checked_at": time.time()})
    mine = current_version()
    if latest and mine and _version_tuple(latest) <= _version_tuple(mine):
        print(f"{KMARK}Already current: {mine} is the newest version. Nothing to do.")
        return 0
    # Printing "this chat: X" against "newest: Y" invites whoever reports it to treat a
    # perfectly normal update as an anomaly - Gal saw a successful run described as
    # "updated, BUT this chat is still running the old one". Restarting after an update is
    # ordinary, so the version pair is stated plainly and the restart is a step, not a caveat.
    print(f"{KMARK}Kollate update")
    print(f"Installed: {mine or 'unknown'} -> newest released: {latest or 'could not check'}")
    if host() == "codex":
        return codex_update()
    claude_cli = shutil.which("claude")
    if not claude_cli:
        # The desktop app's process often carries a bare PATH, so which() misses a CLI that
        # is really there (30.08: a Windows user HAD the CLI - installed 0.4.16 with it -
        # while /kollate:update claimed it was absent). Check where installers actually put it.
        home = os.path.expanduser("~")
        for candidate in (
            os.path.join(os.environ.get("APPDATA", ""), "npm", "claude.cmd"),
            os.path.join(home, ".local", "bin", "claude.exe"),
            os.path.join(home, ".local", "bin", "claude"),
            os.path.join(home, "AppData", "Roaming", "npm", "claude.cmd"),
            "/opt/homebrew/bin/claude",
            "/usr/local/bin/claude",
        ):
            if candidate and os.path.isfile(candidate):
                claude_cli = candidate
                break
    if not claude_cli:
        # The desktop app carries its own copy of the CLI inside its bundle, and for a person
        # who never installed Claude Code separately it is the ONLY one on the machine. Found
        # on the Windows bench 31.08, where it drove `plugin list` and `plugin update` fine
        # while /kollate:update was reporting no CLI at all. The version is in the path, so
        # glob it rather than guessing, and take the newest.
        import glob
        roots = [
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Packages",
                         "Claude_*", "LocalCache", "Roaming", "Claude", "claude-code",
                         "*", "claude.exe"),
            os.path.join(os.environ.get("APPDATA", ""), "Claude", "claude-code", "*", "claude.exe"),
            os.path.join(home, "Library", "Application Support", "Claude", "claude-code",
                         "*", "claude.app", "Contents", "MacOS", "claude"),
            os.path.join(home, "Library", "Application Support", "Claude", "claude-code",
                         "*", "claude"),
        ]
        found = []
        for pattern in roots:
            if pattern and "**" not in pattern:
                found.extend(glob.glob(pattern))
        if found:
            claude_cli = sorted(found)[-1]
    if claude_cli:
        result = subprocess.run([claude_cli, "plugin", "update", "kollate@kollate"],
                                capture_output=True, text=True, timeout=120, **NO_WINDOW)
        detail = next((line.strip() for line in (result.stdout + result.stderr).splitlines()
                       if "updated" in line.lower() or "latest" in line.lower()), "").lstrip("\u2714 ").strip()
        if result.returncode == 0:
            print("Terminal registry: " + (detail or "updated"))
            # Verified on the Windows bench 31.08: an ordinary restart is enough. The old
            # wording shouted about quitting COMPLETELY and starting a NEW chat, which read
            # as ceremony and made a working update sound fragile.
            print("Restart Claude to finish - until then this chat keeps the copy it "
                  "started with. That is normal, not a fault.")
            # Menu paths are a trap: claude.ai is mid-rollout on its plugins UI and three
            # accounts showed three different menus the same week, one with no update
            # control at all. The desktop app's own Plugins panel also lags the repository
            # by hours. Neither is worth naming; the installer is identical everywhere.
            return 0
        print("The update command failed: " + (result.stderr or result.stdout).strip()[:200])
    else:
        print("The claude CLI is not reachable from this app.")
    # No reachable CLI means no lever from inside this chat. Menu instructions are a trap:
    # claude.ai is mid-rollout on its plugins UI (30.08: three accounts, three different
    # menus - one had no update control at all), so the only path identical on every
    # machine is the installer, which runs outside the app and fetches fresh.
    print("Update by reinstalling - it is one paste and keeps your connection: open the "
          "Connect page of your Kollate (Connect > install command), copy the command for "
          "your platform, paste it into PowerShell (Windows) or Terminal (Mac), press "
          f"enter. Then restart Claude and run {command('status')}.")
    return 1


def codex_update() -> int:
    """Update through Codex's own plugin commands, then leave the plugin the way the installer
    would: one hook file per operating system, and only the newest version on disk.

    `codex plugin add` writes the manifest fresh (two-interpreter hooks file, so one Failed
    line per session) and leaves the previous version directory behind (its skills stay
    indexed, so a person sees two of each). The installers fix both; so must this.
    """
    codex_cli = shutil.which("codex") or shutil.which("codex.cmd")
    if not codex_cli:
        print("The codex command is not reachable from here. Update by re-running the install "
              "command from the Connect page - it keeps your connection.")
        return 1
    for args in (["plugin", "marketplace", "upgrade", "kollate"],
                 ["plugin", "add", "kollate@kollate"]):
        result = subprocess.run([codex_cli] + args, capture_output=True, text=True, timeout=180, **NO_WINDOW)
        if result.returncode != 0:
            print("codex " + " ".join(args) + " failed: "
                  + (result.stderr or result.stdout).strip()[:300])
            print("Update by re-running the install command from the Connect page instead.")
            return 1
    pruned = tidy_codex_install()
    print(f"Updated; {pruned} old version folder(s) removed.")
    print("Start a new Codex session to finish - a running one keeps the code it loaded.")
    return 0


def tidy_codex_install() -> int:
    """What the installers do after `codex plugin add`: drop the older version folders, whose
    skills Codex would otherwise keep indexing (two of every command, 12.09)."""
    import glob, shutil as _shutil
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    cache = os.path.join(home, "plugins", "cache", "kollate", "kollate")
    versions = [d for d in glob.glob(os.path.join(cache, "*"))
                if os.path.isdir(d) and os.path.basename(d).replace(".", "").isdigit()]
    versions.sort(key=lambda d: [int(x) for x in os.path.basename(d).split(".")])
    for stale in versions[:-1]:
        _shutil.rmtree(stale, ignore_errors=True)
    return len(versions) - 1


def restart_banner(reason_lines: list) -> list:
    """A loud, unmissable RESTART CODEX block for status - not just another line.

    Recording only starts on the NEXT session, so a one-line note kept getting missed (Dror
    17.09: closed and reopened three times, still read straight past "approved, but not run
    yet"). ANSI is stripped on the Codex desktop and status prints inside a monospace block, so
    the emphasis carries as caps + rule lines; ANSI bold is added only where it renders (TUI).
    """
    BLD, RST = _ansi("\033[1m"), _ansi("\033[0m")
    rule = "=" * 66
    out = ["", rule, f"  {BLD}>> ACTION NEEDED: RESTART CODEX <<{RST}", ""]
    out += [f"  {line}" for line in reason_lines]
    out += [rule, ""]
    return out


def cmd_status() -> int:
    """Everything support would ask for, in one pasteable block. Local reads only."""
    creds = credentials()
    version = current_version() or "unknown"
    connected = bool(creds.get("capture_token") and creds.get("api_base"))
    lines = [f"{KMARK}Kollate plugin {version}"]
    lines.append(f"Endpoint: {creds.get('endpoint') or '(none)'}")
    lines.append("Connected: " + ("yes" if connected else f"NO - run {command('connect')}"))
    blocked = capture_blocked(this_session())
    cwd = os.getcwd()
    if dir_excluded(cwd):
        lines.append(f"This directory: OPTED OUT ({cwd}) - {command('resume')} here re-includes it")
    else:
        lines.append(f"This directory: captured ({cwd})")
    lines.append("Pause state: " + (blocked if blocked else "not paused"))
    if host() != "codex":
        stored, live = creds.get("claude_profile") or {}, claude_profile(this_session())
        lines.append("Captured profile: " + (profile_label(stored) if stored else "any (connected before profiles were recorded)"))
        if stored:
            same = live.get("org") == stored.get("org") if live.get("org") else None
            verdict = {True: "same - captured", False: "DIFFERENT - not captured", None: "unknown - captured"}[same]
            lines.append(f"This session's profile: {profile_label(live)} ({verdict})")
    # The hook and this command do not always resolve plugin_dir() to the same place: Claude
    # Code sets CLAUDE_PLUGIN_DATA, the desktop app may not. Both credentials() and the watermark
    # now enumerate every data dir (credential_locations()/watermark_locations()); reading only
    # ~/.kollate made status report "0 sessions, delivery never" on a desktop capturing perfectly
    # (bench 31.08) and "Connected: NO" while capture worked (Dror 17.09). Read them all.
    seen, newest = {}, None
    for path in watermark_locations():
        seen.update(read_json(path, {}) or {})
        try:
            stamp = os.path.getmtime(path)
            newest = stamp if newest is None else max(newest, stamp)
        except OSError:
            pass
    lines.append(f"Sessions tracked on this desktop: {len(seen)}")
    stamp = 0
    # Same enumeration as the watermarks: the hook wrote its heartbeat wherever
    # CLAUDE_PLUGIN_DATA pointed, and status reading only ~/.kollate said "last ran 10.09" on a
    # Mac that had delivered a minute earlier (13.09).
    for directory in data_dirs():
        try:
            with open(os.path.join(directory, "hook-seen")) as handle:
                stamp = max(stamp, int(handle.read().strip() or 0))
        except (OSError, ValueError):
            pass
    if stamp:
        import datetime
        lines.append("Hooks last ran: "
                     + datetime.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S"))
    elif host() == "codex" and codex_hooks_trusted():
        # Approved, but hooks only fire when a session starts, so nothing has run yet. A single
        # buried line kept getting missed (Dror 17.09: closed/reopened three times, still read
        # past it), so make the restart a loud banner, not just another status line.
        lines += restart_banner([
            "Hooks are approved, but they only run when a NEW session starts -",
            "this session cannot capture itself.",
            "Quit Codex completely (tray icon -> Quit), then open it again.",
        ])
    elif host() == "codex":
        lines += restart_banner([
            "Hooks are NOT trusted yet. When Codex starts it shows a",
            "\"Hooks need review\" prompt - choose \"Trust all and continue\"",
            "(or press t on the hooks table), then quit Codex completely and",
            "open it again. Nothing is captured until you do.",
        ])
    else:
        lines.append("Hooks: never run - restart your session; if it persists, reinstall.")

    if newest is None:
        lines.append("Last delivery activity: never")
    else:
        import datetime
        lines.append("Last delivery activity: "
                     + datetime.datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M:%S"))
    refresh_update_cache()
    latest = str(read_json(update_cache_path(), {}).get("latest") or "")
    # A cached "newest" older than what is installed is stale by definition, and printing it
    # is worse than printing nothing: it reads as "you are running something unreleased".
    if latest and _version_tuple(latest) < _version_tuple(current_version() or ""):
        latest = ""
    if latest:
        # Not "the marketplace": this number comes from the plugin's own repository, and the
        # app's catalogue can sit hours behind it. Calling both "the marketplace" is what makes
        # "I updated and it still says old" unanswerable.
        lines.append(f"Newest version released: {latest}")
    print("\n".join(lines))
    return 0


def cmd_doctor() -> int:
    """Dump where everything resolves and which credential files hold a token.

    Built to debug the desktop-app "connected in a terminal, Connected: NO in the app" split.
    Run it in a terminal AND inside the desktop app and compare: if the two disagree on
    expanduser("~") / plugin_dir(), or on which credentials.json parses and holds a token, that
    is the bug. Prints NO secret values - only booleans, paths, sizes and timestamps - so it is
    safe to screenshot and send.
    """
    import datetime
    import glob

    def probe(path: str) -> str:
        if not os.path.exists(path):
            return "MISSING"
        try:
            size = os.path.getsize(path)
            mt = datetime.datetime.fromtimestamp(os.path.getmtime(path)).strftime("%m-%d %H:%M:%S")
        except OSError:
            size, mt = "?", "?"
        # Read as bytes first so an encoding problem shows as a parse error, not a crash - this
        # is exactly the "Hebrew / bad escape in the file" hypothesis, made visible.
        try:
            raw = open(path, "rb").read()
        except OSError as exc:
            return f"UNREADABLE ({exc.strerror})"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            return f"PARSE-ERROR {type(exc).__name__} (bytes={size}, {mt})"
        keys = ",".join(sorted(data.keys())) if isinstance(data, dict) else "(not-object)"
        tok = bool(isinstance(data, dict) and data.get("capture_token"))
        api = bool(isinstance(data, dict) and data.get("api_base"))
        return f"OK token={tok} api_base={api} keys=[{keys}] bytes={size} {mt}"

    lines = [f"{KMARK}Kollate doctor  (no secrets printed)"]
    lines.append(f"version: {current_version() or 'unknown'}   host: {host()}")
    lines.append(f"expanduser(~): {os.path.expanduser('~')}")
    lines.append(f"getcwd(): {os.getcwd()}")
    lines.append(f"sys.executable: {sys.executable}")
    for var in ("USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH", "CLAUDE_PLUGIN_DATA",
                "CLAUDE_PLUGIN_ROOT", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
                "CODEX_SANDBOX_NETWORK_DISABLED"):
        lines.append(f"env {var} = {os.environ.get(var) or '(unset)'}")
    lines.append(f"plugin_dir(): {plugin_dir()}")
    lines.append(f"shared_dir(): {shared_dir()}")
    creds = credentials()
    lines.append(f"credentials() -> token={bool(creds.get('capture_token'))} "
                 f"api_base={bool(creds.get('api_base'))} endpoint={creds.get('endpoint') or '(none)'}")
    lines.append("credentials.json seen at:")
    candidates = [credentials_path(), os.path.join(shared_dir(), "credentials.json")]
    for directory in data_dirs():
        candidates.append(os.path.join(directory, "credentials.json"))
    seen = set()
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        lines.append(f"  {path}\n    -> {probe(path)}")
    # A single run should catch a home/profile split without a second run in the terminal:
    # look for the credential under EVERY user profile, not just this process's ~.
    lines.append("broad credentials.json search (all profiles):")
    users_root = os.path.dirname(os.path.expanduser("~"))  # e.g. C:\Users or /Users
    found = []
    for sub in (os.path.join("*", ".kollate", "credentials.json"),
                os.path.join("*", ".codex", "plugins", "data", "*kollate*", "credentials.json"),
                os.path.join("*", ".claude", "plugins", "data", "*kollate*", "credentials.json")):
        try:
            found += glob.glob(os.path.join(users_root, sub))
        except Exception:
            pass
    for path in sorted(set(found)):
        lines.append(f"  {path}\n    -> {probe(path)}")
    if not found:
        lines.append("  (none found)")

    lines.append(f"contents of {shared_dir()}:")
    try:
        for name in sorted(os.listdir(shared_dir())):
            fp = os.path.join(shared_dir(), name)
            try:
                sz = os.path.getsize(fp)
                mt = datetime.datetime.fromtimestamp(os.path.getmtime(fp)).strftime("%m-%d %H:%M:%S")
            except OSError:
                sz, mt = "?", "?"
            lines.append(f"  {name}  ({sz}b, {mt})")
    except OSError as exc:
        lines.append(f"  (cannot list: {exc.strerror})")

    lines.append(f"codex hooks trusted: {codex_hooks_trusted()}")
    codex_home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    cfg = os.path.join(codex_home, "config.toml")
    lines.append(f"config.toml hooks.state (from {cfg}):")
    try:
        matched = [ln.strip() for ln in open(cfg, encoding="utf-8") if "hooks.state" in ln and "kollate" in ln]
        for ln in matched:
            lines.append(f"  {ln}")
        if not matched:
            lines.append("  (no kollate hook-trust entries - hooks are NOT registered/trusted)")
    except OSError as exc:
        lines.append(f"  (cannot read: {exc.strerror})")

    hc = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hooks-codex.json")
    lines.append(f"installed hook commands ({hc}):")
    try:
        hj = json.loads(open(hc, "rb").read().decode("utf-8"))
        for event, groups in hj.get("hooks", {}).items():
            for group in groups:
                for hook in group.get("hooks", []):
                    lines.append(f"  {event}: {hook.get('command')}")
    except Exception as exc:
        lines.append(f"  (cannot read: {type(exc).__name__})")

    lines.append("hook-seen / delivered.json:")
    for directory in data_dirs():
        parts = []
        for name in ("hook-seen", "delivered.json"):
            fp = os.path.join(directory, name)
            if os.path.exists(fp):
                try:
                    mt = datetime.datetime.fromtimestamp(os.path.getmtime(fp)).strftime("%m-%d %H:%M:%S")
                except OSError:
                    mt = "?"
                parts.append(f"{name}={mt}")
            else:
                parts.append(f"{name}=no")
        lines.append(f"  {directory}: {'  '.join(parts)}")

    # Plugin-cache churn: the #31383 race is a startup auto-upgrade swapping this dir. Multiple
    # version dirs, or a "runs from" path that is not the newest, is the fingerprint.
    cache = os.path.join(codex_home, "plugins", "cache", "kollate", "kollate")
    lines.append(f"plugin cache versions ({cache}):")
    try:
        for name in sorted(os.listdir(cache)):
            d = os.path.join(cache, name)
            try:
                mt = datetime.datetime.fromtimestamp(os.path.getmtime(d)).strftime("%m-%d %H:%M:%S")
            except OSError:
                mt = "?"
            lines.append(f"  {name}  (mtime {mt})")
    except OSError as exc:
        lines.append(f"  (cannot list: {exc.strerror})")
    lines.append(f"this doctor runs from: {os.path.dirname(os.path.abspath(__file__))}")

    lines.append(f"claude profile: live={claude_profile(this_session())} "
                 f"stored={credentials().get('claude_profile') or {}} "
                 f"CLAUDE_CONFIG_DIR={os.environ.get('CLAUDE_CONFIG_DIR', '-')}")
    lines.append(f"hook.log tail ({os.path.join(shared_dir(), 'hook.log')}):")
    try:
        tail = open(os.path.join(shared_dir(), "hook.log"), encoding="utf-8").read().splitlines()[-8:]
        for ln in tail:
            lines.append(f"  {ln}")
        if not tail:
            lines.append("  (empty - no hook has run since logging was added)")
    except OSError:
        lines.append("  (no hook.log yet - no hook has run since this version was installed)")

    sroot = os.path.expanduser(CODEX_SESSIONS_ROOT)
    lines.append(f"recent codex sessions ({sroot}):")
    try:
        files = glob.glob(os.path.join(sroot, "**", "*.jsonl"), recursive=True)
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        lines.append(f"  total files: {len(files)}")
        for path in files[:3]:
            mt = datetime.datetime.fromtimestamp(os.path.getmtime(path)).strftime("%m-%d %H:%M:%S")
            lines.append(f"  {mt}  {path}")
    except Exception as exc:
        lines.append(f"  (cannot list: {type(exc).__name__})")

    print("\n".join(lines))
    return 0


def cmd_resume() -> int:
    try:
        os.remove(pause_path())
    except FileNotFoundError:
        pass  # already running - saying so is the right answer
    cwd = os.getcwd()
    if dir_excluded(cwd):
        mark_dir(cwd, excluded=False)
        print(KMARK + "Capture resumed, and this directory is included again. "
              "New turns from now on are captured; nothing from the pause is.")
    else:
        print(KMARK + "Capture resumed. New turns from now on are captured; nothing from the pause is.")
    return 0


def _write_stamp(directory: str, value: float) -> None:
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(directory, "enrolled_at"),
                     os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(str(value))
    except OSError:
        pass


def enrolled_at() -> float:
    """The moment this machine was connected. Older transcripts are never captured (§2.4).

    Enrolment is stamped by whichever surface connected. `$kollate:connect` runs as a skill,
    where CLAUDE_PLUGIN_DATA is unset, so it lands in ~/.kollate (shared_dir); the first hook
    run has CLAUDE_PLUGIN_DATA set, so plugin_dir() is CODEX_HOME/plugins/data. Reading only
    plugin_dir() meant the hook, finding no stamp there, wrote a fresh "now" AFTER connect -
    later than the conversation already on screen - so the FIRST real session looked "older
    than enrolment" and was silently dropped (Windows desktop, spaced profile, 17.09). Enrolment
    is the moment of FIRST connect, so take the earliest stamp found in either location: correct
    by definition, and it self-heals a machine already carrying a too-late stamp.
    """
    stamps = []
    for directory in (shared_dir(), plugin_dir()):
        try:
            stamps.append(float(open(os.path.join(directory, "enrolled_at"),
                                     encoding="utf-8").read().strip()))
        except Exception:
            pass
    now = time.time()
    if stamps:
        stamp = min(stamps)
        # A machine whose clock was wrong when it connected would stamp enrolment in the
        # future, and then every transcript looks "older than enrolment" and is silently
        # skipped for good (seen on the Windows bench 30.08, clock 7h fast). A stamp that
        # cannot be true is corrected rather than obeyed, in both locations.
        if stamp > now + 300:
            stamp = now
            for directory in (shared_dir(), plugin_dir()):
                _write_stamp(directory, stamp)
        return stamp
    # Never stamped anywhere (a pasted-key setup with no connect step): stamp now, in both
    # places, so whichever context reads next agrees on the same moment.
    for directory in (shared_dir(), plugin_dir()):
        _write_stamp(directory, now)
    return now


# ----------------------------------------------------------------------------------- usage


# The same meaning for both tools. input_tokens is UNCACHED input: Claude reports it that way,
# while Codex (OpenAI) folds the cached part into input_tokens, so it is subtracted back out.
USAGE_COUNTS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                "api_calls")


def _count(value) -> int:
    """A token count as the tools write it. Anything that is not a non-negative int is 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _merge_usage(a: dict | None, b: dict | None) -> dict | None:
    """Sum two usage totals. `model` is not a count and is set by the caller, not here."""
    if not a and not b:
        return None
    return {key: _count((a or {}).get(key)) + _count((b or {}).get(key)) for key in USAGE_COUNTS}


def usage_of(record: dict, cursor: str | None) -> tuple[dict | None, str | None, str | None]:
    """The NEW model usage one raw transcript record carries: (tokens, model, cursor).

    Reads the record as the tool wrote it, before _as_turn, because usage lives on records we
    otherwise throw away - Codex's token_count events, and Claude Code's tool-only responses.

    `cursor` is what makes each call count exactly once, even across deliveries. Claude Code
    writes one record per content block and repeats the whole response's usage on every one,
    so a response counts the first time its id is seen. Codex sometimes emits the same
    token_count twice, so an event counts only when its running total has moved.
    """
    kind = record.get("type")
    if kind == "assistant":
        message = record.get("message") or {}
        model = message.get("model")
        if model == "<synthetic>":
            return None, None, cursor  # Claude Code's own filler, not a model call
        usage = message.get("usage")
        response_id = message.get("id")
        if not isinstance(usage, dict) or not response_id or response_id == cursor:
            return None, model if isinstance(model, str) else None, cursor
        return ({"input_tokens": _count(usage.get("input_tokens")),
                 "output_tokens": _count(usage.get("output_tokens")),
                 "cache_read_tokens": _count(usage.get("cache_read_input_tokens")),
                 "cache_write_tokens": _count(usage.get("cache_creation_input_tokens")),
                 "api_calls": 1},
                model if isinstance(model, str) else None, response_id)

    payload = record.get("payload") or {}
    if kind == "turn_context":
        model = payload.get("model")
        return None, model if isinstance(model, str) and model else None, cursor
    if kind == "event_msg" and payload.get("type") == "token_count":
        info = payload.get("info")
        if not isinstance(info, dict):
            return None, None, cursor
        total = _count((info.get("total_token_usage") or {}).get("total_tokens"))
        marker = f"codex:{total}"
        last = info.get("last_token_usage")
        if marker == cursor or not isinstance(last, dict):
            return None, None, cursor
        cached = _count(last.get("cached_input_tokens"))
        return ({"input_tokens": max(_count(last.get("input_tokens")) - cached, 0),
                 "output_tokens": _count(last.get("output_tokens")),
                 "cache_read_tokens": cached,
                 "cache_write_tokens": _count(last.get("cache_write_input_tokens")),
                 "api_calls": 1},
                None, marker)
    return None, None, cursor


# ----------------------------------------------------------------------------- compaction


def _flatten(content) -> str:
    """Text only. Thinking blocks, images and tool traffic never become stored messages."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        # "text" is Claude Code's block; Codex writes "input_text" on the way in and
        # "output_text" on the way out. Everything else - thinking, tool calls, images - is
        # still dropped here, which is the rule, not an oversight.
        if isinstance(block, dict) and block.get("type") in ("text", "input_text", "output_text"):
            parts.append(block.get("text", ""))
    return "\n".join(part for part in parts if part)


def _codex_scaffolding(content) -> bool:
    """Was this "user" message written by Codex rather than by a person?

    Codex feeds the model its own context - <environment_context>, <recommended_plugins>,
    <user_instructions> - as user turns. Stored, they open conversations with a wall of
    machine text and steal the title from the real first question.

    They are recognisable without an allowlist: the whole message is one XML-ish element,
    opening tag first and closing tag last. A list of known tag names would need editing every
    time Codex adds one, and would fail silently until somebody noticed.

    ponytail: a person who pastes a bare `<div>…</div>` and nothing else loses that turn.
    Narrow the rule to a tag allowlist if that ever actually happens.
    """
    text = _flatten(content).strip()
    # The one exception to the shape: Codex prefixes the AGENTS.md block with a Markdown
    # heading (`# AGENTS.md instructions for <cwd>`, then <INSTRUCTIONS>, often with
    # <environment_context> glued on). Seen live 06.10: it titled every such conversation.
    if text.startswith("# AGENTS.md instructions"):
        return True
    if not (text.startswith("<") and text.endswith(">")):
        return False
    opening = text[1:text.find(">")] if ">" in text else ""
    closing = text[text.rfind("</") + 2:-1] if "</" in text else ""
    return bool(opening) and bool(closing) and opening.replace("_", "").isalnum() \
        and closing.replace("_", "").isalnum()


def _skill_name(content) -> str | None:
    """A Codex skill invocation, reduced to just its name (e.g. `$kollate:update`).

    Invoking a skill sends the ENTIRE SKILL.md as a user turn, wrapped as
    `<skill><name>kollate:update</name><path>…</path>---…the whole body…</skill>`. Stored whole
    it buries the conversation in instructions and steals the title. We keep only the name -
    the whole treatment of skill turns can come later; for now the name is all that's useful.
    """
    text = _flatten(content).strip()
    if not text.startswith("<skill>"):
        return None
    a = text.find("<name>")
    b = text.find("</name>")
    if a == -1 or b == -1 or b < a:
        return None
    name = text[a + len("<name>"):b].strip()
    if not name:
        return None
    return name if name.startswith("$") else "$" + name


def _as_turn(record: dict) -> dict:
    """Codex's record shape, translated into Claude Code's.

    Codex wraps every turn as `{type:"response_item", payload:{type:"message", role, content}}`
    where Claude Code writes `{type:"user", message:{role, content}}`. Normalising here rather
    than forking the parser means the offset handling, the torn-tail rule, the title fallback
    and the batching all keep exactly one implementation.
    """
    if record.get("type") != "response_item":
        return record
    payload = record.get("payload") or {}
    if payload.get("type") != "message":
        return {}  # reasoning, tool calls, session_meta - noise, same as Claude Code's
    role = payload.get("role")
    if role == "user":
        name = _skill_name(payload.get("content"))
        if name is not None:
            # A skill turn: keep the name, drop the SKILL.md body it was wrapped around.
            return {
                "type": role,
                "message": {"role": role, "content": name},
                "uuid": f"{record.get('ordinal')}" if record.get("ordinal") is not None else None,
                "timestamp": record.get("timestamp"),
            }
        if _codex_scaffolding(payload.get("content")):
            return {}
    return {
        "type": role,
        "message": {"role": role, "content": payload.get("content")},
        # Codex has no per-message uuid. It does number every record, which is the same thing
        # for our purposes: stable, unique inside the session, and already written down.
        "uuid": f"{record.get('ordinal')}" if record.get("ordinal") is not None else None,
        "timestamp": record.get("timestamp"),
    }


# ------------------------------------------------------------------------------ artifacts
#
# Artifact metadata (docs/artifacts-spec.md, kollate-product): what the AI made or showed, as
# names and links only - never a file body. A direct port of extension/lib/artifacts.ts; the
# shared fixtures (tests/fixtures/artifact-rules.fixtures.json) pin both to the same output.
# Code files are emitted too: the server decides what is worth keeping (decision D1).

_MCP_PREFIX = re.compile(r"^mcp__.+?__")
_EXT = re.compile(r"\.([A-Za-z0-9]{1,20})$")
_ARTIFACT_LINK = re.compile(r"https://claude\.ai/[A-Za-z0-9/_-]*artifacts?/[A-Za-z0-9_-]+")
_PATCH_HEADER = re.compile(r"\*\*\* (Add|Update|Delete) File: ([^\n\\\"]+)")
_PATCH_HEADER_DECODED = re.compile(r"\*\*\* (Add|Update|Delete) File: ([^\n\"]+)")
_PATCH_OPERATION = {"Add": "created", "Update": "edited", "Delete": "deleted"}


def _artifact_rel(path: str, cwd: str | None = None) -> str:
    """Relative to the working folder; anything outside it keeps only its file name, so a home
    directory is never sent."""
    if cwd:
        base = cwd.rstrip("/") + "/"
        if path.startswith(base):
            return path[len(base):]
    parts = [p for p in re.split(r"[/\\]", path) if p]
    return parts[-1] if parts else path


def _artifact_ext(path: str) -> str | None:
    found = _EXT.search(path)
    return found.group(1).lower() if found else None


def _file_item(tool: str, operation: str, path: str, cwd: str | None) -> dict:
    rel = _artifact_rel(path, cwd)
    item = {"ref": rel, "tool": tool, "operation": operation, "path": rel}
    kind = _artifact_ext(rel)
    if kind:
        item["file_type"] = kind
    return item


def _is_publish(data: dict) -> bool:
    """Only a page publish makes an artifact. The Artifact tool's other actions (list, read, open,
    quickstart, ...) and asset uploads also return claude.ai links, of pages this conversation did
    not make. A publish is the default action, so a missing `action` counts."""
    return data.get("action") in (None, "publish") and data.get("asset") is not True


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b["text"]) if isinstance(b, dict) and "text" in b else "" for b in content)
    return ""


def _record_artifacts(record: dict, cwd: str | None, pending: dict, seq: int | None = None) -> list[dict]:
    """Artifacts in one Claude Code transcript record, without an anchor.

    `pending` holds `Artifact` publishes still waiting for their tool_result (the link is only
    there); the caller keeps it across records. Given `seq`, a published artifact carries the
    seq of its publish call as `_seq`, so it anchors where it was made, not where its result
    came back.
    """
    found: list[dict] = []
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    content = message.get("content")
    if not isinstance(content, list):
        return found
    cwd = record.get("cwd") or cwd
    for block in content:
        if not isinstance(block, dict):
            continue
        if record.get("type") == "assistant" and block.get("type") == "tool_use" and block.get("name"):
            tool = _MCP_PREFIX.sub("", str(block["name"]))
            data = block.get("input") if isinstance(block.get("input"), dict) else {}
            if tool == "Write" and isinstance(data.get("file_path"), str):
                found.append(_file_item(tool, "created", data["file_path"], cwd))
            elif tool in ("Edit", "MultiEdit") and isinstance(data.get("file_path"), str):
                found.append(_file_item(tool, "edited", data["file_path"], cwd))
            elif tool == "NotebookEdit" and isinstance(data.get("notebook_path"), str):
                found.append(_file_item(tool, "edited", data["notebook_path"], cwd))
            elif tool == "SendUserFile" and isinstance(data.get("files"), list):
                found.extend(_file_item(tool, "presented", f, cwd) for f in data["files"] if isinstance(f, str))
            elif tool == "present_files":
                if isinstance(data.get("files"), list):
                    paths = [f.get("file_path") if isinstance(f, dict) else f for f in data["files"]]
                elif isinstance(data.get("filepaths"), list):
                    paths = data["filepaths"]
                else:
                    paths = []
                found.extend(_file_item("present_files", "presented", f, cwd) for f in paths if isinstance(f, str))
            elif tool in ("create_artifact", "update_artifact") and isinstance(data.get("id"), str):
                found.append({"ref": f"cowork:{data['id']}", "tool": tool,
                              "operation": "created" if tool == "create_artifact" else "edited",
                              "title": data["id"], "file_type": "html"})
            elif tool == "Artifact" and block.get("id") and _is_publish(data):
                pending[block["id"]] = (data, seq)
        if record.get("type") == "user" and block.get("type") == "tool_result" \
                and block.get("tool_use_id") in pending:
            data, used_at = pending.pop(block["tool_use_id"])
            link = _ARTIFACT_LINK.search(_result_text(block.get("content")))
            if link:
                item = {"ref": link.group(0), "tool": "Artifact", "operation": "created", "url": link.group(0)}
                if used_at is not None:
                    item["_seq"] = used_at
                if isinstance(data.get("file_path"), str):
                    item["title"] = _artifact_rel(data["file_path"])
                    kind = _artifact_ext(data["file_path"])
                    if kind:
                        item["file_type"] = kind
                found.append(item)
    return found


def codex_artifacts(record: dict, cwd: str | None) -> list[dict]:
    """One item per `*** Add/Update/Delete File:` header in a Codex tool call's patch text.

    Files written by shell commands (`cat > x`) leave no such header and are not seen.
    """
    payload = record.get("payload") if record.get("type") == "response_item" else None
    if not isinstance(payload, dict) or payload.get("type") not in ("custom_tool_call", "function_call"):
        return []
    text = payload.get("input") if payload.get("type") == "custom_tool_call" else payload.get("arguments")
    if not isinstance(text, str) or "*** " not in text:
        return []
    pattern = _PATCH_HEADER
    try:
        decoded = json.loads(text)
        if isinstance(decoded, dict):
            # function_call arguments are JSON: decode so a Windows path keeps its backslashes.
            text = "\n".join(v for v in decoded.values() if isinstance(v, str))
            pattern = _PATCH_HEADER_DECODED
    except ValueError:
        pass
    out = []
    for kind, raw in pattern.findall(text):
        path = raw.strip()
        if not path:
            continue
        # A patch path is usually already relative to the working folder: keep it that way.
        # Anything absolute is made relative to the folder, or loses its folders (no home dir).
        if not re.match(r"^(/|~|[A-Za-z]:[/\\]|\.\.)", path):
            item = _file_item("apply_patch", _PATCH_OPERATION[kind], path, None)
            item["ref"] = item["path"] = path.replace("\\", "/")
        else:
            item = _file_item("apply_patch", _PATCH_OPERATION[kind], path, cwd)
        out.append(item)
    return out


def artifacts_from(records: list[tuple[int, dict]], turn_seqs: list[int]) -> list[dict]:
    """Claude Code transcript records -> wire items, each anchored to the first stored turn whose
    seq is >= the record's seq. Items after the last stored turn are left for the next read."""
    found: list[tuple[int, dict]] = []
    pending: dict = {}
    for seq, record in sorted(records, key=lambda pair: pair[0]):
        for item in _record_artifacts(record if isinstance(record, dict) else {}, None, pending, seq):
            found.append((item.pop("_seq", seq), item))
    turns = sorted(turn_seqs)
    out = []
    for seq, item in found:
        anchor = next((t for t in turns if t >= seq), None)
        if anchor is not None:
            out.append({**item, "anchor_seq": anchor})
    return out


def _give_usage(turn: dict, tokens: dict | None, model: str | None) -> None:
    """Add `tokens` to a turn's usage, naming the model last seen."""
    usage = _merge_usage(turn.get("usage"), tokens)
    if usage:
        turn["usage"] = {**usage, "model": model} if model else usage


def _settle(turns: list[dict], tokens: dict, end: int, cursor: str | None, model: str | None) -> None:
    """Usage on a record that did not become a turn belongs to the answer before it, if the
    last stored turn is one. That answer now ends after the record, so the watermark never
    re-reads usage that was already sent. Otherwise the caller holds it for the next turn."""
    if turns and turns[-1]["role"] == "assistant":
        _give_usage(turns[-1], tokens, model)
        turns[-1]["_offset"] = end
        turns[-1]["_cursor"] = cursor


def turns_from(path: str, start_offset: int,
               usage_cursor: str | None = None) -> tuple[list[dict], int, str | None, bool]:
    """Read the transcript from `start_offset`: whole turns, the new offset, and a name.

    The offset only ever advances to the end of the last COMPLETE line: Claude Code may be
    mid-write, and half a JSON object is not a turn. That torn tail is simply read again next
    time, which is the cheapest correct thing to do.

    The name is Claude Code's own `ai-title`, which it rewrites as a session finds its subject,
    so we take the last one in the range and let a later delivery correct it. Reading only the
    delta is deliberate: a transcript can be hundreds of megabytes and re-scanning it every
    turn to find a title we already sent would cost far more than the title is worth.

    Every stored turn also carries the model usage behind it (usage_of): its own response, if
    it has one, plus any tool-only calls and Codex token counts that came before it and after
    the previous stored turn. That means a user turn is usually left alone, but takes the usage
    when a response was interrupted before any assistant text - the alternative, letting it
    ride forward, would let the watermark pass that turn's offset and lose it for good. A
    tool-only call written after an answer has already been delivered, or before a user message
    that arrived mid-response, is instead counted on the next stored turn of EITHER role, so
    totals stay exact even though which turn a given call lands on, at a delivery boundary, is
    approximate. `usage_cursor` is the mark's memory of the last call counted, so a resumed read
    never counts a response the previous delivery already sent.

    A response's usage is repeated on every content block Claude Code writes for it (usage_of's
    cursor dedup keeps only the first). When the first block is not the response's text - e.g.
    thinking before the answer, or a tool call before a later text block of the SAME response -
    the usage stays pending rather than settling onto the previous answer: it settles through
    the ordinary turn path if a later same-id block has text, or onto the previous assistant
    turn (or is held) only once a record from a DIFFERENT response arrives.
    """
    turns: list[dict] = []
    title: str | None = None
    title_chosen = False
    consumed = start_offset
    cursor = usage_cursor
    model: str | None = None
    held: dict | None = None     # usage waiting for the next stored turn
    carry: dict | None = None    # usage on the record just read, until we know if it is a turn
    carry_end = start_offset
    carry_id: str | None = None  # the Claude message.id the carry came from; None for Codex
    found: list[dict] = []       # artifacts seen since the last stored turn
    awaiting: dict = {}          # `Artifact` publishes whose result (the link) is still to come
    working_dir: list[str] = []  # the session's folder, read from the transcript once, if needed
    try:
        with open(path, "rb") as handle:
            handle.seek(start_offset)
            data = handle.read()
    except OSError:
        return [], start_offset, None, False

    for raw in data.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            # The last line is still being written. Leave it for the next delivery - half a
            # JSON object is not a turn, and re-reading it costs nothing. Any pending carry
            # stays pending until a complete line settles it.
            break
        line_length = len(raw)
        if not raw.strip():
            consumed += line_length
            continue
        consumed += line_length
        try:
            record = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            # A complete but unparseable line. Skip it and keep going: refusing to advance
            # would stall this session's capture permanently, and silently, on one bad line.
            # A pending carry stays pending across it.
            continue

        # Settle the previous carry now that we know what follows it - unless this record is a
        # further content block of the SAME response that produced it, in which case the usage
        # stays pending: it is still that response's, and may yet land on its own text block.
        same_response = (carry_id is not None and record.get("type") == "assistant"
                          and (record.get("message") or {}).get("id") == carry_id)
        if carry is not None and not same_response:
            _settle(turns, carry, carry_end, cursor, model)
            if not (turns and turns[-1]["role"] == "assistant"):
                held = _merge_usage(held, carry)
            carry = None
            carry_id = None

        tokens, seen_model, cursor = usage_of(record, cursor)
        model = seen_model or model
        if tokens:
            carry, carry_end = tokens, consumed
            carry_id = (record.get("message") or {}).get("id") \
                if record.get("type") == "assistant" else None
        elif (record.get("type") == "event_msg"
              and (record.get("payload") or {}).get("type") == "token_count"):
            # Codex sometimes repeats a token_count verbatim - nothing new to add, but it is
            # fully read and safe to fold into whichever turn absorbs the usage around it, so
            # the mark does not stall one line short of what was actually seen.
            carry, carry_end = {}, consumed
            carry_id = None

        # Artifacts live in tool calls, which are not turns. Collect them here, from the raw
        # record, and let the next stored turn carry them (metadata only; no file body).
        if record.get("type") == "response_item":
            if not working_dir:
                working_dir.append(transcript_cwd(path))
            found.extend(codex_artifacts(record, working_dir[0]))
        else:
            found.extend(_record_artifacts(record, None, awaiting))

        record = _as_turn(record)

        # `/rename` writes `custom-title`; Claude's own naming writes `ai-title`. They are not
        # interchangeable - one is a person's decision and must not be undone by the other on
        # the next turn - so which kind it was travels with the name.
        if record.get("type") == "custom-title":
            named = str(record.get("customTitle") or "").strip()
            if named:
                title, title_chosen = named[:200], True
            continue

        if record.get("type") == "ai-title":
            named = str(record.get("aiTitle") or "").strip()
            if named and not title_chosen:
                title = named[:200]
            continue

        if record.get("type") not in ("user", "assistant"):
            continue  # mode, attachment, system, snapshot - noise we do not store
        message = record.get("message") or {}
        text = _flatten(message.get("content"))
        if not text:
            continue  # a turn that was only a tool call has nothing readable to store
        turn = {
            "role": message.get("role") or record.get("type"),
            "content": text,
            "uuid": record.get("uuid"),
            "sent_at": record.get("timestamp"),
            # Where this turn ends in the file. The watermark may only ever move to a
            # point that was actually confirmed, so each turn carries its own.
            "_offset": consumed,
            "_cursor": cursor,
        }
        # Whatever is held or carried belongs to THIS turn now, whichever role it is. Letting
        # a user turn carry it forward instead would let the watermark pass this turn's offset
        # and lose usage that was never sent - a user turn only takes it when a response was
        # interrupted before any assistant text, which is rare but real.
        _give_usage(turn, _merge_usage(held, carry), model)
        held = carry = None
        carry_id = None
        if found:
            turn["artifacts"], found = found, []
        turns.append(turn)

    if carry is not None:
        _settle(turns, carry, carry_end, cursor, model)

    # A tool call after the last stored text still belongs to this delivery.
    if found and turns:
        turns[-1].setdefault("artifacts", []).extend(found)

    # Older transcripts predate `ai-title` entirely. Rather than leave those permanently
    # "Untitled", name them from the opening question - which is what a person would have
    # called it anyway. Only from the top of a file: mid-conversation there is no opening.
    if title is None and start_offset == 0:
        for turn in turns:
            if turn["role"] == "user":
                first_line = turn["content"].strip().splitlines()[0].strip()
                if first_line:
                    title = first_line[:120]
                break

    return turns, consumed, title, title_chosen


def batches(turns: list[dict], first_seq: int):
    """Number the turns and split them so no single delivery approaches the size ceiling.

    Yields (messages, offset_after_this_batch, usage_cursor_after_this_batch) so the caller can
    advance the watermark to exactly what was confirmed, and not one byte further.
    """
    batch: list[dict] = []
    size = 0
    seq = first_seq
    end = 0
    cursor = None
    for turn in turns:
        numbered = {k: v for k, v in turn.items() if not k.startswith("_")}
        numbered["seq"] = seq
        seq += 1
        encoded = len(json.dumps(numbered))
        if batch and size + encoded > MAX_DELIVERY_BYTES:
            yield batch, end, cursor
            batch, size = [], 0
        batch.append(numbered)
        size += encoded
        end = turn["_offset"]
        cursor = turn.get("_cursor")
    if batch:
        yield batch, end, cursor


# ------------------------------------------------------------------------------- delivery


def deliver(session_id: str, messages: list[dict], creds: dict, title: str | None = None,
            title_chosen: bool = False, source: str = "claude_code") -> bool:
    """POST one delta. True only on a confirmed 2xx - that is what moves the watermark."""
    # A server that predates two surfaces ignores this field, so it is safe to send before the
    # workspace understands it; one that knows it refuses any value but the two it knows.
    # Artifact metadata rides on the turn it is anchored to inside the plugin; on the wire it is
    # one top-level list beside `messages`. A server that predates it ignores the field.
    artifacts = [{**a, "anchor_seq": m["seq"]} for m in messages for a in m.get("artifacts") or []]
    messages = [{k: v for k, v in m.items() if k != "artifacts"} for m in messages]
    payload = {"session_id": session_id, "messages": messages, "source": source}
    if artifacts:
        payload["artifacts"] = artifacts
    if title:
        payload["title"] = title
        # A name somebody typed with /rename must not be undone by the automatic one on the
        # next turn, so the server is told which kind this is.
        if title_chosen:
            payload["title_chosen"] = True
    body = json.dumps(payload, ensure_ascii=False)
    timestamp = str(int(time.time()))
    signature = hmac.new(
        creds["hook_secret"].encode(), f"{timestamp}.{body}".encode(), hashlib.sha256
    ).hexdigest()

    # curl reads the Authorization header from stdin via --config, so the token never appears
    # in argv. The body goes to a private temp file for the same reason.
    config = (
        f'header = "Authorization: Bearer {creds["capture_token"]}"\n'
        f'header = "x-kollate-signature: {signature}"\n'
        f'header = "x-kollate-timestamp: {timestamp}"\n'
        'header = "Content-Type: application/json"\n'
    )
    path = os.path.join(plugin_dir(), f".delivery-{os.getpid()}.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(body)

    try:
        result = subprocess.run(
            [
                "curl", "-s", "-o", os.devnull, "-w", "%{http_code}",
                "--max-time", str(CONNECT_TIMEOUT_SECONDS),
                "-X", "POST", f"{creds['api_base']}/functions/v1/capture",
                "--config", "-",
                "--data-binary", f"@{path}",
            ],
            input=config,
            capture_output=True,
            text=True,
            timeout=CONNECT_TIMEOUT_SECONDS + 5,
            **NO_WINDOW,
        )
        status = (result.stdout or "").strip()
        return status.startswith("2")
    except Exception:
        return False
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def advance_watermark(key: str, offset: int, next_seq: int, usage_cursor: str | None = None) -> None:
    """Move the mark forward, never backward, under a lock.

    Two hooks can be in flight at once - a slow delivery and the next turn's fast one. Without
    this, the slow one finishes last and writes its older, smaller offset, and the next run
    re-reads turns that were already delivered and re-sends them under sequence numbers that
    now belong to different content. That is worse than a duplicate: it overwrites history.
    """
    try:
        import fcntl

        def _lock(fd):
            fcntl.flock(fd, fcntl.LOCK_EX)

        def _unlock(fd):
            fcntl.flock(fd, fcntl.LOCK_UN)
    except ImportError:  # Windows: same exclusive-lock semantics via msvcrt
        import msvcrt

        def _lock(fd):
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

        def _unlock(fd):
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass

    path = watermark_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    lock_path = f"{path}.lock"
    lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        _lock(lock_fd)
        marks = read_json(path, {})
        current = marks.get(key) or {"offset": 0, "next_seq": 0}
        if offset <= int(current.get("offset", 0)):
            return  # somebody else already got further; leave their mark alone
        marks[key] = {"offset": offset, "next_seq": next_seq}
        if usage_cursor:
            marks[key]["usage_cursor"] = usage_cursor
        write_json_private(path, marks)
    finally:
        _unlock(lock_fd)
        os.close(lock_fd)


def sweep_stale_files(max_age_seconds: int = 3600) -> None:
    """Remove scratch files a killed worker left behind.

    They hold conversation text, and nothing else ever deletes them - a machine that crashes
    mid-delivery would otherwise accumulate transcripts on disk indefinitely.
    """
    now = time.time()
    try:
        for name in os.listdir(plugin_dir()):
            if not name.startswith((".delivery-", ".event-")):
                continue
            path = os.path.join(plugin_dir(), name)
            try:
                if now - os.path.getmtime(path) > max_age_seconds:
                    os.remove(path)
            except OSError:
                continue
    except OSError:
        return


def capture_session(transcript: str, session_id: str, ignore_enrolment: bool = False) -> None:
    """One session's delta, start to finish. Silent on every failure - it is a hook."""
    creds = credentials()
    if not creds["capture_token"] or not creds["hook_secret"] or not creds["api_base"]:
        return
    if not os.path.isfile(transcript) or codex_machinery(transcript):
        return
    # Enrolment. On a machine set up with a pasted key there is no connect step to stamp it,
    # so the first captured turn stamps it instead - and that session starts from here rather
    # than being swallowed whole. Capturing what was said before anyone enrolled is the thing
    # §2.4 forbids; refusing to capture the session you are sitting in is just broken.
    first_run = not any(os.path.exists(os.path.join(d, "enrolled_at"))
                        for d in (shared_dir(), plugin_dir()))
    cutoff = enrolled_at()
    try:
        if first_run and not ignore_enrolment:
            advance_watermark(watermark_key(session_id, source_of(transcript)),
                              os.path.getsize(transcript), 0)
            return
        if os.path.getmtime(transcript) < cutoff and not ignore_enrolment:
            return  # older than enrolment - never ours to take (§2.4)
    except OSError:
        return

    # Let the turn finish landing on disk. Stop fires as Claude finishes speaking, and the
    # assistant's own record is written around that moment - reading instantly captures the
    # question without the answer, and the answer then waits for the next turn. This runs in
    # the detached child, so the person is already back at their prompt and pays nothing.
    time.sleep(SETTLE_SECONDS)

    sweep_stale_files()

    source = source_of(transcript)
    key = watermark_key(session_id, source)
    mark = read_json(watermark_path(), {}).get(key) or {"offset": 0, "next_seq": 0}
    turns, _end, title, title_chosen = turns_from(
        transcript, int(mark.get("offset", 0)), mark.get("usage_cursor"))
    if not turns:
        return

    # Codex keeps the real thread name outside the transcript. Prefer it over the first-question
    # fallback, and re-read it every delivery so a `/rename` propagates - the same behaviour as
    # Claude's ai-title, so it stays auto (chosen=False) and a rename inside the Kollate app wins.
    if source != "claude_code":
        real = codex_thread_name(session_id)
        if real:
            title, title_chosen = real, False

    blocked = capture_blocked(session_id)
    if not blocked and dir_excluded(transcript_cwd(transcript)):
        blocked = "directory opted out"
    if blocked:
        # Advance the watermark over the delta without sending it, so it is gone for good.
        advance_watermark(key, _end, int(mark.get("next_seq", 0)), turns[-1].get("_cursor"))
        return

    seq = int(mark.get("next_seq", 0))
    for batch, batch_end, batch_cursor in batches(turns, seq):
        # The name rides along with the first batch only. Sending it with every batch would
        # be the same value written repeatedly for no gain.
        if not deliver(session_id, batch, creds, title, title_chosen, source):
            # Leave the watermark where the last confirmed batch left it. The next turn
            # re-sends from there, and the server dedups. Nothing is lost, nothing doubles.
            return
        title, title_chosen = None, False  # sent once; a later batch would rewrite the same name
        seq = batch[-1]["seq"] + 1
        # Only as far as THIS batch reached. Advancing to the end of the whole delta here
        # would skip the turns in a batch that has not been sent yet.
        advance_watermark(key, batch_end, seq, batch_cursor)


CODEX_SESSIONS_ROOT = "~/.codex/sessions"


def codex_sessions_root() -> str:
    """Where Codex keeps its transcripts. It honours CODEX_HOME, so we do too."""
    home = os.environ.get("CODEX_HOME")
    if home:
        return os.path.join(home, "sessions")
    return os.path.expanduser(CODEX_SESSIONS_ROOT)


def codex_thread_name(session_id: str) -> str | None:
    """The name Codex shows for this thread, if it has one.

    Codex has no title field inside the transcript (session_meta carries none), but it keeps a
    display name per thread in `~/.codex/session_index.jsonl` - auto-derived and rewritten when
    the user runs `/rename`. The file is append-only, so the LAST line for an id wins. Reading
    it each delivery is what lets a rename propagate, exactly as Claude's `ai-title` does from
    its own transcript. Absent (an unnamed thread), we fall back to the first question.

    ponytail: a linear scan of a tiny file. It has held single digits of lines in practice; if
    it ever grows large, read it backwards.
    """
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    index = os.path.join(home, "session_index.jsonl")
    name = None
    try:
        with open(index, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if session_id not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if record.get("id") == session_id:
                    got = str(record.get("thread_name") or "").strip()
                    if got:
                        name = got  # keep scanning; a later line is a later rename
    except OSError:
        return None
    return name[:200] if name else None


def codex_machinery(transcript: str) -> bool:
    """Is this rollout Codex talking to itself rather than a conversation somebody had?

    Codex writes its helpers as rollouts of their own - the auto-review guardian
    (`internal: guardian`, which opens "The following is the Codex agent history whose request
    action you are assessing"), spawned subagents, /review, memory consolidation. session_meta
    says which: a person's session has a plain string source ("cli", "exec", "vscode"...),
    machinery has an object. Same rule as skipping Claude's subagents/ directory. The guardian
    one also replays tool calls and results, which capture otherwise never stores.
    """
    try:
        with open(transcript, encoding="utf-8", errors="replace") as handle:
            record = json.loads(handle.readline())
    except (OSError, ValueError):
        return False
    if record.get("type") != "session_meta":
        return False
    return isinstance((record.get("payload") or {}).get("source"), dict)


def source_of(transcript: str) -> str:
    """Which tool wrote this transcript, read from the file rather than from where it sits.

    Judging by path looked simpler and was wrong: it depends on HOME resolving the same way in
    the hook as it did when the file was written, and Codex can be moved with CODEX_HOME. A
    misread here is not cosmetic - it picks the watermark key, so the same session would be
    tracked under two different marks and delivered twice.
    """
    try:
        with open(transcript, encoding="utf-8", errors="replace") as handle:
            for _ in range(5):
                line = handle.readline()
                if not line:
                    break
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if record.get("type") in ("session_meta", "response_item"):
                    return "codex"
                if record.get("type") in ("user", "assistant", "summary", "ai-title"):
                    return "claude_code"
    except OSError:
        pass
    return "claude_code"


def watermark_key(session_id: str, source: str) -> str:
    """The mark's key. Session ids are only unique WITHIN a tool.

    Claude Code's marks were written before any other source existed, so its key stays bare -
    prefixing it would orphan every watermark on every machine already running, and orphaned
    marks mean re-sending whole transcripts from offset zero.
    """
    return session_id if source == "claude_code" else f"{source}:{session_id}"


def session_files():
    """Every conversation transcript on this machine: (path, session_id, source)."""
    for directory, subdirs, files in os.walk(os.path.expanduser("~/.claude/projects")):
        # A subagent transcript is machinery inside somebody's session, not a conversation they
        # had - capturing it mints a phantom conversation whose first line is an agent prompt.
        # Nothing hooks SubagentStop either, so this scan was the only way they ever got in.
        subdirs[:] = [d for d in subdirs if d != "subagents"]
        for name in files:
            if name.endswith(".jsonl"):
                yield os.path.join(directory, name), name[:-6], "claude_code"
    for directory, _subdirs, files in os.walk(codex_sessions_root()):
        for name in files:
            # rollout-<iso timestamp>-<uuid>.jsonl - the uuid tail is the session id, and it
            # equals session_meta's own id, so there is nothing to open to learn it.
            if name.startswith("rollout-") and name.endswith(".jsonl") and len(name) > 42:
                yield os.path.join(directory, name), name[:-6][-36:], "codex"


def _project_slug(path: str) -> str:
    """The directory name Claude Code gives a working directory under ~/.claude/projects."""
    return "".join(ch if ch.isalnum() else "-" for ch in os.path.realpath(path))


def _here(path: str, source: str) -> bool:
    """Did this session run in the directory the person is standing in (or under it)?

    Claude Code answers this from the folder name it files the transcript under. Codex files
    everything in one flat date tree, so the only record of where a session ran is inside the
    file - which is why this costs a read there and nothing here.
    """
    if source == "claude_code":
        slug = _project_slug(os.getcwd())
        base = os.path.basename(os.path.dirname(path))
        return base == slug or base.startswith(slug + "-")
    where = transcript_cwd(path)
    if not where:
        return False
    here = os.path.realpath(os.getcwd())
    where = os.path.realpath(where)
    return where == here or where.startswith(here + os.sep)


def backfill(limit: int, scope: str = "dir") -> int:
    """Capture conversations from BEFORE this machine was enrolled. Opt-in, and bounded.

    This is the one path that reaches backwards into somebody's history, so it is a command a
    person runs deliberately, never a default, never a hook, and never silent. The batch is
    bounded because the machines we measured held 378 old sessions and 1.1 GB - shipping that
    in one go would be a first-run stampede as well as a surprise.
    """
    creds = credentials()
    if not creds["capture_token"]:
        print(KMARK + f"This machine is not connected. Run {command('connect')} first.")
        return 1

    cutoff = enrolled_at()
    marks = read_json(watermark_path(), {})
    # The default reaches back only into THIS directory's history (and its subdirectories) -
    # per the client 28.08: whole-machine history is a bigger grab than anyone expects from a
    # command they run inside one project. /kollate:backfill all is the deliberate wide net.
    candidates = []
    for path, session_id, source in session_files():
        if scope != "all" and not _here(path, source):
            continue
        try:
            if os.path.getmtime(path) >= cutoff:
                continue  # not history - the ordinary capture path already has it
            mark = (marks.get(watermark_key(session_id, source)) or {}).get("offset", 0)
            if os.path.getsize(path) <= int(mark):
                continue
        except OSError:
            continue
        candidates.append((os.path.getmtime(path), path, session_id))

    candidates.sort(reverse=True)  # most recent history first - the useful end of it
    selected = candidates[:limit]
    if not selected:
        where = "this machine" if scope == "all" else "this directory"
        print(KMARK + f"No conversations in {where} from before this machine was connected."
              + ("" if scope == "all" else f" ({command('backfill')} all searches the whole machine.)"))
        return 0

    where = "this machine" if scope == "all" else "this directory"
    print(f"{KMARK}Sending {len(selected)} conversation(s) from {where}'s pre-connection history.")
    if len(candidates) > len(selected):
        print(f"{len(candidates) - len(selected)} older one(s) not sent - run again to continue.")

    for _mtime, path, session_id in selected:
        capture_session(path, session_id, ignore_enrolment=True)
    print("Done.")
    return 0


def reconcile(live_session_id: str) -> None:
    """Crash recovery (§2.3.1): a watermark scan, not a spool drain.

    A crash means no Stop hook ever ran, so nothing was ever spooled. What we do have is the
    watermark - any transcript longer than the last confirmed delivery has unsent turns in it.
    """
    maybe_check_update()
    creds = credentials()
    if not creds["capture_token"]:
        return
    marks = read_json(watermark_path(), {})
    cutoff = enrolled_at()
    for path, session_id, source in session_files():
        if session_id == live_session_id:
            continue  # the running session belongs to the Stop hook
        key = watermark_key(session_id, source)
        try:
            if os.path.getmtime(path) < cutoff:
                continue  # older than enrolment - never ours to take (§2.4)
            if os.path.getsize(path) <= int((marks.get(key) or {}).get("offset", 0)):
                continue  # nothing new since the last confirmed delivery
        except OSError:
            continue
        capture_session(path, session_id)


# ----------------------------------------------------------------------------------- main


def read_event(timeout_seconds: float = 0.5) -> dict:
    """Read the hook payload from stdin, refusing to block the person's turn on it.

    `select` rather than a `timeout` command, because `timeout` does not exist on macOS -
    which is most of the people this runs for. On Windows select() accepts ONLY sockets, so
    handing it stdin raises - and this function used to swallow that and return {}, which
    made every hook on every Windows machine a silent no-op (found on the Windows bench
    30.08: connected, zero sessions tracked, nothing ever delivered). There, read on a
    thread and bound the wait instead.
    """
    if os.name == "nt":
        import threading

        holder = {}

        def _read():
            try:
                holder["data"] = sys.stdin.read()
            except Exception:
                holder["data"] = ""

        reader = threading.Thread(target=_read, daemon=True)
        reader.start()
        reader.join(max(timeout_seconds, 3.0))
        try:
            return json.loads(holder.get("data") or "{}")
        except Exception:
            return {}

    import select

    try:
        ready, _, _ = select.select([sys.stdin], [], [], timeout_seconds)
        if not ready:
            return {}
        return json.loads(sys.stdin.read() or "{}")
    except Exception:
        return {}


def detach(work, worker_command: str, event: dict) -> None:
    """Run `work` behind the session and return immediately.

    `fork` rather than spawning a second interpreter: the Stop hook sits between the person
    and their next prompt, and starting Python twice costs more than the whole budget for it
    (work order §02.4 - under 50 ms, every round). Windows has no fork, so it falls back to
    a detached child there.
    """
    if hasattr(os, "fork"):
        if os.fork() != 0:
            return  # parent: done, get out of the way
        os.setsid()
        try:
            null = os.open(os.devnull, os.O_RDWR)
            for stream in (0, 1, 2):
                os.dup2(null, stream)
            work()
        finally:
            os._exit(0)

    path = os.path.join(plugin_dir(), f".event-{os.getpid()}.json")
    os.makedirs(plugin_dir(), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(event, handle)
    argv = [sys.executable, os.path.abspath(__file__), worker_command, path]
    streams = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name != "nt":
        subprocess.Popen(argv, start_new_session=True, **streams)
        return

    # `start_new_session` is a POSIX-only no-op on Windows, so a child spawned here stays
    # inside the hook's own process tree - and the tool that ran the hook kills that tree the
    # moment the hook returns, three seconds before the upload finishes. DETACHED_PROCESS
    # gives the worker no console to be signalled through, and CREATE_BREAKAWAY_FROM_JOB
    # takes it out of the job object being killed. A job may forbid breakaway; then the flag
    # is refused outright, and the rest still buys the worker its own console and group.
    detached = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(argv, creationflags=detached | 0x01000000, **streams)
    except OSError:
        subprocess.Popen(argv, creationflags=detached, **streams)


def network_refused(verb: str) -> int:
    """This one needs the network, and the sandbox it is running in has none.

    Codex's default mode ("Auto") gives a skill's command no network at all - it sets
    CODEX_SANDBOX_NETWORK_DISABLED. Connecting, updating and backfilling all have to reach the
    workspace, so inside Codex they would fail one layer down, as a curl that returned nothing.
    Better to say so before trying, and name the place it does work.
    """
    if verb == "update":
        # Codex re-syncs the git marketplace and reinstalls the newest version on every session
        # start (proven 2026-09-14: a plain restart replaced 0.4.68 with 0.4.71, no CLI run).
        # So there is nothing to run - a restart IS the update. Saying "run these commands" was
        # telling the user to do by hand what Codex already does for them. Exit 0: this command
        # did its whole job by explaining, so Codex must not paint a red x on it.
        print(f"{KMARK}Codex keeps Kollate up to date automatically.")
        print("Just restart Codex (quit and reopen, or start a new session) - it reinstalls the "
              "latest version from the marketplace on its own. There is nothing to run.")
        return 0
    print(f"{KMARK}{command(verb)} needs the network, and Codex runs this command without one.")
    print(f"Run it in a terminal instead:  {terminal_command(verb)}")
    if verb == "connect":
        print("Connecting also opens a browser to sign you in, which only a terminal can do.")
    return 1


def no_network() -> bool:
    return os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1"


def state_unwritable(verb: str, problem: OSError) -> int:
    """A state change that never reached disk, explained.

    Codex runs a skill's shell command inside a sandbox: writes outside the workspace are
    refused (measured on 0.152.0 - `PermissionError` on `~/.kollate`). Every command here
    changes machine-wide state, so under Codex this is the expected failure, not a bug, and
    the person needs the one thing that does work - the same command in their own terminal.
    """
    print(f"{KMARK}Nothing was changed - {shared_dir()} could not be written ({problem.strerror}).")
    if host() == "codex":
        print("Codex runs this inside a sandbox that cannot write outside your project.")
        print(f"Run it in a terminal instead:  {terminal_command(verb)}")
        print("To let Codex do it in future, add this to ~/.codex/config.toml "
              "(the installer does it for you):")
        print(f'  [sandbox_workspace_write]\n  writable_roots = ["{shared_dir()}"]')
    return 1


def main() -> int:
    verb = sys.argv[1] if len(sys.argv) > 1 else "capture"

    if verb in ("brain", "no-brain"):
        return cmd_brain(verb, sys.argv[2:])

    if verb == "capture":
        note_hook_ran()
        event = read_event()
        transcript = event.get("transcript_path") or event.get("transcriptPath") or ""
        session_id = event.get("session_id") or event.get("sessionId") or ""
        if not transcript or not session_id:
            return 0
        # Deliberately nagging: an out-of-date plugin repeats its yellow block after EVERY
        # round, not just at session start - the client asked for it to be impossible to
        # ignore. One cached-file read, microseconds, no network on this path.
        nag = update_nudge()
        if nag:
            print(json.dumps({"systemMessage": nag.lstrip("\n"), "suppressOutput": True}))
        detach(lambda: capture_session(transcript, session_id), "capture-worker", event)
        return 0

    if verb == "capture-worker":
        event = read_json(sys.argv[2], {})
        try:
            os.remove(sys.argv[2])
        except OSError:
            pass
        transcript = event.get("transcript_path") or event.get("transcriptPath") or ""
        session_id = event.get("session_id") or event.get("sessionId") or ""
        if not transcript or not session_id:
            return 0
        capture_session(transcript, session_id)
        return 0

    if verb == "reconcile":
        note_hook_ran()
        event = read_event()
        live = event.get("session_id") or event.get("sessionId") or ""
        # Say out loud that capture is on, once per session - not on compaction, which would
        # repeat it mid-conversation. People should not have to discover monitoring.
        if event.get("source") != "compact":
            creds = credentials()
            if creds["capture_token"]:
                install_statusline()  # once per machine ever; silent, never overrides
            if not (creds["capture_token"] and creds["endpoint"]):
                # Installed but never connected: say so in red, once per session. Silence here
                # reads as "working", which is the exact confusion the client hit (28.08).
                RED, DIM, RST = _ansi("\033[31m"), _ansi("\033[2m"), _ansi("\033[0m")
                # Give the ready-to-paste command, not just "$kollate:connect". Connecting needs
                # network + a browser, which Codex blocks inside a session, so it has to run in
                # the user's own terminal - and there `python3` is not there (Store stub on
                # Windows) and Codex's Python is off-PATH. terminal_command() names the exact
                # interpreter by full path, so this one line works as-is. This is the fix for
                # the desktop user who installed, trusted hooks, and then had no way to connect.
                print(json.dumps({"systemMessage":
                    f"{RED}\u2715{RST} {DIM}Kollate is not recording - this machine is not "
                    f"connected. To connect, paste this into a terminal (PowerShell on "
                    f"Windows) and press Enter:{RST}\n{terminal_command('connect')}"
                    ,
                    "suppressOutput": True}))
            if creds["capture_token"] and creds["endpoint"]:
                cwd = event.get("cwd") or ""
                blocked = capture_blocked(live)
                if not blocked and dir_excluded(cwd):
                    blocked = "this directory is opted out"
                # ANSI dress-up: hook systemMessages render in the terminal TUI, where a
                # wall of grey is exactly how a consent notice gets skimmed past. Colour is
                # cosmetic - the words alone must carry the meaning wherever codes are stripped.
                RED, YEL, CYA, BLD, DIM, RST = (_ansi("\033[31m"), _ansi("\033[33m"), _ansi("\033[36m"),
                                                _ansi("\033[1m"), _ansi("\033[2m"), _ansi("\033[0m"))
                # The Kollate mark at glyph size: a four-pointed star in brand lime -
                # vector-crisp at any font size, unlike raster art in a character grid.
                MARK = KMARK.rstrip()
                if blocked:
                    YMARK = f"{YEL}\u2715{RST}"
                    text = (f"{YMARK} {YEL}Kollate: {blocked} - this conversation is NOT being captured.{RST} "
                            f"{DIM}{command('resume')} turns capture back on.{RST}")
                elif cwd and not dir_seen(cwd):
                    # First session ever in this directory: the loud version. Consent is
                    # only real if the first encounter cannot be missed.
                    text = (f"{MARK} {RED}{BLD}RECORDING NOTICE{RST} - "
                            f"{BLD}This workspace's sessions are being recorded and uploaded to "
                            f"Kollate{RST} ({CYA}{creds['endpoint']}/app/conversations{RST}) as "
                            "organisational memory, readable by everyone in your workspace. "
                            "Captured: your messages and the agent's replies. Never captured: "
                            "thinking, tool output, file contents. "
                            f"{YEL}To keep THIS working directory out of Kollate, run "
                            f"{command('pause')} and choose 'this directory'.{RST} "
                            f"{DIM}This full notice is shown once per directory; later sessions "
                            f"get one quiet line.{RST}")
                    mark_dir(cwd)
                else:
                    text = (f"{MARK} {DIM}Recorded to Kollate ({CYA}{creds['endpoint']}/app/conversations{RST}{DIM}) "
                            f"· opt out: {command('pause')}{RST}")
                print(json.dumps({"systemMessage": text + update_nudge() ,
                                  "suppressOutput": True}))
        detach(lambda: reconcile(live), "reconcile-worker", event)
        return 0

    if verb == "reconcile-worker":
        event = read_json(sys.argv[2], {}) if len(sys.argv) > 2 else {}
        try:
            if len(sys.argv) > 2:
                os.remove(sys.argv[2])
        except OSError:
            pass
        reconcile(event.get("session_id") or event.get("sessionId") or "")
        return 0

    if verb == "backfill":
        # Deliberately not a hook and not a flag anyone can set once and forget: capturing
        # history that predates consent is exactly what the enrolment gate exists to prevent,
        # so it only ever happens when a person runs this command on purpose (§2.4).
        limit = BACKFILL_DEFAULT_LIMIT
        for argument in sys.argv[2:]:
            if argument.startswith("--limit="):
                try:
                    limit = max(1, min(int(argument.split("=", 1)[1]), BACKFILL_MAX_LIMIT))
                except ValueError:
                    pass
        scope = "all" if "all" in sys.argv[2:] else "dir"
        if no_network():
            return network_refused("backfill")
        return backfill(limit, scope)

    if verb in ("pause", "resume", "record", "stop"):
        try:
            if verb == "pause":
                return cmd_pause(" ".join(sys.argv[2:]).strip().lower())
            if verb == "resume":
                return cmd_resume()
            if verb == "record":
                return cmd_record()
            return cmd_pause("stop")
        except OSError as problem:
            return state_unwritable(verb, problem)

    if verb == "status":
        return cmd_status()

    if verb == "doctor":
        return cmd_doctor()

    if verb == "update":
        return network_refused("update") if no_network() else cmd_update()

    if verb == "connect":
        # Do NOT pre-refuse on CODEX_SANDBOX_NETWORK_DISABLED. When the user approves the
        # desktop app's "allow network and open the sign-in browser" prompt, the command runs
        # WITH network - but Codex leaves that flag set, so pre-refusing made the approval
        # pointless: it asked permission and then never tried (15.09, "what's the point of
        # asking approval and then not open the browser"). Just attempt it. connect()'s own
        # reachability probe is the real gate and falls back to the terminal line if the
        # network genuinely is not there.
        return connect()

    return 0


# ---------------------------------------------------------------------------- the connect


# The last thing a person sees when connecting a machine, so it is worth not looking like a
# stack trace. Colours are the app's own tokens (styles.css `:root` - dark ink, acid lime),
# written literally because this page must render with no network: it is served by a loopback
# socket on a laptop that may well be offline.
_DONE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__ - Kollate</title>
<style>
  :root {
    --bg: #14181f; --bg: oklch(0.16 0.015 260);
    --card: #1b2029; --card: oklch(0.20 0.018 260);
    --fg: #f5f6f8; --fg: oklch(0.97 0.005 260);
    --muted: #a3a9b5; --muted: oklch(0.70 0.02 260);
    --border: #363b45; --border: oklch(0.28 0.015 260);
    --lime: #c3f53c; --lime: oklch(0.90 0.22 130);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 1.5rem;
    background: var(--bg); color: var(--fg);
    font: 15px/1.6 system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  .card {
    width: 100%; max-width: 26rem; padding: 2rem;
    background: var(--card); border: 1px solid var(--border); border-radius: 0.625rem;
  }
  .brand {
    display: flex; align-items: center; gap: 0.5rem;
    font-size: 1.0625rem; font-weight: 600; letter-spacing: -0.01em;
  }
  .mark { width: 0.75rem; height: 0.75rem; border-radius: 0.1875rem; background: var(--lime); }
  h1 { margin: 1.75rem 0 0; font-size: 1.375rem; font-weight: 600; letter-spacing: -0.015em; }
  p { margin: 0.5rem 0 0; color: var(--muted); }
  ul { margin: 1.25rem 0 0; padding: 0; list-style: none; }
  li { position: relative; padding-inline-start: 1.25rem; margin-top: 0.5rem; color: var(--muted); }
  li::before {
    content: ""; position: absolute; inset-inline-start: 0; top: 0.6875rem;
    width: 0.375rem; height: 0.375rem; border-radius: 999px; background: var(--lime);
  }
  a.go {
    display: inline-block; margin-top: 1.75rem; padding: 0.5rem 1rem;
    background: var(--lime); color: var(--bg); text-decoration: none;
    font-weight: 500; border-radius: 0.5rem;
  }
  .close { margin-top: 1rem; font-size: 0.8125rem; }
</style></head>
<body><main class="card">
  <div class="brand"><span class="mark"></span>Kollate</div>
  <h1>__HEADING__</h1>
  <p>__BODY__</p>
  __EXTRA__
</main></body></html>
"""

_CONNECTED_EXTRA = """<ul>
    <li>New conversations on this Desktop are saved to your workspace as they happen.</li>
    <li>Anything from before now is left alone - connecting does not reach backwards.</li>
    <li>Your workspace admins can read what is captured.</li>
    <li>Disconnect this Desktop any time from Connect in Kollate.</li>
  </ul>
  __BUTTON__
  <p class="close">You can close this tab - __TOOL__ is finishing up.</p>"""

def tool_name() -> str:
    """The display name of the tool this connect ran from, for wording the done page."""
    return "Codex" if host() == "codex" else "Claude Code"

def done_page(ok: bool, endpoint: str = "") -> str:
    """The loopback listener's only response. `ok` is false when nothing usable came back."""
    tool = tool_name()
    if ok:
        title, heading = "Connected", "This Desktop is connected."
        body = f"Go back to your workspace - from here on, your {tool} conversations are preserved in Kollate."
        button = ""
        # Only offer the link if the address is one we would trust anywhere else.
        if safe_api_base(endpoint):
            target = html.escape(endpoint.rstrip("/") + "/app/conversations", quote=True)
            button = f'<a class="go" href="{target}">Open your workspace</a>'
        extra = _CONNECTED_EXTRA.replace("__BUTTON__", button).replace("__TOOL__", tool)
    else:
        title, heading = "Not connected", "That did not complete."
        body = "Nothing was changed, and this Desktop is not connected."
        extra = f'<p class="closef">Close this tab and run {command("connect")} again.</p>'

    return (
        _DONE_PAGE.replace("__TITLE__", title)
        .replace("__HEADING__", heading)
        .replace("__BODY__", body)
        .replace("__EXTRA__", extra)
    )


def connect() -> int:
    """Loopback sign-in. The person sees their normal Kollate login and nothing else."""
    import http.server
    import socket
    import threading
    import webbrowser

    endpoint = configured_endpoint()
    if not endpoint:
        print(
            "Set your Kollate address first: run /plugin, configure the kollate plugin, and\n"
            "put your organisation's Kollate URL in 'Kollate URL'."
        )
        return 1

    # Check the address answers before opening a browser at it. A URL that resolves to
    # nothing would otherwise look like a sign-in that simply never completed.
    try:
        probe = subprocess.run(
            ["curl", "-s", "-o", os.devnull, "-w", "%{http_code}", "--max-time", "10", endpoint],
            capture_output=True, text=True, timeout=20, **NO_WINDOW,
        )
        if not (probe.stdout or "").strip().startswith(("2", "3", "4")):
            # Under Codex this is almost never the address: its default mode runs a skill's
            # command with no network at all, so the first thing to reach out is the first
            # thing to fail. Saying "check the address" would send a person to fix the one
            # thing that is not broken.
            if host() == "codex":
                return network_refused("connect")
            print(f"{KMARK}{endpoint} did not respond. Check the address and try again.")
            return 1
    except Exception:
        print(f"{KMARK}{endpoint} could not be reached. Check the address and try again.")
        return 1

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    redirect_uri = f"http://127.0.0.1:{port}/callback"
    state = hashlib.sha256(os.urandom(32)).hexdigest()[:32]
    received: dict[str, str] = {}

    import platform
    label = platform.node() or "unnamed-desktop"
    # Filled in by the handler thread, read by this one once it is done.
    outcome: dict[str, object] = {}

    def finish(received: dict[str, str]) -> tuple[bool, str]:
        """Redeem the code and store the credential. Runs before the browser is answered."""
        # Kollate refuses some connects for reasons only it knows - no workspace yet, most
        # commonly. It says so on the redirect, so pass that on rather than making the person
        # watch a silent terminal for three minutes and guess.
        refused = printable(received.get("error") or "")
        if refused and received.get("state") == state:
            return False, refused + " Nothing was changed."

        if received.get("state") != state or not received.get("code"):
            return False, "Sign-in did not complete. Nothing was changed."

        api_base = safe_api_base(received.get("api") or "")
        if not api_base:
            return False, "Kollate did not say where to deliver to. Update Kollate and try again."

        # If this machine has connected before, name that connection so it is rotated rather
        # than duplicated - one laptop should be one row on the person's Connect page.
        request = {"code": received["code"], "redirect_uri": redirect_uri, "label": label}
        previous = (read_json(credentials_path(), {}).get("connection_id")
                    or read_json(os.path.join(shared_dir(), "credentials.json"), {}).get("connection_id"))
        if previous:
            request["connection_id"] = previous

        try:
            result = subprocess.run(
                [
                    "curl", "-s", "--max-time", "20",
                    "-X", "POST", f"{api_base}/functions/v1/connect-exchange",
                    "-H", "Content-Type: application/json",
                    "--data-binary", "@-",
                ],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                timeout=30,
                **NO_WINDOW,
            )
            issued = json.loads(result.stdout or "{}")
        except Exception:
            issued = {}

        if not issued.get("capture_token") or not issued.get("hook_secret"):
            return False, "Could not complete the connection. Nothing was changed."

        # Replace any previous credential in place, so connecting twice does not leave two
        # machines behind. Owner-only, and it lives in CLAUDE_PLUGIN_DATA so a plugin update
        # does not take it with it.
        #
        # Written to the shared location as well, because the terminal and the desktop app do
        # not agree on CLAUDE_PLUGIN_DATA. Connecting from one should not leave the other
        # silently uncaptured on the same machine, by the same person.
        credential = {
            "capture_token": issued["capture_token"],
            "hook_secret": issued["hook_secret"],
            "connection_id": issued.get("connection_id"),
            "endpoint": endpoint,
            "api_base": api_base,
        }
        # Remember which Claude profile connected, so a personal profile on the same
        # machine is left alone. Codex has one login per machine; nothing to remember.
        profile = claude_profile(this_session()) if host() != "codex" else {}
        if profile.get("org"):
            credential["claude_profile"] = profile
        for target in {credentials_path(), os.path.join(shared_dir(), "credentials.json")}:
            write_json_private(target, credential)
        enrolled_at()
        # Surface-accurate: connect usually runs in a terminal, but the plugin's own path
        # tells us which tool it belongs to, so a Codex user is not told "Claude Code".
        tool = tool_name()
        message = KMARK + f"Connected. New {tool} conversations on this Desktop will be saved to Kollate."
        if profile.get("org"):
            message += (f" Connected as {profile_label(profile)} - conversations under any other "
                        "Claude profile on this Desktop are not captured.")
        # The credential is now on disk, but a tool that is ALREADY running read its plugin
        # and credential at startup and will not pick this up until it restarts. This was the
        # exact miss: a user connected, saw "Connected", and nothing captured because nobody
        # said to reopen the app (16.09).
        if host() == "codex":
            message += (" Now fully quit and reopen your app so it starts capturing: the ChatGPT "
                        "desktop app must be quit from the system tray (Quit - closing the window "
                        "is not enough), or start a new Codex session. A session already running "
                        "will not pick this up until you do.")
        else:
            message += (" Start a new session to begin capturing - one already running will not "
                        "pick this up until you do.")
        blocked = capture_blocked("")
        if blocked:
            message += (f" WARNING: {blocked} on this Desktop, so nothing is captured yet - "
                        f"run {command('resume')} to actually start.")
        return True, message + install_statusline()

    # Chrome opens several speculative connections to a loopback redirect (preconnect) and
    # can replay the callback across them. A single-threaded server blocks on the first idle
    # preconnect socket for its whole timeout while the real /callback waits behind it - the
    # browser then sits on "connecting" for 30s+ and gives up (17.09: a Windows connect hung
    # for over a minute, net::ERR on the callback). The server below is threaded so every
    # connection is answered at once; this lock makes the one-time code redeem EXACTLY once,
    # so a duplicate callback cannot fail with "already used" and overwrite a success.
    redeem_lock = threading.Lock()
    redeemed: dict[str, object] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib naming
            parsed = urllib.parse.urlparse(self.path)
            # Browsers ask for /favicon.ico on any new origin, unbidden. Answering that as
            # though it were the callback would consume our one request and lose the real
            # one, so anything but the callback is turned away and we keep listening.
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return

            received = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            # Redeem BEFORE answering, and only once. The page is the only thing most people
            # read, so it must not say "connected" while the exchange is still ahead of it and
            # able to fail - the terminal they were told to walk away from would be the only
            # place that ever said otherwise.
            with redeem_lock:
                if "ok" not in redeemed:
                    try:
                        redeemed["ok"], redeemed["message"] = finish(received)
                    except Exception:
                        redeemed["ok"], redeemed["message"] = (
                            False, "Could not complete the connection. Nothing was changed.")
            ok, message = redeemed["ok"], redeemed["message"]

            body = done_page(ok, endpoint).encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
            except OSError:
                return  # a cancelled preconnect closed on us; the real one still lands
            # Signal the waiting main thread only after a full page has been delivered.
            outcome["ok"], outcome["message"] = ok, message

        def log_message(self, *args):  # keep the terminal clean
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.timeout = 30

    def serve_until_answered() -> None:
        deadline = time.time() + 300
        while "ok" not in outcome and time.time() < deadline:
            server.handle_request()  # returns on timeout too, which re-checks the deadline

    thread = threading.Thread(target=serve_until_answered, daemon=True)
    thread.start()

    url = (
        f"{endpoint}/connect-machine?redirect_uri={urllib.parse.quote(redirect_uri, safe='')}"
        f"&state={state}&label={urllib.parse.quote(label, safe='')}"
    )
    # Print the sign-in link FIRST and flush it, before the browser attempt and before the
    # 185s wait below. In the desktop app, connect runs as an agent tool-call after the user
    # clicks "Allow ... connect to the network and open the sign-in browser": the sandbox
    # cannot actually launch the user's browser (15.09: "I pressed allow but no browser
    # opened"), so the connect skill surfaces THIS line as a clickable link instead. Putting it
    # first (and flushing) means the user has something to click while the server waits. The
    # URL is made to be visited - it is not a secret. (30.08: a Windows user once sat in front
    # of "visit the link it provided" with no link anywhere; hence: always print it, up front.)
    print(f"{KMARK}Sign in to Kollate here:\n  {url}")
    sys.stdout.flush()
    try:
        webbrowser.open(url)
    except Exception:
        pass

    thread.join(timeout=185)
    print(outcome.get("message") or "Sign-in did not complete. Nothing was changed.")
    return 0 if outcome.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
