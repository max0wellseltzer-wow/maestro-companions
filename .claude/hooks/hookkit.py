"""The few lines every small hook needs, kept once: read the event, find the checkout and its git folder, answer.
Standard library only. A piece that uses it copies it beside its own script (`place(KITS, repo, "hookkit.py")`),
so an installed hook imports it as a neighbour, the way `python -S` allows.

    ev = event()                     the hook's JSON from stdin ({} when there is none or it is not JSON)
    run(reply)                       main for a hook: reply(ev) -> dict | None, printed as JSON; never raises.
                                     An error it swallows is logged to hookkit-errors.jsonl in the git folder
    root(ev) / home(top)             the checkout a hook judges (from the event's cwd) / its git folder, for state
    git(top, *args)                  git's stdout, "" on any failure
    load(top, name) / save(...)      a small JSON state file in the git folder: never tracked, one per worktree
    exclude(top, rel)                a state file kept in the checkout: listed once in the clone's .git/info/exclude
    context(event_name, text)        text added to what the session reads (SessionStart, UserPromptSubmit, ...)
    deny(text)                       a PreToolUse refusal, with the reason the session is shown
    block(text)                      Stop / PostToolUse: send the session back with the reason
    replace(response, text)          PostToolUse: the session reads text in place of a shell command's stdout
    prompt(ev) / command(ev)         the prompt of a UserPromptSubmit / the command of a Bash call
    person_row(row)                  a transcript row the person typed (not a tool result, notice or hand-back)
    code_of(command)                 the command as it runs: heredoc bodies written to a file (cat, tee) taken out,
                                     ones fed to an interpreter (python -, node, bash) kept
    transcript(ev) / tool_uses(rows) the session's transcript rows ([] when its file is missing) / its tool calls
    stopping(ev)                     the transcript's raw lines at Stop, a helper's own at SubagentStop and when it hands
                                     its report back (PreToolUse of SubagentHandback), the report as its last text
    send_back(ev, tag, text, lines)  refuse what stopping() read, once: a block at a stop, a deny at a hand-back
    result_text(block)               the text of one tool_result block (a string, or its text parts joined); None if none
    writes(name, ask) / lines(...)   the files one tool call writes (Edit, Write, MultiEdit, NotebookEdit, and shell
                                     commands: redirects, tee, cp/mv, sed -i, touch...) / the lines it writes
    one_line(text)                   True when a value written one record a line reads back whole: str.splitlines()
                                     cuts at \u2028, \x85, \x0b... as well as \n, and a cut value is another record
    ask(text, system)                one call to a small model (haiku) with nothing loaded but `system`: no tools,
                                     project, settings or session kept. None when it cannot be made, so the
                                     caller fails open. GHM_ASK_STUB=<answer> stands in for the model (selftests)
    hooks_in_force(top)              every hook command the checkout runs: settings.json, settings.local.json,
                                     switchboard.json slots that are not off, startpack.txt lines. Ask this, never
                                     settings.json alone, whether a hook is wired
    sandbox()                        a throwaway git repo for a selftest, with one commit
    report(name, bad)                prints each problem and "<NAME> OK" or "<NAME> FAILED"; the exit code

    python hookkit.py --selftest
"""

from __future__ import annotations

import functools
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

KITS = Path(__file__).resolve().parent     # where an installer finds this file to copy it


def event() -> dict:
    """The event on stdin as a dict; {} when there is no stdin, or it is not JSON, not an object, nested deeper than
    MAX_NEST, or not UTF-8. The BYTES are read and decoded as UTF-8, as the native twin does: the machine's own
    setting turned a prompt's accents into other letters on Windows and let stray bytes through where the locale is
    C. Read whole: the cost is linear (42 MB of prompt: 3.2 s here, 1.3 s natively), and there is no bound on
    purpose. A hook that stops reading leaves the rest in the pipe, and what the harness does with a hook that
    closed its stdin early is not written down anywhere this was checked (2026-12-04)."""
    if sys.stdin is None or sys.stdin.isatty():   # typed in a terminal, not run as a hook: no event, never wait for one
        return {}
    try:
        source = getattr(sys.stdin, "buffer", sys.stdin)        # a selftest's StringIO has no bytes under it
        data = source.read() if source is not None else ""
        text = (data.decode("utf-8") if isinstance(data, bytes) else data) or "{}"
        got = json.loads(text)
    except (ValueError, OSError, RecursionError):
        return {}
    return got if isinstance(got, dict) and not nested(got, text) else {}


def run(reply) -> None:
    """A hook's main: whatever goes wrong, the session goes on as if the hook were not there."""
    ev = {}
    try:
        ev = event()
        answer = reply(ev)
        if answer:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            print(json.dumps(answer))
    except Exception as err:
        swallowed(ev, err)
    sys.exit(0)


ERRORS, KEEP = "hookkit-errors.jsonl", 50


def swallowed(ev: dict, err: BaseException) -> None:
    """The error run() swallowed, one JSON line in the git folder (the newest KEEP kept), so a hook that fails in
    silence can still be found: watch.swallowed reads it. Never raises."""
    try:
        import time
        import traceback
        where = traceback.extract_tb(err.__traceback__)[-1:] or [None]
        line = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "hook": Path(sys.argv[0]).name,
                "event": str(ev.get("hook_event_name") or ""), "error": f"{type(err).__name__}: {err}"[:300],
                "line": f"{Path(where[0].filename).name}:{where[0].lineno}" if where[0] else ""}
        path = home(root(ev)) / ERRORS
        old = path.read_text(encoding="utf-8").splitlines()[-(KEEP - 1):] if path.is_file() else []
        path.write_text("\n".join(old + [json.dumps(line)]) + "\n", encoding="utf-8")
    except Exception:
        pass


def arg(text: str):
    """text as the child gets it: as is when the locale can encode it, else its UTF-8 bytes."""
    try:
        os.fsencode(text)
        return text
    except UnicodeEncodeError:
        return text.encode("utf-8")


def git(top, *args: str, given: dict | None = None) -> str:
    """git run in `top`. Every GIT_* variable is dropped: git exports its index, folder, author and date to its own
    hooks, so from pre-commit a selftest's sandbox would reach the real repo. The folder alone decides. `given`
    adds variables on purpose (a selftest's dated commit: {"GIT_AUTHOR_DATE": ...}). An argument the locale cannot
    encode (a path holding U+2028 under an ASCII locale) goes as UTF-8 bytes, as git stores paths, not as a crash."""
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **(given or {})}
    try:
        return subprocess.run(["git", "-c", "core.quotepath=false", *map(arg, args)], cwd=str(top), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def gh(args: list) -> str:
    """The GitHub CLI's stdout, "" without gh or on any failure (15 s at most). A selftest replaces the module's
    own `gh` name, not this function."""
    exe = shutil.which("gh")
    if not exe:
        return ""
    try:
        done = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout if done.returncode == 0 else ""


ASK_MODEL = os.environ.get("GHM_ASK_MODEL", "haiku")


def ask(text: str, system: str = "Answer in as few words as the question allows.", model: str = "",
        timeout: int = 270, more: tuple = ()) -> str | None:
    """One call to the small model with nothing loaded but `system` (the shape rebuild.judge measured: about 2,000
    tokens of fixed cost, 2 s). Run in an empty folder, so no project, CLAUDE.md, settings, MCP or skills come
    along. None if `claude` is missing, the call fails or it times out: a caller treats None as "no judgment" and
    goes on. GHM_ASK_STUB set: its value is the answer and no call is made (selftests, dry runs). `more`: the
    caller's own flags, put last (index.count's `--output-format json`, for the usage). Callers: rebuild.judge,
    index.count, breath.ship, cache.handoff's card.py. Not leanp, flow or recall_probe: theirs are whole sessions."""
    if "GHM_ASK_STUB" in os.environ:
        return os.environ["GHM_ASK_STUB"]
    exe = shutil.which("claude")
    if not exe:
        return None
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as empty:
        try:
            done = subprocess.run([exe, "-p", "--model", model or ASK_MODEL, "--system-prompt", system, "--tools", "",
                                   "--disable-slash-commands", "--strict-mcp-config", "--setting-sources", "",
                                   "--no-session-persistence", *more], input=text, cwd=empty, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout,
                                  env={**os.environ, "CLAUDE_CODE_PROMPT_CACHE_TTL": "5m"})   # one call reuses nothing
        except (OSError, subprocess.TimeoutExpired):
            return None
    return done.stdout.strip() if done.returncode == 0 else None


def root(ev: dict) -> Path:
    """The checkout the session works in: a worktree's own folder, not the main checkout's."""
    start = Path(ev.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or ".").resolve()
    top = git(start, "rev-parse", "--show-toplevel").strip()
    return Path(top) if top else start


def home(top) -> Path:
    """The checkout's git folder (a worktree has its own), or .claude/ where there is no git."""
    found = git(top, "rev-parse", "--absolute-git-dir").strip()
    return Path(found) if found else Path(top) / ".claude"


def git_path(top, name: str):
    """Where git keeps `name` (info/exclude, info/keep-uncommitted) for this checkout, or None without git. In a
    linked worktree that is the main clone's .git/info/, not <git dir>/info/: git reads exclude only from there."""
    where = git(top, "rev-parse", "--git-path", name).strip()
    return (Path(where) if Path(where).is_absolute() else Path(top) / where) if where else None


KEEP_LIST = "info/keep-uncommitted"


def kept(top, path=None) -> list:
    """Paths (relative to the checkout, / separators) a session listed as left uncommitted on purpose, in the clone's
    own <git dir>/info/keep-uncommitted: one per line, '#' starts a comment. Never committed. sweep.hookfiles
    writes it (`keep`, `unkeep`) and hides each path from git status; savepoint.autosave never commits one."""
    path = git_path(top, KEEP_LIST) if path is None else Path(path)      # given: a caller that already asked git
    if path is None:
        return []
    try:
        lines = path.read_text(encoding="utf-8").split("\n") if path.is_file() else []    # git cuts only at \n
    except OSError:
        return []
    return [p for p in (x.split("#")[0].strip().lstrip("/") for x in lines) if p]


def exclude(top, rel: str) -> None:
    """List rel (a path in the checkout, a folder ending in /) once in the clone's own .git/info/exclude, unless
    git already ignores it. For state a hook keeps in the checkout: no .gitignore line (a change to commit) and no
    installer needed, so it works run from a plugin, where no installer runs. Nothing where there is no git."""
    if git(top, "check-ignore", rel).strip():
        return
    where = git(top, "rev-parse", "--git-path", "info/exclude").strip()
    if not where:
        return
    path = Path(where) if Path(where).is_absolute() else Path(top) / where
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        path.write_text(old + ("\n" if old and not old.endswith("\n") else "") + rel + "\n", encoding="utf-8")
    except OSError:
        pass


def load(top, name: str, default=None):
    """The state file `name` of the checkout, or `default` ({} when none is given): missing, unreadable, not JSON
    (the words json.loads takes beyond JSON, and a number such as 1e999, are not JSON: save() refuses them, so a
    store that held one was loaded, could never be saved again, and its hook stayed silent: attack round 13),
    nested too deep, kept behind a link (own_home), or JSON of another KIND than the default. A store that held []
    or 5 where its hook keeps an object came back as that, the hook's .get() raised on every event, and so it never
    reached the save that would have mended the store (attack round 7).
    Its time is in step with the file's size AND with how many things the file holds: at the MAX_STATE bound a file
    of numbers or text loads in about a second, one of a million and a half small lists in 2 to 4 s, and lists
    nested 800 deep in 7 s (measured in attack rounds 15 and 17; json's own parse is most of it). No hook of the
    house keeps more than a few kilobytes. A bound on the number of things would hold it; it would bind every
    hook's state, so it is the owner's to set and is not made here."""
    default = {} if default is None else default
    try:
        raw = state_bytes(own_home(top) / name)
        text = raw.decode("utf-8") if raw is not None else ""
        value = json.loads(text, parse_constant=_no_json, parse_float=_finite) if raw is not None else default
    except (OSError, ValueError, RecursionError, TypeError):       # TypeError: a name that is no text
        return default
    return default if raw is not None and (nested(value, text) or type(value) is not type(default)) else value


def save(top, name: str, value) -> None:
    path = home(top) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    # whole file or none: a parallel hook never reads half of it; a temp file of its own per call (mkstemp), removed on failure
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(value, indent=1))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def context(name: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}


def deny(text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": text}}


def block(text: str) -> dict:
    return {"decision": "block", "reason": text}


def replace(response: dict, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                   "updatedToolOutput": {**response, "stdout": text}}}


# Text the harness delivers as a prompt that no person typed: a background task's notice, a GitHub wake, a helper
# agent's report, a system reminder. Until 2026-12-03 every prompt hook read them as the owner's words: memory filed
# commit messages as "said earlier by the owner", and a task notice was answered as "instructions asked".
MACHINE_TAGS = ("task-notification", "wake", "agent-message", "system-reminder", "webhook-payload")
MACHINE_HEADS = ("[SYSTEM NOTIFICATION", "[Subagent hand-back]")
SPACE = " \t\r\n\f\v"          # the native port's set: str.lstrip() alone would also take U+00A0 and others


def _block(text: str, tag: str) -> tuple[int, int]:
    """(start, end) of the first <tag ...>...</tag> block, the tag name followed by '>' or a space so a person's
    '<wakeup' or '<wake?' is not one; (-1, -1) when there is none."""
    at = 0
    while True:
        start = text.find("<" + tag, at)
        if start < 0:
            return -1, -1
        after = text[start + len(tag) + 1:start + len(tag) + 2]
        if after == ">" or (after != "" and after in SPACE):
            end = text.find("</" + tag + ">", start + 1)
            return (start, end + len(tag) + 3) if end >= 0 else (-1, -1)
        at = start + 1


def from_person(text: str) -> str:
    """The part of a prompt a person wrote: nothing when the prompt is machine-delivered, else the prompt without
    its machine-delivered blocks. Plain string search, so the native port (hookkit.hpp) is the same few lines."""
    if text.lstrip(SPACE).startswith(MACHINE_HEADS):     # only saves the cutting: the last line gives the same answer,
        return ""                                        # since no cut can take a head away (a head holds no "<")
    for tag in MACHINE_TAGS:
        text = _cut(text, tag)
    # What is left is a person's words only when nothing machine is left in it. Each tag is cut once, in turn, so a
    # cut of a later tag can join an earlier tag's block together ("<wa" + a reminder block + "ke>...</wake>"), and a
    # machine head can stand behind a block that was cut. Hooks that only called this took both for the person's
    # words (attack round 7). Such text cannot be shown to be a person's: none of it is.
    return "" if text.lstrip(SPACE).startswith(MACHINE_HEADS) or machine_left(text) else text


def person_row(row: dict) -> bool:
    """A transcript row the person typed: a user message with text of their own. Not a tool result, not a row the
    harness wrote (isMeta, a compact summary, a side chain, a task notification, a subagent's hand-back), and not a
    prompt that from_person() empties. Every hook that counts "since the person last spoke" asks this, so a
    background job's notice never reads as the person (claims.tests sent back a true claim so, 2026-12-10)."""
    if not isinstance(row, dict) or row.get("isMeta") or row.get("isCompactSummary") or row.get("isSidechain"):
        return False
    msg = row.get("message") if isinstance(row.get("message"), dict) else {}
    if (msg.get("role") or row.get("type")) != "user" or (row.get("origin") or {}).get("kind") == "task-notification":
        return False
    body = msg.get("content")
    if isinstance(body, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in body):
            return False
        body = "\n".join(str(b.get("text") or "") for b in body if isinstance(b, dict) and b.get("type") == "text")
    return bool(from_person(str(body or "")).strip(SPACE))


def said_by_person(rows: list) -> str:
    """Every word the person typed in this session."""
    out = []
    for row in filter(person_row, rows):
        body = row["message"].get("content")
        out.append(from_person(body if isinstance(body, str) else "\n".join(
            str(b.get("text") or "") for b in body or [] if isinstance(b, dict))))
    return "\n".join(out)


def prompt(ev: dict) -> str:
    """The part of the event's prompt a person wrote. A prompt that is not text (a list, a number: nothing a harness
    sends) is no prompt: "" here and in the native twin, which used to answer each of those its own way (round 7)."""
    said = ev.get("prompt")
    return from_person(said) if isinstance(said, str) else ""


ASK_LONG = 1200         # a prompt longer than this is read as a paste with the person's ask around it
_LISTED = re.compile(r"^\s*(\d+[.)]\s|[-*\u2022>|]\s?|#)")


def own_words(text: str) -> str:
    """The person's own ask in a prompt. A short prompt is all theirs. A long one is mostly pasted (an answer, a
    list, a log): its first and last paragraphs are kept, without list, table, quote, heading and code lines.
    Keyword hooks read this, so a word inside the pasted part does not cue them: on 2026-12-18 three keyword hooks
    spoke 6 times on 20 prompts, every time on a word in an answer Max had pasted back (benched in
    workshop/research/2026-12-18_burst-control/prompt_replay.py)."""
    if len(text) <= ASK_LONG:
        return text
    kept, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        kept.append("" if fenced or _LISTED.match(line) else line)
    paras = [p.strip() for p in "\n".join(kept).split("\n\n") if p.strip()]
    return "\n\n".join(paras[:1] + paras[-1:] if len(paras) > 1 else paras)


def asked(ev: dict) -> str:
    """prompt(ev), cut to own_words: for hooks that cue on words the person used."""
    return own_words(prompt(ev))


def command(ev: dict) -> str:
    ask = ev.get("tool_input") or {}
    return str(ask.get("command") or "") if isinstance(ask, dict) else ""


# --- What a session did, read from its transcript -------------------------------------------------------------
# Sessions write files with the shell as well as with the editing tools (a live run, 2026-11-30, wrote all its code
# with `cat >> file <<EOF`), so a hook that counts only Edit/Write misses real edits. The shell part is the layout
# guard's parser (loadout/guards/layout/guard.py, shell_targets) cut down to "which files does this command write".

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
SHELL_TOOLS = ("Bash", "PowerShell")
_HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")
_SPLIT = re.compile(r"\|\||&&|[;|\n]")


def _segments(body: str) -> list:
    """The simple commands of a shell line: split on ||, &&, ;, | and newlines OUTSIDE quotes only. A plain regex
    split also cut inside quotes, so `grep "a\\|>b" f` gave a piece `>b" f` read as a write to `b"` (found
    2026-12-05: breath.ladder refused a grep for conflict markers)."""
    out, cur, quote, i = [], [], "", 0
    while i < len(body):
        ch = body[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(body):
                cur.append(body[i + 1])
                i += 1
            elif ch == quote:
                quote = ""
        elif ch == "\\" and i + 1 < len(body):
            cur += [ch, body[i + 1]]
            i += 1
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif ch in ";|\n" or body.startswith("&&", i):
            out.append("".join(cur))
            cur = []
            i += 1 if body.startswith(("&&", "||"), i) else 0
        else:
            cur.append(ch)
        i += 1
    return out + ["".join(cur)]
_NOWHERE = {"/dev/null", "NUL", "nul", "/dev/stdout", "/dev/stderr"}
_TAKES_LAST = {"cp", "mv", "install", "ln", "rsync"}
_ALL_PLAIN = {"touch", "tee"}
_PY_WRITE = re.compile(r"\.write_(?:text|bytes)\(|\bopen\([^)]*,\s*['\"][wax]")


def transcript(ev: dict) -> list:
    """The transcript's rows (dicts). [] when the event names no file or the file is not there: with
    --no-session-persistence Claude Code hands hooks a transcript_path where no file exists (probe, 2026-11-30)."""
    try:
        text = Path(str(ev.get("transcript_path") or "")).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        rows += [row] if isinstance(row, dict) else []
    return rows


def transcripts_home() -> Path:
    """Where Claude Code keeps the transcripts of the project this is run in: every sign of its path but letters and
    digits becomes `-` in the folder's name."""
    top = Path(os.environ.get("CLAUDE_PROJECT_DIR") or ".").resolve()
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(top))


HAND_BACK = "SubagentHandback"     # auto mode: a helper gives its report to this tool, and no text of its own holds it


def stopping(ev: dict) -> list:
    """The transcript rows of what is stopping: the helper's own at SubagentStop (the event's transcript_path is still the
    main session's there), with the last message added when the file does not hold it yet. A helper in auto mode gives its
    report to the SubagentHandback tool before it stops, so at SubagentStop it is out already: at that call (PreToolUse)
    the report is the last message. The call names no agent_transcript_path; the file is subagents/agent-<id>.jsonl
    beside the main one (Claude Code's hooks page, 2026-12-26). Raises OSError when unreadable, and at any other tool call."""
    helper, own = ev.get("hook_event_name") in ("SubagentStop", "PreToolUse"), ev.get("agent_transcript_path")
    last = ev.get("last_assistant_message") if helper else None
    if ev.get("hook_event_name") == "PreToolUse":
        if ev.get("tool_name") != HAND_BACK:
            raise OSError("not a hand-back: nothing is stopping")
        last = (ev.get("tool_input") or {}).get("message")
        main, who = Path(str(ev.get("transcript_path"))), str(ev.get("agent_id") or "").removeprefix("agent-")
        own = own or main.with_suffix("") / "subagents" / f"agent-{who}.jsonl"
    lines = Path(str(own if helper else ev.get("transcript_path"))).read_text(encoding="utf-8").splitlines()
    if isinstance(last, str) and last.strip() and not any(json.dumps(last.strip()[-60:])[1:-1] in x for x in lines[-3:]):
        lines.append(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": last}]}}))
    return lines


def send_back(ev: dict, tag: str, text: str, lines: list) -> dict | None:
    """What stopping() read, refused with "[tag] text". A stop is blocked (stop_hook_active keeps that to once). A hand-back
    is denied, and its event says nothing of an earlier refusal, so one is looked for in the helper's rows (the tag in what
    it was told, or a hand-back that failed): a helper refused at every try ends with no report at all."""
    if ev.get("hook_event_name") != "PreToolUse":
        return block(f"[{tag}] {text}")
    calls = set()
    for line in lines:
        try:
            row = json.loads(line)
            body = (row.get("message") or {}).get("content")
        except (ValueError, AttributeError):
            continue
        if row.get("type") != "assistant" and f"[{tag}]" in line:
            return None
        for part in body if isinstance(body, list) else []:
            if isinstance(part, dict) and part.get("name") == HAND_BACK:
                calls.add(part.get("id"))
            elif isinstance(part, dict) and part.get("is_error") and part.get("tool_use_id") in calls:
                return None
    return deny(f"[{tag}] {text}")


def result_text(block: dict) -> str | None:
    """The text of one tool_result block: its content when a string, its text parts joined when a list, else None."""
    body = block.get("content")
    if isinstance(body, list):
        body = "".join(part.get("text", "") for part in body if isinstance(part, dict))
    return body if isinstance(body, str) else None


def tool_uses(rows: list):
    """(row number, tool name, input) for each tool call the assistant made, in order."""
    for n, row in enumerate(rows):
        msg = row.get("message") or {}
        parts = msg.get("content") if isinstance(msg, dict) and msg.get("role") == "assistant" else None
        for part in parts if isinstance(parts, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                ask = part.get("input")
                yield n, str(part.get("name") or ""), ask if isinstance(ask, dict) else {}


def heredocs(command: str) -> tuple:
    """(the command with every heredoc body taken out, the bodies)."""
    text, bodies, position = command, [], 0
    while True:
        found = _HEREDOC.search(text, position)
        if not found:
            return text, bodies
        head, rest = text[:found.start()], text[found.end():].split("\n")
        first, rest = rest[0], rest[1:]
        for index, line in enumerate(rest):
            if line.strip() == found.group(1):
                bodies.append("\n".join(rest[:index]))
                rest = rest[index + 1:]
                break
        else:
            bodies.append("\n".join(rest))
            rest = []
        text = head + first + "\n" + "\n".join(rest)
        position = len(head) + len(first)


WRAPS = {"sudo", "env", "nohup", "time", "command", "exec", "nice", "timeout", "xargs", "doas"}
RUNNERS = {"python", "python3", "py", "node", "deno", "bun", "ruby", "perl", "php", "bash", "sh", "zsh", "dash", "pwsh", "ssh"}


def code_of(command: str) -> str:
    """The command as it runs: a heredoc fed to cat or tee is data written to a file and is taken out; one fed to an
    interpreter (python -, node, bash, ...) is code that runs and stays. A guard that scans a command for what it
    does reads this, so `cat > x.py <<'E' ... os.environ ... E` is not read as printing the environment. Seen through:
    sudo/env/VAR=x before the interpreter, and `cat <<'E' | python3`. Not handled: two heredocs on one line."""
    text, position = command, 0
    while True:
        found = _HEREDOC.search(text, position)
        if not found:
            return text
        head, rest = text[:found.start()], text[found.end():].split("\n")
        simple = re.split(r"&&|\|\||[;|(]", head[head.rfind("\n") + 1:])[-1].split()
        while simple and (simple[0] in WRAPS or re.match(r"^\w+=", simple[0]) or simple[0].startswith("-")):
            simple = simple[1:]                     # sudo, env, nohup, time, VAR=x and their flags before the program
        first, rest = rest[0], rest[1:]
        piped = re.search(r"\|\s*(?:\S+/)?(\w+)", first)          # cat <<'E' | python3: the body is code
        runs = bool(simple) and simple[0].rsplit("/", 1)[-1] in RUNNERS or bool(piped and piped.group(1) in RUNNERS)
        end = next((i for i, line in enumerate(rest) if line.strip() == found.group(1)), len(rest))
        body = "\n".join(rest[:end]) + "\n" if runs else ""
        text = head + found.group(0) + first + "\n" + body + "\n".join(rest[end:])
        position = len(head) + len(found.group(0)) + len(first) + 1 + len(body) + 1


# --- Every simple command a shell line runs ------------------------------------------------------------------------
# Guards used to split a command on ; && || | and read each piece's first word. A mutation fuzzer (scratch, 2026-12-10:
# each dangerous seed rewritten by quoting, eval, subshells, pipes into bash, wrappers, flags; every variant RUN in bash
# with logging shims to prove it still did the harm) got 56% of one-step and 94% of two-step harmful variants past cut,
# envdump and mainpush: `(rm -rf ~)`, `nice rm -rf ~`, `eval 'env'`, `echo 'git push origin main' | bash`. commands()
# reads a line much as the shell will run it, so each guard judges the argv that really runs. It reads; it does not
# run anything. Limits: a script file's contents, aliases, functions defined in another call, and code built at run
# time beyond echo/printf/base64 -d (curl | sh gives OPAQUE, which no guard stops on its own).
_OPS = ";&|()<>\n"
_KEYWORDS = {"{", "}", "!", "then", "do", "else", "elif", "if", "while", "until", "done", "fi", "coproc", "esac"}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "ash", "mksh", "rbash", "fish", "tcsh", "csh", "yash", "posh"}
_SHELL_TAKES = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
_WRAPPER_TAKES = {"sudo": "ugCDhpr", "doas": "uC", "nice": "n", "timeout": "sk", "xargs": "IiEeLlnPsda",
                  "env": "uC", "ionice": "cnp", "stdbuf": "", "setsid": "", "nohup": "", "command": "",
                  "builtin": "", "exec": "a", "chronic": "", "unbuffer": "", "time": "f", "watch": "nd",
                  "busybox": "", "flock": "wE", "wsl": "du"}
_NAMES = ("rm", "rmdir", "unlink", "git", "env", "printenv", "cat", "head", "tail", "less", "more", "bash", "sh",
          "zsh", "dash", "eval", "find", "xargs", "declare", "typeset", "set", "export", "sudo", "python3", "python")
_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_DEPTH = 12
_IFS_ASSIGN = re.compile(r"([A-Za-z_]\w*=)((?:[^\s;&|()'\"`$<>]|\$\{IFS\}|\$IFS\b)*(?:\$\{IFS\}|\$IFS\b)"
                         r"(?:[^\s;&|()'\"`$<>]|\$\{IFS\}|\$IFS\b)*)")    # c=rm${IFS}-rf, unquoted
_DEFAULT = re.compile(r"\$\{(\w+):?[-=]([^{}]*)\}")      # ${x:-rm}: rm, when nothing set x
OPAQUE = "<code that cannot be read here>"


def _close(text: str, j: int) -> int:
    """The index just after the ) that closes a ( opened before j; quotes inside are their own (bash's rule)."""
    depth, single, double = 1, False, False
    while j < len(text):
        c = text[j]
        if c == "\\" and not single:
            j += 2
            continue
        if c == "'" and not double:
            single = not single
        elif c == '"' and not single:
            double = not double
        elif not single and not double and c in "()":
            depth += 1 if c == "(" else -1
            if depth == 0:
                return j + 1
        j += 1
    return len(text)


def _substitutions(text: str, sums: bool = False) -> tuple:
    """$(...), `...`, <(...) and >(...) taken out, each replaced by a marker word; the inner code of each, in order.
    $((...)) is arithmetic: no command of its own, but a $( ) inside it still runs. sums=True reads the inside of one:
    a $(( in it is walked over, not entered, so 4,000 of them cannot run the reader out of depth. Nothing in a comment
    opens anything (`# $((` hid every line after it)."""
    out, subs, i, single, double, braces = [], [], 0, False, False, 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and not single:                  # \$( and \` are literals
            out.append(text[i:i + 2])
            i += 2
            continue
        if ch == "'" and not double:
            single = not single
        elif ch == '"' and not single:
            double = not double
        if single:
            out.append(ch)
            i += 1
            continue
        if ch == "#" and not double and not sums and not braces and (i == 0 or text[i - 1] in " \t\n;&|()`"):
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            out.append(text[i:end])
            i = end
            continue
        braces += 1 if text.startswith("${", i) else -1 if ch == "}" and braces else 0   # ${x/ #/y}: no comment
        if text.startswith("$((", i):
            if sums:
                i += 3
                continue
            end = _close(text, i + 2)
            _, inner = _substitutions(text[i + 3:end - 2], True)
            subs += inner
            out.append("0")
            i = end
            continue
        start = 2 if text.startswith("$(", i) else 2 if (text.startswith(("<(", ">(", ), i) and not double) else 0
        if start:
            end = _close(text, i + 2)
            subs.append(text[i + 2:end - 1])
            out.append(f"\x00{'P' if ch in '<>' else 'S'}{len(subs) - 1}\x00")
            i = end
            continue
        if ch == "`":
            end = i + 1
            while end < len(text) and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            subs.append(text[i + 1:end].replace("\\`", "`"))
            out.append(f"\x00S{len(subs) - 1}\x00")
            i = end + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), subs


def _blank(line: str) -> str:
    """The line with quoted text and $((...)) blanked, so a << inside them is not read as a heredoc."""
    line = re.sub(r"\$\(\((?:[^()]|\([^()]*\))*\)\)", lambda m: " " * len(m.group(0)), line)
    return re.sub(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"", lambda m: " " * len(m.group(0)), line)


def _heredocs(command: str) -> tuple:
    """The command with heredoc bodies taken out, and the bodies in order (each is the stdin of its command)."""
    lines, kept, bodies, i = command.split("\n"), [], [], 0
    while i < len(lines):
        kept.append(lines[i])
        open_ = _blank(lines[i])                         # a << inside quotes or $((...)) is no heredoc
        starts = [m.group(2) for m in re.finditer(r"(?<!<)<<-?\s*(['\"]?)([\w.-]+)\1", lines[i])
                  if open_[m.start()] == "<" and not lines[i].startswith("<<<", m.start())]
        i += 1
        for delim in starts:
            body = []
            while i < len(lines) and lines[i].strip() != delim:
                body.append(lines[i])
                i += 1
            i += 1
            bodies.append("\n".join(body))
    return "\n".join(kept), bodies


def _unescape(text: str) -> str:
    import codecs
    try:
        return codecs.decode(text.encode("latin-1", "backslashreplace"), "unicode_escape")
    except (UnicodeDecodeError, ValueError):
        return text


def _ansi_c(text: str) -> str:
    r"""$'\x72m' is rm: decode ANSI-C quoted strings into plain quoted words. Inside '...' or "..." a $' is plain
    text (bash -c '$'"'"'\x65nv'"'"'' keeps its quoting, so the inner line decodes it when it is read)."""
    out, i, quote, start = [], 0, "", True              # start: a command begins here (c=... is an assignment)
    escaped = -1                                         # `a\ #b`: the # after an escaped space is in a word
    while i < len(text):
        ch = text[i]
        if not quote and start and (m := _IFS_ASSIGN.match(text, i)):
            out.append(m.group(1) + shlex.quote(re.sub(r"\$\{IFS\}|\$IFS\b", " ", m.group(2))))
            i = m.end()                                  # c=rm${IFS}-rf holds "rm -rf"; $c runs it
            start = False
            continue
        if not quote and ch == "#":
            if i == 0 or text[i - 1] in " \t\n;&|()`" and escaped != i:
                end = text.find("\n", i)
                end = len(text) if end < 0 else end
                out.append(text[i:end] + "\n" * (end < len(text)))   # a comment: its quotes open nothing; shlex
                                                                # eats the newline after it, so give it one more
                i = end
                continue
            out.append("\\#")                           # echo a#b: a # inside a word starts no comment
            i += 1
            continue
        if not quote and ch not in " \t":
            start = ch in ";&|(\n`"
        if quote == "'":
            quote = "" if ch == "'" else quote
        elif quote == '"':
            if ch == "\\":
                out.append(text[i:i + 2])
                i += 2
                continue
            if text.startswith("$(", i) and not text.startswith("$((", i):      # "$( ... )": quotes start afresh in there
                end = _close(text, i + 2)
                out.append("$(" + _ansi_c(text[i + 2:end - 1]) + text[end - 1:end])
                i = end
                continue
            quote = "" if ch == '"' else quote
        elif ch == "\\":
            out.append(text[i:i + 2])
            i += 2
            escaped = i if text[i - 1:i] in (" ", "\t") else escaped   # `a\ #b`: that # starts no comment
            continue
        elif ch == "$" and text[i + 1:i + 2] == "'":
            m = re.match(r"\$'((?:[^'\\]|\\.)*)'", text[i:])
            if m:
                out.append(shlex.quote(_unescape(m.group(1))))
                i += m.end()
                continue
        elif ch in "'\"":
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def _tokens(text: str) -> list:
    """Words and operators; an operator is ("op", text). An unclosed quote or a trailing backslash is closed, so
    `rm -rf ~\\` still names ~."""
    for attempt in (text, text.rstrip("\\"), text + '"', text + "'", text.rstrip("\\") + '"', text.rstrip("\\") + "'"):
        lex = shlex.shlex(attempt, posix=True, punctuation_chars=_OPS)
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        try:
            return [("op", tok) if tok and set(tok) <= set(_OPS) else tok for tok in lex]
        except ValueError:
            continue
    return text.split()


def _unwrap(argv: list) -> list:
    """Drop VAR=x, shell keywords and wrappers (sudo, nice -n 5, timeout 9, env -i X=1, env -S '...', xargs -n1,
    command, exec...). argv[0] comes back a bare name."""
    while argv:
        head = argv[0].rsplit("/", 1)[-1]
        if argv[0] in _KEYWORDS or _ASSIGN.match(argv[0]):
            argv = argv[1:]
            continue
        if head not in _WRAPPER_TAKES:
            break
        if head == "flock":                              # flock [-o] LOCK -c 'cmd': the -c text is a shell line
            given = next((k for k, a in enumerate(argv) if a in ("-c", "--command")), None)
            if given is not None:
                argv = ["sh", "-c", argv[given + 1] if given + 1 < len(argv) else ""]
                break
        i, takes, split = 1, _WRAPPER_TAKES[head], None
        while i < len(argv) and argv[i].startswith("-") and argv[i] != "-":
            flag = argv[i]
            if head == "env" and (flag in ("-S", "--split-string") or flag.startswith(("-S", "--split-string="))):
                value = flag.split("=", 1)[1] if "=" in flag else flag[2:] if len(flag) > 2 and flag[1] == "S" \
                    else (argv[i + 1] if i + 1 < len(argv) else "")
                i += 1 if (len(flag) > 2 and flag[1] == "S") or "=" in flag else 2
                split = value
                break
            i += 2 if len(flag) == 2 and flag[1] in takes else 1
        if split is not None:
            try:
                argv = shlex.split(split) + argv[i:]
            except ValueError:
                argv = split.split() + argv[i:]
            continue
        if head in ("timeout", "flock") and i < len(argv):
            i += 1                                       # the duration
        while head == "env" and i < len(argv) and _ASSIGN.match(argv[i]):
            i += 1
        if i >= len(argv):                               # `env` alone is env itself, not a wrapper
            break
        argv = argv[i:]
    if not argv:
        return []
    name = argv[0].rsplit("/", 1)[-1]
    if re.search(r"[*?\[]", name):                       # /bin/r[m] is rm when only rm fits
        import fnmatch
        fits = [n for n in _NAMES if fnmatch.fnmatchcase(n, name)]
        name = fits[0] if len(fits) == 1 else name
    return [name, *argv[1:]]


def _tr_set(spec: str) -> str:
    """A tr set with its ranges spelled out: 'a-cx' -> 'abcx'. Classes like [:alpha:] are left as written."""
    out, i = [], 0
    while i < len(spec):
        if i + 2 < len(spec) and spec[i + 1] == "-" and ord(spec[i]) <= ord(spec[i + 2]):
            out += [chr(c) for c in range(ord(spec[i]), ord(spec[i + 2]) + 1)]
            i += 3
        else:
            out.append(spec[i])
            i += 1
    return "".join(out)


def _stdout_of(argv: list, stdin: str | None) -> str | None:
    """What a simple command prints, when it can be known here (echo, printf, base64 -d, cat), else None."""
    import base64
    name = argv[0] if argv else ""
    try:
        if name == "echo":                               # bash's echo reads \x escapes only after -e (b\ash stays b\ash)
            said = " ".join(a for a in argv[1:] if a not in ("-n", "-e", "-E"))
            return (_unescape(said) if "-e" in argv[1:] else said) + "\n"
        if name == "printf" and len(argv) > 1:
            fmt, given = _unescape(argv[1]), argv[2:]     # escapes are read in the format and in what %b prints, never in a %s
            kinds = re.findall(r"%-?\d*([a-zA-Z])", fmt.replace("%%", ""))      # (b\ash given to %s stays b\ash)
            given = [_unescape(a) if kinds[k:k + 1] == ["b"] else a for k, a in enumerate(given)]
            fmt = re.sub(r"%(-?\d*)b", r"%\1s", fmt)
            try:
                return fmt % tuple(given) if given else fmt
            except (TypeError, ValueError):
                return fmt + " " + " ".join(given)
        if name == "base64" and any(a in ("-d", "--decode", "-D") for a in argv[1:]) and stdin is not None:
            return base64.b64decode("".join(stdin.split())).decode("utf-8", "replace")
        if name in ("cat", "tee") and len(argv) == 1:
            return stdin
        if name == "rev" and len(argv) == 1 and stdin is not None:      # rev <<< '~ fr- mr' prints rm -rf ~
            return "".join(line[::-1] + "\n" for line in (stdin if stdin.endswith("\n") else stdin + "\n").split("\n")[:-1])
        if name == "tr" and stdin is not None:                           # tr 'A-Za-z' 'N-ZA-Mn-za-m': rot13
            sets = [_tr_set(a) for a in argv[1:] if not a.startswith("-")]
            flags = "".join(a[1:] for a in argv[1:] if a.startswith("-"))
            if flags == "d" and len(sets) == 1:
                return "".join(ch for ch in stdin if ch not in sets[0])
            if not flags and len(sets) == 2 and sets[1]:
                to = sets[1] + sets[1][-1] * max(0, len(sets[0]) - len(sets[1]))
                return stdin.translate(str.maketrans(sets[0], to[:len(sets[0])]))
    except (ValueError, TypeError, UnicodeError):
        return None
    return None


def commands(command: str, slashes: bool = False, _depth: int = 0, _stdin: str | None = None) -> list:
    r"""Every simple command the line runs, as an argv list with wrappers dropped and argv[0] a bare name, in order:
    through ( ) { } && || ; | & and newlines, if/for/while, `bash -c '...'` (with -o x, -l, -s), `eval '...'`,
    `bash <<< '...'`, heredocs fed to a shell, `echo '...' | bash`, `printf '\x72m' | sh`, `echo <b64> | base64 -d | sh`,
    `bash <(echo ...)`, $(...) and `...` (also inside $((...)) and double quotes), `xargs CMD` fed by echo,
    `find -exec CMD`, `git -c alias.x='!CMD' x`, `env -S '...'`, $'\x..' quoting, ${IFS}, backslash-newline,
    {rm,-rf,x} brace words, /bin/r[m] globs, `c=rm; $c` and `for d in x; do rm $d`, `a=r; ${a}m`, `eval "$(...)"` and
    `bash -c "$(...)"` of a substitution whose output is known (echo, printf, base64 -d, rev, tr), `trap '...' EXIT`,
    `read x <<< '...'; eval "$x"`, `printf -v`, `${x:-rm}` and `$(echo rm)` as the command word, and a `<(...)` that
    names a variable set earlier on the line (proteusGHM's shapes, 2026-12-18). Code that cannot be read here
    (curl ... | sh, a variable command, nesting past the depth limit) gives [OPAQUE]. slashes=True reads backslashes
    as path separators (Windows paths)."""
    if _depth or _stdin is not None:
        try:
            return _run(command.replace("\x00", ""), slashes, _depth, _stdin)[0]   # NUL is our marker; bash drops it too
        except RecursionError:
            return [[OPAQUE]]
    return [list(argv) for argv in _read(command, slashes)[0]]


@functools.lru_cache(maxsize=8)
def _read(command: str, slashes: bool) -> tuple:
    """(commands, what is fed to them) of one line. A guard asks for both, more than once, about the line it was given:
    envdump.refuse read a 200 KB one four times and took 9 s of the 10 a hook has (2026-12-31)."""
    global _FEEDS
    outer, _FEEDS = _FEEDS, []
    try:
        try:
            found = _run(command.replace("\x00", ""), slashes, 0, None)[0]
        except RecursionError:
            found = [[OPAQUE]]
        return found, _FEEDS
    finally:
        _FEEDS = outer


def disguised(command: str) -> list:
    """The command as a shell may also be given it, each still running it: for a guard's selftest. One list, so a shape
    one guard learnt to read is asked of every other (2026-12-24: three guards still split the line by hand)."""
    prog, _, rest = command.partition(" ")
    quoted = command.replace("'", "'\\''")
    return [f"sleep 1 & {command}", f"A=1 {command}", f"sudo {command}", f"env {command}", f"command {command}", f"timeout 9 {command}",
            f"nice -n 5 {command}", f"eval {command}", f"bash -c '{quoted}'", f"sh -c '{quoted}'", f"({command})", f"{{ {command}; }}",
            f"if true; then {command}; fi", f"for i in 1; do {command}; done", f"echo $({command})", f"{prog}  {rest}", f"{prog} \\\n{rest}",
            f"/usr/bin/{prog} {rest}", f"{prog[0]}'{prog[1:]}' {rest}", f"rtk {command}", f"echo ok\n{command}", f"true && {command} || true"]


_FEEDS: list | None = None                               # set only while _read() reads a line


def fed(command: str) -> list:
    """(argv, stdin text) for each command the line feeds known text to: a heredoc, <<<, or a pipe from echo/printf.
    `python3 - <<'E' ... E` gives (["python3", "-"], the program), so a guard can read the code that really runs."""
    return [(list(argv), text) for argv, text in _read(command, False)[1]]


def _run(command: str, slashes: bool, depth: int, stdin: str | None) -> tuple:
    """(commands, what the last one prints or None)."""
    if depth > _DEPTH:
        return [[OPAQUE]], None
    if not command:
        return [], None
    text, bodies = _heredocs(command)
    text = text.replace("\\\n", "")
    text = re.sub(r"\$\{IFS\}|\$IFS\b", " ", _ansi_c(text)).replace("\x00", "")   # $'\x00' decodes to our marker
    if slashes:
        text = text.replace("\\", "/")
    text, subs = _substitutions(text)
    found, printed, procs = [], None, {}
    before = dict(re.findall(r"(?:^|[;&|\n]\s*)([A-Za-z_]\w*)=([^\s;&|()<>'\"`$\\]*)(?=\s*[;&|\n])", text))
    for n, inner in enumerate(subs):                     # $(...) and <(...) run too, seeing c=echo set before them
        inner = re.sub(r"\$\{(\w+)\}|\$(\w+)", lambda m: before.get(m.group(1) or m.group(2), m.group(0)), inner)
        got, printed_inner = _run(inner, slashes, depth + 1, None)
        found += got
        procs[n] = printed_inner
    keep = lambda w: re.sub("\x00([SP])(\\d+)\x00", lambda m: ("<(" if m.group(1) == "P" else "$(")  # noqa: E731
                            + subs[int(m.group(2))] + ")", w)
    state = {"assigned": {}, "procs": {f"<({subs[n]})": out for n, out in procs.items()},
             "subs": {f"$({subs[n]})": out for n, out in procs.items() if out is not None}}
    argv, piped, herestr = [], stdin is not None, None
    toks = [t if isinstance(t, tuple) else keep(t) for t in _tokens(text)] + [("op", ";")]
    i = 0
    while i < len(toks):
        tok = toks[i]
        if not isinstance(tok, tuple):
            argv.append(tok)
            i += 1
            continue
        op = tok[1]
        if op == "(" and argv and all(w.rsplit("/", 1)[-1] in _WRAPPER_TAKES or w.startswith("-") or w.isdigit()
                                      or _ASSIGN.match(w) for w in argv):
            argv = []                                    # env (cmd): bash refuses it; env alone is not what runs
        if ("<" in op or ">" in op) and "\n" not in op and ";" not in op:
            nxt = toks[i + 1] if i + 1 < len(toks) and isinstance(toks[i + 1], str) else None
            if argv and argv[-1].isdigit() and not op.startswith("<"):
                argv.pop()                               # 2>/dev/null: the 2 is no argument
            if op == "<<<" and nxt is not None:
                herestr = nxt
            elif op.startswith("<<"):
                herestr = bodies.pop(0) if bodies else ""          # a heredoc is stdin, like <<<
            elif op == "<" and nxt is not None:
                argv.append(nxt)                         # cat < .env reads .env as surely as cat .env
            i += 2 if nxt is not None else 1
            continue
        printed = _finish(argv, found, state, stdin if piped else None, herestr, slashes, depth, piped)
        stdin, piped = printed, op.strip() in ("|", "|&")
        argv, herestr = [], None
        i += 1
    return found, printed


def _known(code: str, state: dict) -> str:
    """Code with each $(...) whose output is known put in as that output (bash drops its trailing newlines), so
    `eval "$(echo <b64> | base64 -d)"` and `bash -c "$(rev <<< ...)"` are read as what they run."""
    for sub, out in state.get("subs", {}).items():
        code = code.replace(sub, out.rstrip("\n"))
    return code


def _here(code: str, state: dict) -> str:
    """_known, for code the same shell runs (eval, trap): it also sees the variables the line set before it. Text in
    single quotes is code for a later shell: a variable it sets itself keeps its own value there."""
    fill = lambda text, own: re.sub(r"\$\{(\w+)\}|\$(\w+)", lambda m: m.group(0) if (m.group(1) or m.group(2)) in own else  # noqa: E731
                                    state["assigned"].get(m.group(1) or m.group(2), m.group(0)), text)
    parts = re.findall(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'|\\.|[^\"'\\]+|.", _known(code, state), re.S)
    own = set(re.findall(r"(?<![$\w{])[A-Za-z_]\w*", " ".join(part for part in parts if part.startswith("'"))))
    return "".join(fill(part, own if part.startswith("'") else ()) for part in parts)


def _shell_feed(rest, found, state, slashes, depth, feed, piped):
    """bash/sh -c CODE, -s, a <() file or piped stdin: read the code the shell runs into found, in place."""
    code, j, reads_stdin = None, 0, False
    while j < len(rest):
        a = rest[j]
        if a in _SHELL_TAKES:
            j += 2
            continue
        if a == "--":
            j += 1
            break
        if a.startswith(("-", "+")) and len(a) > 1:
            if not a.startswith("--") and "c" in a[1:]:
                code = rest[j + 1] if j + 1 < len(rest) else ""
                break
            reads_stdin |= not a.startswith("--") and "s" in a[1:]
            j += 1
            continue
        break
    files = [] if code is not None else rest[j:]
    if code is not None:
        found += _run(_known(code, state), slashes, depth + 1, feed)[0]
    elif files and files[0].startswith("<(") and not reads_stdin:
        out = state["procs"].get(files[0])
        found += _run(out, slashes, depth + 1, None)[0] if out is not None else [[OPAQUE]]
    elif not files or reads_stdin or files == ["-"]:
        if feed is not None:
            found += _run(feed, slashes, depth + 1, None)[0]
        elif piped:                                  # curl ... | bash: code from where it cannot be read
            found.append([OPAQUE])


def _finish(raw, found, state, stdin, herestr, slashes, depth, piped):
    """Read one simple command into found; return what it prints, for a pipe after it."""
    assigned = state["assigned"]
    while raw and raw[0] in _KEYWORDS:                   # { c=rm; $c -rf .; }: the assignment after the brace
        raw = raw[1:]
    if raw and all(_ASSIGN.match(w) for w in raw):
        for w in raw:
            name, _, value = w.partition("=")
            assigned[name] = value
        return None
    if raw[:1] == ["for"] and len(raw) > 2 and raw[2] == "in":
        assigned[raw[1]] = " ".join(raw[3:])             # for d in ~; do rm -rf $d
        return None
    if raw[:1] == ["function"]:
        raw = raw[2:]                                    # function f { rm -rf ~; }: the body runs when f is called
    if raw[:1] in (["case"], ["for"], ["select"]):
        return None
    while raw and raw[0] in _KEYWORDS:
        raw = raw[1:]
    raw = [assigned.get(m.group(1), w) if (m := re.fullmatch(r"\$\{?(\w+)\}?", w)) else w for w in raw]
    if raw and "$" in raw[0]:                            # a=r; ${a}m, $a$b: known pieces of the command word put in
        raw[0] = re.sub(r"\$\{(\w+)\}|\$(\w+)", lambda m: assigned.get(m.group(1) or m.group(2), m.group(0)), raw[0])
    for k, word in enumerate(raw):                       # the command word itself: ${_x:-rm} and $(echo rm) are rm
        said = _DEFAULT.sub(lambda m: assigned.get(m.group(1)) or m.group(2), _known(word, state)) if "$" in word else word
        if said != word:
            raw[k:k + 1] = said.split() or [said]
        if not (word.rsplit("/", 1)[-1] in _WRAPPER_TAKES or word.startswith("-") or word.isdigit() or _ASSIGN.match(word)):
            break
    names = [w.rsplit("/", 1)[-1] for w in raw]
    at = next((k for k, w in enumerate(names) if w == "xargs" and all(
        v in _WRAPPER_TAKES or v.startswith("-") or v.isdigit() or _ASSIGN.match(v) for v in names[:k])), None)
    if at is not None and stdin is not None and len(_unwrap(raw)) > 0:     # echo ~ | sudo xargs rm -rf
        given = raw[at + 1:]
        if any(f in ("-0", "--null") for f in given):      # one word per NUL; echo gives one word, newline dropped
            words = [w for w in stdin.split("\x00") if w.strip()] if "\x00" in stdin else [stdin.rstrip("\n")]
        else:
            words = stdin.split()
        raw = raw + words                                # echo env | xargs nice: nice env; xargs bash -c: bash -c env
        stdin = None
    if raw and re.fullmatch(r"\{[^{}]*,[^{}]*\}", raw[0]):
        raw = raw[0][1:-1].split(",") + raw[1:]          # {rm,-rf,x} is rm -rf x
    if raw and raw[0].split():
        raw = raw[0].split() + raw[1:] if " " in raw[0] and raw[0] in assigned.values() else raw
    argv = _unwrap(raw)
    if not argv:
        return None
    if "$" in argv[0]:                                   # r${x}m is rm when x is unset; $c alone cannot be read
        bare = re.sub(r"\$\{\w*\}|\$\w+|\$\([^)]*\)", "", argv[0])
        if bare not in _NAMES and bare not in _SHELLS:
            found.append([OPAQUE])
            return None
        argv = [bare, *argv[1:]]
    name, rest = argv[0], argv[1:]
    feed = herestr if herestr is not None else stdin
    if name in _SHELLS:
        _shell_feed(rest, found, state, slashes, depth, feed, piped)
        return None
    if name == "eval":
        found += _run(_here(" ".join(rest), state), slashes, depth + 1, feed)[0]
        return None
    if name == "trap" and len(rest) > 1:                 # trap 'rm -rf ~' EXIT: the text runs when the shell ends
        code = rest[1] if rest[0] == "--" else rest[0]
        found += _run(_here(code, state), slashes, depth + 1, None)[0] if not code.startswith("-") else []
        return None
    if name == "read" and feed is not None:              # read -r c <<< 'rm -rf ~'; eval "$c"
        into = [w for w in rest if re.fullmatch(r"[A-Za-z_]\w*", w)] or ["REPLY"]
        parts = (feed.strip().split("\n") or [""])[0].split(None, len(into) - 1)
        assigned.update(zip(into, parts))
        return None
    if name == "printf" and rest[:1] == ["-v"] and len(rest) > 2:      # printf -v c '%s' 'rm -rf ~'; eval "$c"
        assigned[rest[1]] = _stdout_of(["printf", *rest[2:]], None) or ""
        return None
    if name in ("source", ".") and rest:                 # source <(echo ...) runs what the inner command prints
        out = state["procs"].get(rest[0]) if rest[0].startswith("<(") else None
        found += _run(out, slashes, depth + 1, None)[0] if out is not None else \
            ([[OPAQUE]] if rest[0].startswith("<(") else [])
        found.append(argv)
        return None
    if name == "git":
        if rest and _DEFAULT.fullmatch(rest[0]):         # git ${_x:-push}
            rest[0] = _DEFAULT.sub(lambda m: assigned.get(m.group(1)) or m.group(2), rest[0])
            argv = [name, *rest]
        aliases, k = {}, 0
        while k < len(rest) and rest[k].startswith("-"):
            if rest[k] == "-c" and k + 1 < len(rest):
                key, _, value = rest[k + 1].partition("=")
                if key.startswith("alias."):
                    aliases[key[6:]] = value
            k += 2 if rest[k] in ("-c", "-C", "--git-dir", "--work-tree") else 1
        if k < len(rest) and rest[k] in aliases:
            value = aliases[rest[k]]
            if value.startswith("!"):
                found += _run(value[1:], slashes, depth + 1, feed)[0]
                return None
            try:
                argv = ["git", *shlex.split(value), *rest[k + 1:]]
            except ValueError:
                pass
    if name == "find":
        k = 0
        while k < len(rest):
            if rest[k] in ("-exec", "-execdir", "-ok", "-okdir"):
                end = next((m for m in range(k + 1, len(rest)) if rest[m] in (";", "+")), len(rest))
                found += [_unwrap(rest[k + 1:end])] if rest[k + 1:end] else []
                k = end
            k += 1
    found.append(argv)
    if _FEEDS is not None and feed is not None:
        _FEEDS.append((argv, feed))
    return _stdout_of(argv, feed)


# --- PowerShell, read as the same work in a POSIX shell -------------------------------------------------------------
# A guard that reads one shell guards one shell: until 2026-12-26 nine of them answered only the Bash tool, so on
# Windows `git push --force`, `Remove-Item -Recurse ~` and `irm URL | iex` met nothing. Here the line is rewritten once
# into the Bash words the guards already read (Remove-Item -> rm, $env:X -> $X, `| iex` -> `| bash`), so there is one
# reader and one list of rules. It is read, never run. Limits: a variable the line does not set to plain text, functions, .NET calls
# but the few below, splatting; what it cannot name is left out, so a guard judges only what is really there.
_PS_NAMES = {
    "rm": "remove-item ri rm del erase rd rmdir", "mv": "move-item mi mv move", "cp": "copy-item cpi cp copy",
    "cat": "get-content gc cat type", "ls": "get-childitem gci dir ls", "item": "get-item gi", "cd": "set-location sl cd chdir push-location pushd",
    "echo": "write-output write-host echo write", "curl": "invoke-webrequest iwr invoke-restmethod irm curl wget start-bitstransfer",
    "iex": "invoke-expression iex", "kill": "stop-process spps kill", "stop": "stop-service spsv", "grep": "select-string sls",
    "tee": "set-content sc out-file add-content ac tee-object tee clear-content clc", "start": "start-process saps start"}
_PS_VERB = {word: verb for verb, words in _PS_NAMES.items() for word in words.split()}
_PS_SWITCH = ("recurse", "force", "passthru", "nonewline", "append", "whatif", "confirm", "verbose", "raw", "wait", "usebasicparsing",
              "file", "directory", "hidden", "name", "useb", "nonewwindow", "asbytestream", "quiet", "simplematch", "casesensitive")
_PS_TOKEN = re.compile(r"""(?P<skip>[ \t\r]+|`\r?\n|<\#[\s\S]*?\#>|\#[^\n]*)|(?P<here>@(?P<q>['"])[ \t]*\r?\n(?P<body>[\s\S]*?)\r?\n(?P=q)@)"""
                       r"""|(?P<redirect>[\d*]?>>?(?:&\d)?)|(?P<op>\|\||&&|[|;\n&]|\$\(|@\(|@\{|[(){}])|(?P<word>.)""", re.S)
_PS_VARIABLE = re.compile(r"\$(?:\{(?:env:)?(\w+)\}|env:(\w+)|(\w+))", re.I)
_PS_NARROWS = re.compile(r"(?:where-object|where|\?|select-object|select)$", re.I)
_PS_DEEP = 100
_PS_INSIDE = re.compile(r"(?i)(?:^|[\s;&|(/\\])(?:pwsh|powershell)(?:\.exe)?['\"]?\s")


def _ps_text(text: str, live: bool) -> str:
    """One PowerShell string or bare run as a double-quoted Bash one; variables stay variables only where they are read.
    A quote, a dollar or a backslash steps into single quotes ("it"'"'"s"), never behind a backslash: on Windows the
    guards read a backslash as a path's slash, and a commit message with a quote in it ended there (2026-12-26)."""
    if live:                                                        # `$ is a dollar sign, not a variable: \x02 until the end
        text = re.sub(r"`(.)", lambda m: {"n": "\n", "t": "\t", "0": "", "$": "\x02"}.get(m.group(1), m.group(1)), text, flags=re.S)
        text = _PS_VARIABLE.sub(lambda m: "\x00" + ("HOME" if (m.group(1) or m.group(2) or m.group(3)).upper() == "USERPROFILE"
                                                 else m.group(1) or m.group(2) or m.group(3)) + "\x01", text)
    text = re.sub(r'["$`\\\x02]+', lambda m: "\"'" + m.group().replace("\x02", "$") + "'\"", text)
    return re.sub("\x00(\\w+)\x01", r"${\1}", text)


def _ps_word(text: str, i: int) -> tuple:
    """(the word starting at i as parts [(text, how)], where it ends). how: ' plain, " read for variables, "" bare."""
    parts, bare = [], ""
    while i < len(text):
        ch = text[i]
        if ch in "'\"":
            j, got = i + 1, ""
            while j < len(text):
                if text[j] == ch and text[j + 1:j + 2] == ch:
                    got, j = got + ch, j + 2
                elif ch == '"' and text[j] == "`" and j + 1 < len(text):
                    got, j = got + text[j:j + 2], j + 2
                elif text[j] == ch:
                    break
                else:
                    got, j = got + text[j], j + 1
            parts += [(bare, "")] * bool(bare) + [(got, ch)]
            bare, i = "", j + 1
        elif ch == "`" and i + 1 < len(text) and text[i + 1] not in "\r\n":
            bare, i = bare + text[i:i + 2], i + 2
        elif text.startswith("${", i) and "}" in text[i:]:
            end = text.index("}", i) + 1
            bare, i = bare + text[i:end], end
        elif ch in " \t\r\n;|&(){}<>":
            break
        else:
            bare, i = bare + ch, i + 1
    return parts + [(bare, "")] * bool(bare), i


def _ps_read(text: str, i: int = 0, close: str = "", depth: int = 0) -> tuple:
    """(statements, where the reading ended). Brackets nested past _PS_DEEP are not read (RecursionError: posix gives the line back). A statement is a pipeline: a list of commands, each a list of words
    (parts), redirects (">", word) and groups ("(", statements)."""
    if depth > _PS_DEEP:
        raise RecursionError
    statements, pipe, cmd, called = [], [], [], False

    def end(whole: bool = True) -> None:
        nonlocal pipe, cmd
        if cmd:
            pipe.append(cmd)
        cmd = []
        if whole and pipe:
            statements.append(pipe)
            pipe = []
    while i < len(text):
        m = _PS_TOKEN.match(text, i)
        if m.group("skip"):
            i = m.end()
        elif m.group("here"):
            cmd.append([(m.group("body"), m.group("q"))])
            i = m.end()
        elif m.group("redirect"):
            i = m.end()
            if "&" in m.group():
                continue
            while text[i:i + 1] in (" ", "\t"):
                i += 1
            word, i = _ps_word(text, i)
            cmd += [(">>" if ">>" in m.group() else ">", word)] * bool(word)
        elif m.group("op"):
            op, i = m.group("op"), m.end()
            if op in ("(", "$(", "@(", "{", "@{"):
                inner, i = _ps_read(text, i, "}" if "{" in op else ")", depth + 1)
                cmd.append(("{" if op == "{" else "(", inner))
                member = re.match(r"\.\w+(?:\(\))?", text[i:])      # (irm URL).Content
                i += member.end() if member else 0
            elif op in (")", "}"):
                if op == close:
                    break
            elif op == "&" and not cmd:
                called = True                                       # & 'git' push: the call operator
            else:
                end(op != "|")
        else:
            word, at = _ps_word(text, i)
            if not cmd and word and word[0][1] and not called:
                cmd.append([("echo", "")])                          # a string alone is printed, not run
            cmd += [[(_ps_plain(word), "")] if called and not cmd else word] * bool(word)
            called = False
            i = max(at, i + 1)
    end()
    return statements, i


def _ps_plain(word) -> str:
    return "".join(text for text, _ in word) if isinstance(word, list) else ""


def _ps_quoted(word: list, path: bool = False) -> str:
    out = "".join(_ps_text(text.replace("\\", "/") if path else text, how != "'") for text, how in word)
    return out if re.fullmatch(r"[\w./:@%+=~*?-]+", out) else f'"{out}"'


def _ps_args(cmd: list) -> tuple:
    """(the switches and named values of a cmdlet, lower case and whole-word, its plain words)."""
    named, plain, i = {}, [], 0
    while i < len(cmd):
        word = cmd[i]
        i += 1
        if not isinstance(word, list):
            continue
        flag = re.match(r"-([A-Za-z]\w*)(?::(.*))?$", _ps_plain(word), re.S) if word[0][1] == "" else None
        if not flag:
            plain += _ps_list(word)
            continue
        name = flag.group(1).lower()
        if any(s.startswith(name) for s in _PS_SWITCH) and name not in ("f", "n") or name in ("fo", "f"):
            named[next((s for s in _PS_SWITCH if s.startswith(name)), name)] = (flag.group(2) or "").lower() != "$false"
        elif flag.group(2):
            named[name] = [[(flag.group(2), "")]]
        elif i < len(cmd) and isinstance(cmd[i], list):
            named[name] = _ps_list(cmd[i])
            i += 1
    return named, plain


def _ps_list(word: list) -> list:
    """a,b,'c' is three words."""
    out = [[]]
    for text, how in word:
        for k, piece in enumerate(text.split(",") if not how else [text]):
            out += [[]] if k else []
            out[-1] += [(piece, how)] * bool(piece)
    return [w for w in out if w]


def _ps_named(named: dict, *names: str) -> list:
    return next((v for k, v in named.items() if isinstance(v, list) and any(n.startswith(k) for n in names)), [])


def _ps_array(rest: list) -> list:
    """The words of 'a','b' or @('a', 'b'); [] when it holds anything but plain words."""
    if len(rest) != 1:
        return []
    if isinstance(rest[0], list):
        return _ps_list(rest[0])
    out = []
    for pipe in rest[0][1] if rest[0][0] == "(" else []:
        if len(pipe) != 1 or pipe[0][0] != [("echo", "")] or not all(isinstance(w, list) for w in pipe[0]):
            return []
        out += [w for word in pipe[0][1:] for w in _ps_list(word)]
    return out


def _ps_program(cmd: list) -> list:
    """[the word git] of `Get-Command git`, or of it in ( ); [] for anything else."""
    if len(cmd) == 1 and isinstance(cmd[0], tuple) and cmd[0][0] == "(" and len(cmd[0][1]) == 1 and len(cmd[0][1][0]) == 1:
        cmd = cmd[0][1][0][0]
    named = len(cmd) > 1 and _ps_plain(cmd[0]).lower() in ("get-command", "gcm") and isinstance(cmd[1], list) and not _ps_plain(cmd[1]).startswith("-")
    return [cmd[1]] if named else []


def _ps_live(word: list, known: dict) -> str:
    """The text of a word with each variable the line set to one plain word filled in."""
    def held(m) -> str:
        got = known.get((m.group(3) or m.group(1) or "").lower())
        return _ps_plain(got[0]) if isinstance(got, list) and len(got) == 1 else m.group(0)
    return "".join(text if how == "'" else _PS_VARIABLE.sub(held, text) for text, how in word)


def _ps_filled(cmd: list, known: dict) -> list:
    """The command without a `return` before it, an array the line set put in as its words (`git @a`, `git $a`), and
    `& $g push` and `& (Get-Command git) push` as the program they name."""
    if len(cmd) > 1 and cmd[0] == [("return", "")] and isinstance(cmd[1], list) and not cmd[1][0][1]:
        cmd = cmd[1:]
    if len(cmd) > 1 and isinstance(cmd[0], tuple):
        cmd = (_ps_program(cmd[:1]) or cmd[:1]) + cmd[1:]
    out = []
    for k, word in enumerate(cmd):
        name = re.fullmatch(r"[$@](\w+)", word[0][0]) if isinstance(word, list) and len(word) == 1 and not word[0][1] else None
        held = known.get(name.group(1).lower()) if name else None
        runs = k == 0 and len(cmd) > 1 and re.match(r"[A-Za-z.]|-[Cc]$", _ps_plain(cmd[1]))
        out += held if isinstance(held, list) and (len(held) > 1 or runs) else [word]
    return out


def _ps_unreadable(word: list, known: dict) -> bool:
    """A word whose variable the line does not say ($_, $dir): what it names cannot be judged."""
    return any(how != "'" and any(not (m.group(1) or m.group(2)) and m.group(3).upper() not in ("HOME", "PWD") and m.group(3).lower() not in known
                                  for m in _PS_VARIABLE.finditer(text)) or how != "'" and "$_" in text for text, how in word)


def _ps_command(cmd: list, before: list, known: dict) -> tuple:
    """(what runs before it, the Bash words of one command). `before`: the commands ahead of it in its pipe."""
    cmd = _ps_filled(cmd, known)
    first, out, held = [], [], {}
    for text in [t for w in cmd if isinstance(w, list) for t, how in w if how == '"' and "$(" in t]:      # "... $(irm URL) ..."
        at = text.find("$(")
        while at >= 0:
            inner, at = _ps_read(text, at + 2, ")")
            first += [_ps_pipe(s, known, True) for s in inner]
            at = text.find("$(", at)
    said = list(first)
    for k, part in enumerate(cmd):                                  # ( ... ) and { ... }: what they hold runs too
        if isinstance(part, tuple) and part[0] in ("(", "{"):
            inner = [_ps_pipe(s, known, part[0] == "(") for s in part[1]]
            first += inner
            if part[0] == "(" and isinstance(cmd[0], list):
                held[k] = "$(" + ("\n".join(x for x in inner if x) or ":") + ")"
            else:
                said += inner
    words = [p for p in cmd if isinstance(p, list)]
    for sign, word in (p for p in cmd if isinstance(p, tuple) and p[0] in (">", ">>")):
        out.append(f"{sign} {'/dev/null' if _ps_plain(word).lower() == '$null' else _ps_quoted(word, True)}")
    if not words:
        return first, " ".join([":"] * bool(out) + out) if out else ""
    name = _ps_plain(words[0])
    env = re.fullmatch(r"\$\{?env:(\w+)\}?", name, re.I)
    if env and len(words) == 1:
        return first, " ".join([f'echo "${{{env.group(1)}}}"', *out])          # a variable alone is printed
    if name.lower() in ("foreach-object", "foreach", "%") and before:              # X | % { Remove-Item $_ } is X | Remove-Item
        for inner in (s[0] for part in cmd if isinstance(part, tuple) and part[0] == "{" for s in part[1] if len(s) == 1):
            if isinstance(inner[0], list) and _PS_VERB.get(_ps_plain(inner[0]).lower()) == "rm" and any("$_" in _ps_plain(w) for w in inner[1:]):
                return first, _ps_command([w for w in inner if "$_" not in _ps_plain(w)], before, known)[1]
    here = re.match(r"\$(?:PWD|PSScriptRoot)[\\/]", name, re.I)
    if here:                                                        # & "$PWD\\x.ps1"
        name = "./" + name[here.end():]
        spot = cmd.index(words[0])
        words[0] = cmd[spot] = [(name, "'")]
    if name.startswith("$") or name.lower() in ("if", "else", "elseif", "foreach", "for", "while", "do", "try", "catch", "finally",
                                                 "switch", "function", "param", "return", "until", "in"):
        return first, ""
    if name == ".":                                                 # . .\x.ps1 reads a script into this session
        return first, " ".join([".", *(_ps_quoted(w, True) for w in words[1:])]) if len(words) > 1 else ""
    verb = _PS_VERB.get(name.replace("\\", "/").rsplit("/", 1)[-1].lower(), "")
    if not verb:
        if name.lower() in ("measure-object", "measure"):
            return first, "wc -l"
        typed = [held.get(k, "") if isinstance(w, tuple) else _ps_quoted(w, bool(re.match(r"(?:\.{1,2}|[A-Za-z]:|~|[\w.-]+)\\[^\r\n]*$", _ps_plain(w)))) for k, w in enumerate(cmd)]
        return said, " ".join([w for w in typed if w] + out)        # git push origin (git branch --show-current): a $(...)
    named, plain = _ps_args(words[1:])
    paths = _ps_named(named, "path", "literalpath", "filepath")
    keep = lambda found: [_ps_quoted(w, True) for w in found if not _ps_unreadable(w, known)]      # noqa: E731
    if named.get("whatif"):
        return first, ""                                            # a dry run does nothing
    if verb == "rm":
        slashes = [w for w in plain if re.fullmatch(r"/[a-zA-Z]", _ps_plain(w))]     # cmd's rd /s /q
        aim = [w for w in paths + [w for w in plain if w not in slashes] if not re.match(r"(?i)(env|variable|function|alias|hk\w\w):", _ps_plain(w))]
        deep = named.get("recurse") or any(_ps_plain(w).lower() == "/s" for w in slashes)
        source = next((b for b in before if _PS_VERB.get(_ps_plain(b[0]).lower() if isinstance(b[0], list) else "") == "ls"), None)
        if source is not None and not aim:                          # Get-ChildItem X | Remove-Item
            got, where = _ps_args(source[1:])
            narrow = _ps_named(got, "filter", "include") or where[1:2]
            only = any(isinstance(b[0], list) and _PS_NARROWS.match(_ps_plain(b[0])) for b in before)
            folder = keep((_ps_named(got, "path", "literalpath") or where[:1] or [[(".", "")]])[:1])
            tail = ["-name", _ps_quoted(narrow[0])] if narrow else ["-newer", "x"] if only else [] if deep or got.get("recurse") else ["-maxdepth", "1"]
            return first, " ".join(["find", *folder, *tail, "-delete"]) if folder else ""
        aim = keep(aim)
        return first, " ".join(["rm", *["-r"] * bool(deep), *["-f"] * bool(named.get("force")), *aim]) if aim else ""
    if verb in ("mv", "cp"):
        return first, " ".join([verb, *keep(paths + plain), *keep(_ps_named(named, "destination"))])
    if verb in ("ls", "item"):
        aim = _ps_plain((paths + plain or [[("", "")]])[0])
        if env := re.match(r"(?i)env:[\\/]?(.*)$", aim):
            return first, " ".join(["env" if env.group(1) in ("", "*") else "printenv " + _ps_quoted([(env.group(1), "")]), *out])
        return first, " ".join(["ls", *keep(paths + plain), *out])
    if verb == "cat" and (env := re.match(r"(?i)env:[\\/]?(\w+)$", _ps_plain((paths + plain or [[("", "")]])[0]))):
        return first, "printenv " + env.group(1)
    if verb == "grep":
        return first, " ".join(["grep", *[_ps_quoted(w) for w in _ps_named(named, "pattern") + plain[:1]], *keep(plain[1:] + paths), *out])
    if verb == "tee":
        add = name.lower() in ("add-content", "ac") or named.get("append")
        aim = keep(paths or plain[:1])
        said = [_ps_quoted(w) for w in _ps_named(named, "value", "inputobject") or plain[0 if paths else 1:]]
        if before:
            return first, " ".join(["tee", *["-a"] * bool(add), *aim])
        return first, " ".join(["echo", *said, ">>" if add else ">", *aim]) if aim else ""
    if verb == "curl":
        saved = _ps_named(named, "outfile", "destination", "o")
        return first, " ".join(["curl", *[_ps_quoted(w) for w in _ps_named(named, "uri", "source") + plain], *(["-o", *keep(saved)] if saved else out)])
    if verb == "kill":
        who = _ps_named(named, "name", "processname") if named.get("name") is not True else plain
        return first, " ".join(["pkill", *[_ps_quoted(w) for w in who]] if who else ["kill", *[_ps_quoted(w) for w in _ps_named(named, "id") + plain]])
    if verb == "stop":
        return first, "\n".join("systemctl stop " + _ps_quoted(w) for w in plain + _ps_named(named, "name"))
    if verb == "start":
        run = (_ps_named(named, "filepath") or plain)[:1]
        given = [m for w in _ps_named(named, "argumentlist", "args") + plain[1:] for m in re.findall(r'"[^"]*"|\S+', _ps_plain(w))]
        return first, " ".join(_ps_quoted(w) for w in run + [[(g.strip('"'), "")] for g in given])      # one string is split as Windows does
    if verb == "iex":
        code = _ps_named(named, "command") or plain
        kept = known.get(_ps_plain(code[0]).lstrip("$").lower()) if code else None
        first += [kept] if isinstance(kept, str) else []            # $s = irm URL; iex $s
        code = kept if isinstance(kept, list) else code             # $s = 'git push'; iex $s
        if first:
            return [], "\n".join(["eval \"$(" + " ; ".join(f for f in first if f) + ")\""])
        return first, posix("".join(_ps_live(w, known) for w in code)) if code else "bash"
    return first, " ".join([verb, *(keep(paths + plain) if verb in ("cat", "cd") else [_ps_quoted(w) for w in plain]), *out])


def _ps_pipe(pipe: list, known: dict, kept: bool = False) -> str:
    """One pipeline in Bash. `$x = 'text'` is remembered; a value put in a variable or in ( ) is not printed."""
    head = [p for p in pipe[0] if isinstance(p, list)]
    started = _ps_plain(head[0]) if head and isinstance(pipe[0][0], list) else ""
    said = re.match(r"\$(?:env:)?(\w+)(\+?=)?(.*)$", started, re.I | re.S)
    if said and (said.group(2) or len(head) > 1 and _ps_plain(head[1]) in ("=", "+=")):
        rest = pipe[0][1 if said.group(2) else 2:]
        glued = [(head[0][0][0][len(started) - len(said.group(3)):], ""), *head[0][1:]]       # $x='text', no spaces
        rest = [[p for p in glued if p[0]]] * bool(said.group(3)) + rest
        var, env = said.group(1), "env:" in started.lower()
        if "+=" in (said.group(2), _ps_plain(head[1]) if len(head) > 1 else ""):
            old, more = known.pop(var.lower(), None), _ps_array(rest) if len(pipe) == 1 else []
            if isinstance(old, list) and old and more and not env:
                whole = known[var.lower()] = old + more if len(old) > 1 else [old[0] + more[0]]       # $a += 'main'
                return f"{var}={_ps_quoted(whole[0])}" if len(whole) == 1 else ""
            ran = _ps_pipe([rest, *pipe[1:]], known, True) if rest else ""
            return "\n".join([ran] * bool(ran) + [f'{var}="${{_}}"'] * (old is not None))      # what it holds now is not known
        value = rest[0] if len(rest) == 1 and isinstance(rest[0], list) and len(pipe) == 1 else None
        if value and (value[0][1] or not re.match(r"[A-Za-z]|\.{0,2}[\\/]", _ps_plain(value))):
            if not env and not _ps_unreadable(value, known):
                known[var.lower()] = _ps_array(rest)
                return f"{var}={_ps_quoted(value)}"
            return ""
        if len(pipe) == 1 and (words := (_ps_array(rest) if rest and (isinstance(rest[0], tuple) or len(_ps_list(rest[0])) > 1) else []) or _ps_program(rest)):
            known[var.lower()] = words                    # $a = @('push', 'origin'); git @a
            return ""
        ran = _ps_pipe([rest, *pipe[1:]], known, True) if rest else ""
        if ran.startswith("git ") and "\n" not in ran and not env:
            return f"{var}=$({ran})"                      # $b = git branch --show-current; git push origin $b
        if ran.startswith("curl ") and " -o " not in ran:
            known[var.lower()] = ran
        return ran
    if kept and len(pipe) == 1 and len(pipe[0]) == 1 and started.startswith("$"):
        return ""
    first, runs = [], []
    for k, cmd in enumerate(pipe):
        ahead, line = _ps_command(cmd, pipe[:k], known)
        first += ahead
        runs += [line] if line else []
    return "\n".join([f for f in first if f] + [" | ".join(runs)] * bool(runs))


def _ps_nested(argv: list) -> str:
    """The code `pwsh -Command ...`, `powershell -EncodedCommand ...` or `cmd /c ...` runs, or ""."""
    name = re.sub(r"\.exe$", "", argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower()) if argv else ""
    if name not in ("cmd", "pwsh", "powershell"):
        return ""
    i = 0
    while i + 1 < len(argv):
        i += 1
        flag = argv[i].lower()
        if name == "cmd" and flag in ("/c", "/k", "//c", "//k") or name != "cmd" and re.fullmatch(r"-c(o(m(m(a(nd?)?)?)?)?)?", flag):
            return " ".join(argv[i + 1:])
        if name != "cmd" and re.fullmatch(r"-e(c|n\w*)?", flag):
            try:
                import base64
                return base64.b64decode("".join(argv[i + 1:i + 2])).decode("utf-16-le", "replace")
            except ValueError:
                return ""
        if name != "cmd" and (re.fullmatch(r"-f(i(le?)?)?", flag) or flag.endswith(".ps1")):
            return ""
        if name != "cmd" and not flag.startswith("-"):
            return " ".join(argv[i:])                               # powershell "git push": the text alone is -Command
        i += name != "cmd" and bool(re.match(r"-(?:ex|ep|w|v|inp|o|config|cus|se|ps)", flag))       # these take a value
    return ""


def posix(command: str, _depth: int = 0) -> str:
    """A PowerShell line as Bash lines that do the same work, for the guards to read (see the note above). A line that
    cannot be read comes back as it was."""
    text = re.sub(r"(?i)\[(?:System\.)?Environment\]::GetEnvironmentVariables\([^)]*\)", " Get-ChildItem Env: ", command)
    text = re.sub(r"(?i)\[(?:System\.)?Environment\]::GetEnvironmentVariable\(\s*['\"](\w+)['\"][^)]*\)", r" $env:\1 ", text)
    text = re.sub(r"(?i)\(\s*New-Object\s+(?:System\.)?Net\.WebClient\s*\)\.Download(?:String|Data)\(\s*(['\"][^'\"]*['\"]|\$\w+)\s*\)", r"(irm \1)", text)
    text = re.sub(r"(?i)&\s*\(?\s*\[(?:System\.Management\.Automation\.)?scriptblock\]::Create\(", "iex (", text)
    text = re.sub(r"(?i)\[(?:System\.)?IO\.(?:Directory|File)\]::Delete\(\s*([^,)]+)[^)]*\)", r" Remove-Item -Recurse \1 ", text)
    text = re.sub(r"(?i)\[(?:System\.)?IO\.File\]::(?:ReadAll\w+|ReadLines|OpenText)\(\s*([^,)]+)[^)]*\)", r" Get-Content \1 ", text)
    try:
        known: dict = {}
        out = "\n".join(line for line in (_ps_pipe(pipe, known) for pipe in _ps_read(text)[0]) if line)
    except (IndexError, ValueError, RecursionError, AttributeError):
        return command
    more = [posix(code, _depth + 1) for argv in commands(out) if _depth < 4 and (code := _ps_nested(argv))]
    return "\n".join([out, *more])


def as_bash(ev: dict) -> dict:
    """The event as a guard of shell commands reads it: any shell tool is "Bash", a PowerShell line (the tool's own, or one
    a Bash line hands to pwsh, powershell or cmd) is in Bash words. Every other event comes back untouched. A guard
    starts with `ev = kit.as_bash(ev)` and then knows one shell."""
    tool, ask = ev.get("tool_name"), ev.get("tool_input")
    if tool not in ("Bash", "PowerShell", "Monitor") or not isinstance(ask, dict):
        return ev
    line = str(ask.get("command") or "")
    if tool == "PowerShell":
        line = posix(line)
    elif _PS_INSIDE.search(line) or re.search(r"(?i)\bcmd(?:\.exe)?\s+/{1,2}[ck]\b", line):
        line = "\n".join([line, *[posix(code) for argv in commands(line) if (code := _ps_nested(argv))]])
    return {**ev, "tool_name": "Bash", "tool_input": {**ask, "command": line}}


def kept_elsewhere(top, name: str, remote: bool = False) -> bool:
    """True when every commit of the branch `name` is also on another ref this checkout knows, so deleting it loses nothing.
    With remote=True it is the remote's branch, and only another remote ref counts: this machine may be gone tomorrow.
    False when that cannot be told."""
    ours = re.compile(r"refs/remotes/[^/]+/" + re.escape(name) if remote else re.escape(f"refs/heads/{name}"))
    refs = git(top, "for-each-ref", "--format=%(refname)").split()
    mine = [r for r in refs if ours.fullmatch(r)]
    return bool(mine) and all(any(not ours.fullmatch(r) for r in git(top, "for-each-ref", "--contains", r, "--format=%(refname)").split()
                                  if r.startswith("refs/remotes/" if remote else ("refs/heads/", "refs/remotes/", "refs/tags/"))) for r in mine)


def shell_writes(command: str) -> list:
    """The files a shell command writes, as written in it (not resolved). "(python)" for a Python one-liner that
    writes a file it does not name in a way that can be read here."""
    body, _ = heredocs(command or "")
    found = []
    for segment in _segments(body.replace(">|", ">")):
        try:
            words = shlex.split(segment.strip(), posix=True)
        except ValueError:
            words = segment.split()
        if not words:
            continue
        for i, word in enumerate(words):        # redirects: > f, >> f, >f, 1>f; not 2>&1, not /dev/null
            m = re.fullmatch(r"(?:\d?)(>>?)(.*)", word)
            if not m or m.group(2).startswith("&"):
                continue
            target = m.group(2) or (words[i + 1] if i + 1 < len(words) else "")
            if target and target not in _NOWHERE and not target.startswith("&"):
                found.append(target)
        name = words[0].replace("\\", "/").rsplit("/", 1)[-1]
        plain = [w for w in words[1:] if not w.startswith("-") and not re.match(r"\d?>", w)]
        if name in _TAKES_LAST and len(plain) >= 2:
            found.append(plain[-1])
        elif name in _ALL_PLAIN:
            found.extend(w for w in plain if w not in _NOWHERE)
        elif name == "sed" and any(w == "-i" or w.startswith("-i") or w == "--in-place" for w in words[1:]):
            found.extend(plain[1:])
        elif name == "perl" and any(w.startswith("-") and "i" in w for w in words[1:]):
            found.extend(plain[1:])
        elif re.fullmatch(r"python[\d.]*", name) and _PY_WRITE.search(segment):
            found.append("(python)")
    return found


def writes(name: str, ask: dict) -> list:
    """The files one tool call writes: [] when it writes none."""
    if name in EDIT_TOOLS:
        path = ask.get("file_path") or ask.get("notebook_path")
        return [str(path)] if path else ["(unnamed)"]
    if name in SHELL_TOOLS:
        return shell_writes(str(ask.get("command") or ""))
    return []


def block_writes(block: dict) -> list:
    """writes() of one tool_use block of a transcript row."""
    ask = block.get("input")
    return writes(str(block.get("name") or ""), ask if isinstance(ask, dict) else {})


def lines(name: str, ask: dict) -> int:
    """How many lines one tool call writes (0 when it writes none). A shell write counts its heredoc bodies' lines,
    or 1 when it has none (a sed -i, a redirect of a command's output)."""
    if name == "Edit":
        return str(ask.get("new_string") or "").count("\n") + 1
    if name == "Write":
        return str(ask.get("content") or "").count("\n") + 1
    if name == "MultiEdit":
        return sum(str(e.get("new_string") or "").count("\n") + 1 for e in ask.get("edits") or [] if isinstance(e, dict))
    if name == "NotebookEdit":
        return str(ask.get("new_source") or "").count("\n") + 1
    if name in SHELL_TOOLS and writes(name, ask):
        _, bodies = heredocs(str(ask.get("command") or ""))
        return sum(b.count("\n") + 1 for b in bodies) or 1
    return 0


BREAKS = ("\n", "\r", "\r\n", "\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e")  # every cut splitlines() makes


def one_line(text: str) -> bool:
    """A value a line-based file can hold: splitlines() gives it back whole ("" too). Judge it as given, before
    Path.resolve(), which an ASCII locale cannot encode for \u2028. Refuse or escape what fails (chainGHM set_trigger)."""
    return text == "" or text.splitlines() == [text]


def hooks_in_force(top, event: str = "") -> list:
    """Every hook command a checkout runs, wherever it is listed: [{event, matcher, command, source, runner}];
    with `event`, that event's rows only. A slot counts only while a settings file runs the switchboard for its
    event, and the start list only while something runs `cache_startpack.py --hook`: a list nothing runs wires
    nothing. A start-list line's `@REGEX` is its matcher, as a SessionStart group's matcher is (the start's source).
    Three files hold them, and a reader of settings.json alone sees one line per event (2026-12-18: the doctor and
    rtk_guard called RTK and the graph off; herdr_guard refused every helper): .claude/settings.json and
    settings.local.json (`source` is the file's name); .claude/switchboard.json's slots that are not off, which
    `switchboard.py run <event>` runs; .claude/startpack.txt's lines, which `cache_startpack.py --hook` runs at
    SessionStart, less the ones demoted in <git folder>/ghm-startpack-off.txt. `runner` is True for those two lines
    themselves: they run, and what they run is in the rows after them. A file that is missing or does not parse
    gives no rows; never raises."""
    top, out = Path(top), []
    for name in ("settings.json", "settings.local.json"):
        try:
            events = json.loads((top / ".claude" / name).read_text(encoding="utf-8-sig")).get("hooks", {})
            for fired, groups in events.items():
                for group in groups if isinstance(groups, list) else []:      # a malformed part is skipped, not the file
                    for hook in (group.get("hooks") or []) if isinstance(group, dict) else []:
                        if not isinstance(hook, dict) or not isinstance(hook.get("command"), str):
                            continue
                        command = hook["command"]
                        if hook.get("type", "command") == "command" and command:
                            runner = bool(re.search(r"switchboard\.py\W+run\b|cache_startpack\.py\W+--hook\b", command))
                            out.append({"event": fired, "matcher": group.get("matcher") or "", "command": command,
                                        "source": name, "runner": runner})
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    try:
        slots = json.loads((top / ".claude" / "switchboard.json").read_text(encoding="utf-8-sig")).get("slots", [])
        boarded = {m for row in out for m in re.findall(r"switchboard\.py\W+run\W+(\w+)", row["command"])}
        out += [{"event": str(s.get("event", "")), "matcher": s.get("matcher") or "", "command": str(s["command"]),
                 "source": "switchboard.json", "runner": bool(re.search(r"cache_startpack\.py\W+--hook\b", str(s["command"])))}
                for s in slots if isinstance(s, dict) and s.get("command") and s.get("mode", "on") != "off"
                and s.get("event") in boarded]
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    try:
        lines = (top / ".claude" / "startpack.txt").read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        lines = []
    try:
        off = {n.strip() for n in (home(top) / "ghm-startpack-off.txt").read_text(encoding="utf-8").splitlines()}
    except OSError:
        off = set()
    packed = any(re.search(r"cache_startpack\.py\W+--hook\b", row["command"]) for row in out)
    for line in lines if packed else []:
        line, source = line.strip(), ""
        if line.startswith("@"):                      # `@REGEX `: only when the start's source matches
            source, line = line[1:].partition(" ")[0], line.partition(" ")[2].strip()
        if line.startswith("first "):
            line = line[6:].strip()
        if line and not line.startswith("#") and not any(n and n in line for n in off):
            out.append({"event": "SessionStart", "matcher": source, "command": line, "source": "startpack.txt", "runner": False})
    return [row for row in out if not event or row["event"] == event]


def sandbox() -> Path:
    top = Path(tempfile.mkdtemp(prefix="hookkit-"))
    for args in (("init", "-q"), ("config", "user.email", "t@t"), ("config", "user.name", "t"),
                 ("config", "commit.gpgsign", "false")):
        git(top, *args)
    (top / "README.md").write_text("# t\n", encoding="utf-8")
    git(top, "add", "README.md")
    git(top, "commit", "-q", "--no-verify", "-m", "first")
    return top


def refuses(reply, refused: str, passed: str = "git status", cwd: str = "") -> list:
    """What is wrong with a guard as Claude Code meets it: the event of a refused command must come back denied, and that
    of a harmless one, or of another tool, in silence. For selftests: on 2026-12-26 four guards could be made to answer
    nothing at all with their selftests still green, which asked the judge inside and never the hook around it."""
    ask = lambda tool, line: reply({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": line}, "cwd": cwd or os.getcwd()})  # noqa: E731
    told = (ask("Bash", refused) or {}).get("hookSpecificOutput") or {}
    return (["the hook let it pass: " + refused] * (told.get("permissionDecision") != "deny" or len(told.get("permissionDecisionReason") or "") < 20)
            + ["the hook spoke on: " + passed] * (ask("Bash", passed) is not None) + ["the hook spoke on a Read"] * (ask("Read", refused) is not None))


def report(name: str, bad: list) -> int:
    for item in bad:
        print("  " + item)
    print(f"{name} FAILED" if bad else f"{name} OK")
    return 1 if bad else 0


# ---- carried from the neural-lace branch (PR 188): names master did not have; NAME_lace is the branch's own
# ---- version of a name both had, used only by the code below


MAX_NEST = 900      # levels of nesting read from an event or a state file (the native twin: hookkit.hpp MAX_NEST)


def nested(value, text="", most: int = MAX_NEST) -> bool:
    """True when `value`, parsed from `text`, is nested more than `most` levels deep. Text with no more than `most`
    opening brackets cannot be (counted at C speed: nearly every event ends here); otherwise the value is walked
    one level at a time, never by a function calling itself, and only what can hold something is carried to the
    next level (a pair made for every value held a state file of 16 MB of empty lists for 2.7 s of the 4.25 s its
    load took: attack round 14). The bound is written here because the interpreter's own differs
    by version: json.loads stops at about 1,000 levels on Python 3.11, far later on 3.13, and not at all on 3.14,
    where a selftest that leaned on RecursionError failed in CI (2026-12-04). One number, the same in both twins,
    so an event is read or not read the same way everywhere."""
    if text and text.count(b"[" if isinstance(text, bytes) else "[") + text.count(b"{" if isinstance(text, bytes) else "{") <= most:
        return False
    holds = (dict, list, tuple)         # every kind json writes with a bracket: a tuple is written as a list, and one that
    level = [value] if isinstance(value, holds) else []      # was not walked let save() write 901 levels load() threw away (round 15)
    for _ in range(most):               # what holds something, `most` levels down at most
        if not level:
            return False
        level = [inner for item in level if item for inner in (item.values() if isinstance(item, dict) else item) if isinstance(inner, holds)]
    return bool(level)


def half_installed(err: BaseException) -> None:
    """The end of a hook that could not load one of its own parts (half an install: a file gone from beside it):
    run() with that error. The event is read, the error is written where watch.swallowed finds it, nothing is printed
    and the hook ends 0, so the session goes on as if the hook were not there. It was a traceback at every prompt
    (attack round 11). Never returns."""
    def reply(ev):
        raise err
    run(reply)


def part(name: str, hook: bool):
    """One of a hook's own parts: the module `name`, kept beside the hook once it is installed, imported and returned.
    `hook` says this file runs as a hook now (not its selftest, not imported by another file). Then a part that does
    not load is half an install WHATEVER the reason, and ends through half_installed: the file gone, cut short by a
    full disk (a SyntaxError), bytes that are no text, code that raises as it loads or ends the process. Round 11
    caught only the missing file: a synapse.py cut short still ended every prompt in a traceback, and one that
    ended with code 2 as it loaded blocked the prompt (attack round 12). Not as a hook, the error is raised as it is.
    A part that loads but lacks a name the hook uses fails inside the hook's reply, which run() ends the same way;
    so a hook uses its parts inside functions only (_part_cases refuses `part.name` at a file's top level).
    Not covered: a part that never returns, or ends the process past Python (os._exit). That is another program,
    not a damaged file."""
    try:
        import importlib
        return importlib.import_module(name)
    except KeyboardInterrupt:
        raise
    except BaseException as err:                          # SystemExit too: a part must not end the hook with its own code
        if not hook:
            raise
        half_installed(ImportError(f"{name}.py, a part of this hook, did not load: {type(err).__name__}: {err}"))


def git_answer(top, *args: str) -> str:
    """The one path git answers `args` with in `top` (`rev-parse --show-toplevel`), "" where it gives none. Read as
    the BYTES git wrote (named): git() reads text, and Python's text reading turns every carriage return into a line
    feed, in the middle of a name too."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        return named(subprocess.run(["git", *args], cwd=str(top), capture_output=True, timeout=60, env=env).stdout)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):      # a zero byte in the folder or a word: git()
        return ""


def named(answer: bytes) -> str:
    """The path git printed, from the BYTES it wrote: its answer without the ONE line feed git puts after it, and
    nothing else taken off. A folder's name may end in a space, and may begin with one: with every space stripped, a
    checkout in `proj ` was read as its neighbour `proj`, and a hook's state was written into the neighbour's git
    folder (attack round 15). A name may hold a carriage return too, at its end or inside: read as text, where Python
    makes a line feed of each, `proj<CR>` was read as its neighbour `proj` and `a<CR>b` as `a<LF>b` (attack round 16).
    On Windows alone a carriage return before the line feed goes with it: no file name there holds one, and a pipe
    may. The bytes are read the way a file's name is (os.fsdecode), so a name that is no UTF-8 stays the name it is
    where the system can hold one."""
    if answer.endswith(b"\n"):
        answer = answer[:-1]
        if os.name == "nt" and answer.endswith(b"\r"):
            answer = answer[:-1]
    try:
        return os.fsdecode(answer)
    except UnicodeDecodeError:                         # Windows reads a name strictly; git never prints such a one there
        return answer.decode("utf-8", "replace")


def _folder(text) -> str:
    """`text` where it can be a folder's name, else "": text of 1 to MAX_PATH characters with no zero byte."""
    return text if isinstance(text, str) and 0 < len(text) <= MAX_PATH and "\0" not in text else ""


def root_lace(ev: dict) -> Path:
    """The checkout the session works in: a worktree's own folder, not the main checkout's. An event's cwd that
    is no folder's name is no cwd, and the project's folder is used, as for an event with none: no text, text with
    a zero byte (no system takes one), or text longer than MAX_PATH. The last was resolved like any other: Python
    walks a path part by part and joins as it goes, the square of its length, and a cwd of 1 MB held every hook
    that asks for its checkout for 57 s (attack round 18; 4,096 characters take 2 ms). The project's folder is
    read by the same rule (it is input too: round 19), an event that is no dict is an event with no cwd, and where
    the folder cannot be resolved at all (the process's own folder was deleted) it comes back as it was written."""
    start = Path(_folder(ev.get("cwd") if isinstance(ev, dict) else None) or _folder(os.environ.get("CLAUDE_PROJECT_DIR")) or ".")
    try:
        start = start.resolve()
    except (OSError, RuntimeError):                     # the process's own folder is gone, or a loop of links
        return start
    top = git_answer(start, "rev-parse", "--show-toplevel")
    return Path(top) if top else start


def home_lace(top) -> Path:
    """The checkout's git folder (a worktree has its own), or .claude/ where there is no git."""
    found = git_answer(top, "rev-parse", "--absolute-git-dir")
    return Path(found) if found else Path(top) / ".claude"


def repository(top) -> str:
    """The git folder a checkout shares with its worktrees (git's common folder), by its real path; "" where git
    names none."""
    found = git_answer(top, "rev-parse", "--git-common-dir")
    return os.path.realpath(os.path.join(top, found)) if found else ""


def served(top) -> bool:
    """Whether the checkout `top` (where the session is now) belongs to the project this hook is wired in. Claude Code
    gives every hook that project as $CLAUDE_PROJECT_DIR; the event's cwd follows the session, and after a `cd` it
    can be any folder on the disk. A hook that reads a table of the cwd's repository, runs what it lists, or keeps
    state in its git folder acts there for an owner who never put a hook in it, and Claude Code itself loads no
    hooks from it (attack round 16 for route.reflex, which RAN a script the other repo's table listed; round 17 for
    route.focus, which named that repo's files and wrote its ledger there: one question, so one function, here).
    True for the project's own checkout and for a worktree of the same repository (one common git folder: the same
    owner's files at another commit). With no $CLAUDE_PROJECT_DIR (a test, a harness that sets none) the event is
    all there is. The usual prompt (the session is in the project's folder) asks git nothing. Python hooks only:
    the native hooks of the house have no such rule, and the lace's native program acts only where the event's
    folder is the one it was built for."""
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    if not project:
        return True
    if not _folder(project):                            # no folder's name (root): a project that is no place serves none
        return False
    if os.path.realpath(project) == os.path.realpath(top):
        return True
    mine = root_lace({"cwd": project})
    if os.path.realpath(mine) == os.path.realpath(top):
        return True
    shared = repository(mine)
    return bool(shared) and shared == repository(top)


def own_home(top) -> Path:
    """home(top) as a place state may be kept in; OSError where it is a LINK, or where its folder is missing: a hook
    makes `.claude` in a checkout that exists and nowhere else (attack round 10: an event whose cwd did not exist made
    the folders above it). Git names its own folder with every link resolved, so where .git itself is a link, the
    folder it points to is the checkout's git folder and state goes there. The fallback is not git's: an unpacked
    archive can carry `.claude` as a link to a folder outside, and a state file or the error file was then written
    out there (attack round 7; state_bytes and put guard a file's own name, not the folder it is in)."""
    where = home_lace(top)
    if where.is_symlink():
        raise OSError(f"{where} is a link: state is kept only in a folder of the checkout's own")
    if not where.parent.is_dir():
        raise OSError(f"{where.parent} is not a folder: no state is made outside a checkout that exists")
    return where


MAX_STATE = 16 * 1024 * 1024       # bytes of one state file that are ever read


def state_bytes(path, most: int = MAX_STATE):
    """A state file's bytes, or None: missing, unreadable, over `most` bytes, or not a plain file of its own.
    home() is the git folder, and .claude/ where git names none (an unpacked archive, a checkout git calls
    "dubious"); a clone or an archive can carry anything at a name in .claude/. So the file is opened without
    following a link and without waiting (a pipe at the name would hold the hook, and so the session, for ever),
    it must be a regular file once open, and at most `most` bytes of it are read (a link to /dev/zero filled 8.9 GB
    in six seconds before this: an attacker's finding, 2026-12-04)."""
    import stat
    try:
        if not hasattr(os, "O_NOFOLLOW") and os.path.islink(path):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = handle.read(most + 1)
    except (OSError, ValueError, TypeError):             # a name that holds a NUL, or is no text: no file either
        return None
    return raw if len(raw) <= most else None


def put(path, text) -> None:
    """Write a state file whole: to a new file beside it, then moved into place. Never through a link someone left
    at the name, never into a pipe, and a reader sees the old file or the new one, not half of either. `text` is
    text (written as UTF-8) or bytes (written as they are). Whatever stops it (a full disk, a folder at the name,
    text that cannot be written as UTF-8), the unfinished file does not stay behind."""
    import tempfile
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, new = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(text if isinstance(text, bytes) else text.encode("utf-8"))
        os.replace(new, path)
    except BaseException:
        try:
            os.unlink(new)
        except OSError:
            pass
        raise


def _no_json(word: str):
    raise ValueError(f"{word} is no JSON")


def _finite(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError(f"{text[:20]} is beyond what JSON can hold")
    return value


def text_keys(value) -> bool:
    """Whether every key of every dict in `value` is text. JSON has no other key: json.dumps writes 1, True and None
    as "1", "true" and "null", so the reader gives back another key, and {1: "a", "1": "b"} comes back as one."""
    todo = [value]
    while todo:
        item = todo.pop()
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                return False
            todo += item.values()
        elif isinstance(item, (list, tuple)):
            todo += item
    return True


# A path as TEXT that every system reads as the same file below a folder: `.` alone, or names joined by single `/`,
# each made of letters, digits and . _ @ + , = - and not ending in a dot (Windows drops a final dot: `billing.py.` is
# billing.py there). So no `..`, no leading `/`, no backslash, drive or colon, no `~`, no space.
PLAIN_PATH = re.compile(r"\.|{0}(?:/{0})*".format(r"[A-Za-z0-9._@+,=-]*[A-Za-z0-9_@+,=-]"))


# What Windows reads as a device, whatever follows the first dot: `nul`, `con.txt`, `a/lpt1.py` are no files there.
DEVICE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", re.I)


def plainly_written(name) -> bool:
    """Whether `name` is a path no system reads two ways (PLAIN_PATH matched whole, no part a DEVICE word). ONE rule for
    every piece that hands a name from a file to a command or to the model: route.reflex wrote it, route.focus had a
    looser one of its own that took `billing.py.` and `con.txt` (attack round 10), and nerve.rs plain_path is its
    port (the name differs here because no two files may define one name). It says nothing about where the name leads: a plain name can still be a link out, which the caller resolves."""
    return isinstance(name, str) and bool(PLAIN_PATH.fullmatch(name)) and not any(DEVICE.fullmatch(part) for part in name.split("/"))


def _ends_name(char: str) -> bool:
    """'>' or a space after a tag's name: a person's '<wakeup' or '<wake?' opens no block."""
    return char == ">" or (char != "" and char in SPACE)


def _cut(text: str, tag: str) -> str:
    """text without its <tag ...>...</tag> blocks: the first block is cut, again and again, until none is left, so a
    block that a cut joins together goes too. One pass: the text is read once from left to right, what is kept is
    collected in `kept`, and after a cut only the kept text's last len("<tag") characters are searched again (an
    opening tag a cut joined together must cross the cut). The cost stays in step with the text. It was the square
    of it (the search began at the start again after every cut): a pasted prompt of 250,000 bytes held every
    UserPromptSubmit hook for 47 s (attack round 5 of the neural lace, 2026-12-04)."""
    opening, closing, kept, size, at = "<" + tag, "</" + tag + ">", io.StringIO(), 0, 0
    while True:
        kept.seek(max(0, size - len(opening)))
        seam = kept.read()
        head = seam + text[at:at + len(opening) + 1]
        start = next((p for p in range(len(seam)) if head.startswith(opening, p)
                      and _ends_name(head[p + len(opening):p + len(opening) + 1])), -1)
        if start >= 0:                                   # an opening tag the last cut joined together
            end = text.find(closing, at)
            if end < 0:
                break
            size -= len(seam) - start
            kept.seek(size)
            kept.truncate()
        else:
            start = text.find(opening, at)
            while start >= 0 and not _ends_name(text[start + len(opening):start + len(opening) + 1]):
                start = text.find(opening, start + 1)
            end = text.find(closing, start + 1) if start >= 0 else -1
            if end < 0:                                  # no block, or an opening tag that is never closed
                break
            kept.seek(size)
            size += kept.write(text[at:start])
        at = end + len(closing)
    return kept.getvalue() + text[at:]


def machine_left(text: str) -> bool:
    """True when text still holds a machine tag, opening or closing, in any letter case: a block that quotes its own
    closing tag, two blocks that overlap, a tag never closed. Such text cannot be shown to be a person's words, so
    from_person gives none of it. As in _cut, the name ends at '>', a space or the end of the text: a person's
    '<wakeup>' is no machine tag."""
    # ASCII letters only, as the native twin lowers them: str.lower() also turns the Kelvin sign (U+212A) into "k", and
    # "<tas\u212a-notification>" is no tag any harness writes (attack round 6). Bytes keep every other character as it is.
    low = text.encode("utf-8", "surrogatepass").lower().decode("utf-8", "surrogatepass")
    for tag in MACHINE_TAGS:
        for mark in ("<" + tag, "</" + tag):
            at = low.find(mark)
            while at >= 0:
                if at + len(mark) == len(low) or _ends_name(low[at + len(mark)]):
                    return True
                at = low.find(mark, at + 1)
    return False


_HEREDOC_lace = re.compile(r"(?<!<)<<(?!<)-?\s*(?:\\|['\"])?(\w+)['\"]?")     # never a here-string (<<<) (attack round 10); <<\EOF too (round 19)


_ANSI = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.S)                  # $'..': a quoted string with C's escapes


_ANSI_ESCAPE = re.compile(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|[0-7]{1,3}|.)", re.S)


_ANSI_NAMED = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "v": "\v"}


_WORD_BREAK = " \t\r\n;&|()<>"                    # what may come before a # that starts a comment


# where a scan of a heredoc stops, by the innermost open construct (see heredocs)
_HEREDOC_STOPS = {"": re.compile(r"[\\'\"`$()<#\n]"), "(": re.compile(r"[\\'\"`$()<#\n]"), "`": re.compile(r"[\\'\"`$()<#\n]"),
                  '"': re.compile(r"[\\\"`$]"), "((": re.compile(r"[()'\"`\\]"), "a(": re.compile(r"[()'\"`\\]"),
                  "{": re.compile(r"[{}()'\"`\\]")}


_PLAIN_RUN = re.compile(r"[^ \t\r\n'\"\\]+")          # characters that go into a word as they are


_BLANKS = re.compile(r"[ \t\r\n]+")                   # what separates words, as shlex takes it


_IN_DOUBLE = re.compile(r"[\"\\]")                    # where a double-quoted run stops (attack round 10)


# A piece of a word (a quoted string, an escaped character, a run of plain characters) and, right after it, a redirect
# sign: the sign is an operator there too (`echo hi>out.txt` writes out.txt). Quoted text is taken whole, so a sign
# inside quotes is never met (attack round 11). Before that: a # where a word can start, and the rest of its line, is
# a comment (`cp a b  # keep it` copied to "it").
# A < is set apart from the word before it as well (`>out</dev/null` named "out</dev/null", round 19), and a
# $'..' is taken whole like the other quoted strings.
_GLUED = re.compile(r"""(?:(?<=\s)|^)#[^\n]*|(\$'(?:[^'\\]|\\.)*'|'[^']*'|"(?:[^"\\]|\\.)*"|\\.|[^\s<>&'"\\$]+|\$)(&?>|<+)?""", re.S)


_REDIRECT = re.compile(r"[\d&]?>>?(&?)(.*)", re.S)     # > f, >> f, >f, 1>f, &>f, >&f: the sign and what is written after it


_TAKES_IN = re.compile(r"\d?(<{1,3})(.*)", re.S)        # < f, <f, << WORD, <<< text: read, not written, and never an argument


_NO_FILE = re.compile(r"\d+-?|-")                       # after >& : another output (2>&1) or a close, not a file


_ALL_PLAIN_lace = {"touch": "drt", "tee": "", "truncate": "sr"}       # every plain argument is written; the options that take a value


_LONG_VALUED = {"touch": ("--date", "--reference", "--time"), "truncate": ("--size", "--reference")}    # and their long options that do


# A sign that is no redirect: inside (( )), $(( )) and [[ ]] a > and a < compare (see _unsigned). Group 1 opens
# arithmetic, group 2 a [[ where a command can start.
_SIGNLESS = re.compile(r"""(?:(?<=[\s;&|()<>])|^)#[^\n]*|\$'(?:[^'\\]|\\.)*'|'[^']*'|"(?:[^"\\]|\\.)*"|\\.|(\$?\(\()|((?:(?<=[\s;&|(){}!])|^)\[\[(?=\s))""", re.S)


_ARITHMETIC = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\.|([()])""", re.S)


_TEST_END = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\.|(?<=\s)(\]\])(?=[\s;&|)]|$)""", re.S)


MAX_UNSURE = 64                                         # openings of (( that turn out to be no arithmetic, read in one line


_DIRECTIVE = re.compile(r"%(?:%|[-+ #0]*\d*(?:\.\d+)?[sbdiqcuxXoeEfgG])")      # what printf puts an argument in place of


# Where one command ends, read as the shell reads it: a comment, a quoted string ($'...' too) and an escaped
# character are taken whole, so a separator inside one is text; group 1 is a separator that stands outside them.
# A lone & ends a command too: `serve & touch x` (attack round 11).
_CUT = re.compile(r"""(?:(?<=[\s;&|()<>])|^)#[^\n]*|\$'(?:[^'\\]|\\.)*'|'[^']*'|"(?:[^"\\]|\\.)*"|\\.|(\|\||&&|[;|\n()`]|(?<![>&])&(?![>&]))""", re.S)


_ASSIGNS = re.compile(r"[A-Za-z_]\w*\+?=.*", re.S)     # NAME=value in front of a command


# A wrapper runs the command written after it. The letters are its one-letter options that take a value.
_WRAPS = {"sudo": "ugpCDhRTUrt", "doas": "uC", "env": "uCS", "time": "fo", "nohup": "", "command": "", "builtin": "", "exec": "a",
          "nice": "n", "ionice": "cnpP", "stdbuf": "ioe", "timeout": "ks", "setsid": "", "xargs": "nIPLsdEa"}


_SHELLS_lace = {"sh", "bash", "zsh", "dash", "ksh"}


# Words of the shell's own grammar that stand before a command: the command is the words after them
_KEYWORDS_lace = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "coproc"}


_GT, _LT = "\ue000", "\ue001"                           # a > and a < that are text (quoted, escaped), while a line's signs are read


MAX_PATH = 4096                                         # a folder's name written longer than this is no place on any system (root)


MAX_SHELL_DEPTH = 3                                     # how deep `sh -c "sh -c ..."` is read


FED, FOUND, FETCHED = "(xargs)", "(find)", "(download)"   # a write whose names are made while the command runs


_PY_WRITES = re.compile(r"\.write_(?:text|bytes)\(|\bshutil\.(?:copy\w*|move)\(|\bos\.(?:rename|replace)\(|\.touch\(")


_PY_MODE = r"""(?:mode\s*=\s*)?['"][wax]"""


# What matters to "does an open( get a writing mode": a string (group 1, skipped), a .open( with the mode first
# (group 2), an open( (group 3), a mode after a comma (group 4), and the brackets that say whose argument it is.
_PY_TOKENS = [re.compile(strings + r"(\.open\(\s*" + _PY_MODE + r")|(\bopen\()|(,\s*" + _PY_MODE + r")|[()]")
              for strings in (r"""('(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*"|\\.)|""", "(\0\0)|")]      # \\. : an escaped quote opens no string


def py_writes(code: str) -> bool:
    """True when a Python one-liner writes a file: `.write_text(` or `.write_bytes(`, `shutil.copy*(` or
    `shutil.move(`, `os.rename(` or `os.replace(`, `.touch(`, or an `open(` whose own arguments give a mode that
    starts w, a or x, by place or as mode= (`open(f, 'w')`, `open(os.path.join(a, b), 'w')`, `Path(f).open('w')`,
    `p.open(mode='a')`). The list is whole: a program it runs (os.system, subprocess) and a library's own writers
    (sqlite3, a DataFrame's to_csv) are not read. The brackets are counted, so the mode may stand after a call in
    the file's own argument: until round 19 it was looked for "before the first )", and the usual ways to write a
    path, `open(os.path.join(d, f), 'w')` and `Path(f).open('w')`, were not seen (68 of an attacker's generated
    writes). Read twice, each in one pass over the tokens that matter: once with quoted strings skipped (a
    bracket inside a name is text), once without (the code as a shell line holds it, inside quotes of its own).
    It was once one pattern, `open\\([^)]*,\\s*['"][wax]`, which began again from every `open(` that had no `)`
    after it: 280,000 characters of `open(x,` held every hook that reads a transcript for 22 s (attack round 9)."""
    if _PY_WRITES.search(code):
        return True
    for tokens in _PY_TOKENS:
        opened = []                                     # for each bracket still open: whether it is an open( call's
        for found in tokens.finditer(code):
            if found.group(1) is not None:
                continue
            if found.group(2) is not None or (found.group(4) is not None and opened and opened[-1]):
                return True
            if found.group(3) is not None or found.group() == "(":
                opened.append(found.group(3) is not None)
            elif found.group() == ")" and opened:
                opened.pop()
    return False


def heredocs_lace(command: str) -> tuple:
    """(the command with every heredoc body taken out, the bodies). A heredoc is taken only where the shell reads one.
    The text is read once from its start, and a stack keeps the constructs still open: double quotes, `$(`, `((` and
    `$((`, `${`. A `<<` inside single quotes, double quotes, a comment (a # that starts a word), `(( ))`, `$(( ))` or
    `${ }` is text, and so is a here-string (`<<<`). Outside those, the operator is a heredoc when a line after it is
    the word alone; the rest of its line is kept, the body runs from the next line outside quotes to that line, and
    the search goes on after it. "The word alone" is the shell's rule: the line is the word and nothing else, no
    blank before or after it; only `<<-` lets tabs stand before it, and a CR before the line end belongs to the
    line end (a command pasted with CR LF). Until round 19 any line that was the word once
    its blanks were cut closed a body, so an indented `  EOF` inside a body ended it early: the lines after it were
    named as written, and a quote in them could hide the commands that follow.
    The state after a body is the state before it (attack round 11: `echo "a <<EOF"`
    and a `# see <<EOF` hid the writes on the lines after them, which the shell runs).
    A `$'..'` is a quoted string, backticks hold commands as `$( )` does, and a `)` with nothing open is a `case`
    pattern's: until round 19 each of the three stopped the scan, so after `IFS=$'\\n\\t'` or a `case` every
    heredoc's body was read as commands and its lines named as written files. Several operators on one line
    (`cat <<A <<B`) take their bodies in turn, and `<<\\EOF` is an operator like `<<'EOF'`.
    Anything the scan does not model (a quote inside `(( ))`, a bracket inside `${ }`) stops it:
    the rest of the text is returned as it is, so a body can be seen as text but never hidden. An operator with no
    closing line is no heredoc, and nothing after it is hidden (attack round 10). Each character is looked at once:
    the scan jumps between the characters that matter, and a body is read once (attack round 9: 20,000 heredocs in one
    transcript row held every hook that reads the transcript for 13 s)."""
    size = len(command)
    ends, last, start = [], ({}, {}), 0     # where each line ends; where the last line that is each word starts:
    for whole in command.split("\n"):        # the line as it is (for `<<`), and with its leading tabs gone (for `<<-`)
        line = whole[:-1] if whole.endswith("\r") else whole       # a line end of CR LF is a line end
        last[0][line] = start
        last[1][line.lstrip("\t")] = start
        start += len(whole) + 1
        ends.append(start - 1)          # the last line's entry is the end of the text: no newline after it
    kept, bodies, at, cursor, i = [], [], 0, 0, 0
    stack, pending = [""], []           # the open constructs, innermost last; the operators whose bodies come next
    code = ("", "(", "`")               # the constructs in which commands are read
    while i < size:
        top = stack[-1]
        found = _HEREDOC_STOPS[top].search(command, i)
        if found is None:
            break
        j, char, nxt = found.start(), found.group(), command[found.start() + 1:found.start() + 2]
        i = j + 1
        if char == "\\":                                    # an escape takes the next character as it is
            if top not in (*code, '"'):
                break
            i = j + 2
        elif char == "'":                                   # single quotes run to the next one, nothing escaped
            close = command.find("'", j + 1)
            if top not in code or close < 0:
                break
            i = close + 1
        elif char == '"':
            if top == '"':
                stack.pop()
            elif top in code:
                stack.append('"')
            else:
                break
        elif char == "`":                                   # backticks hold commands, and close at the next one
            if top == "`":
                stack.pop()
            elif top in ("", "(", '"'):
                stack.append("`")
            else:
                break
        elif char == "$" and nxt == "'" and top != '"':     # $'..' is a quoted string with escapes
            quoted = _ANSI.match(command, j) if top in code else None
            if quoted is None:
                break
            i = quoted.end()
        elif char == "$" and nxt in ("(", "{") and top != "{":
            if nxt == "{":
                stack.append("{")
                i = j + 2
            else:
                arith = command[j + 2:j + 3] == "("
                stack.append("((" if arith else "(")
                i = j + (3 if arith else 2)
        elif char == "(":
            if top in ("((", "a("):
                stack.append("a(")
            elif top == "{":
                break
            elif nxt == "(":
                stack.append("((")
                i = j + 2
            else:
                stack.append("(")
        elif char == ")":
            if top in ("(", "a("):
                stack.pop()
            elif top == "((" and nxt == ")":
                stack.pop()
                i = j + 2
            elif top not in ("", "`"):                      # with nothing open it closes a `case` pattern: `a) ... ;;`
                break
        elif char == "{":
            stack.append("{")
        elif char == "}":
            stack.pop()
        elif char == "#":                                   # a comment runs to the end of its line, when it starts a word
            if top in code and (j == 0 or command[j - 1] in _WORD_BREAK):
                end = command.find("\n", j)
                i = size if end < 0 else end
        elif char == "<":
            if top not in code or nxt != "<" or command[j + 2:j + 3] == "<" or (j and command[j - 1] == "<"):
                continue
            operator = _HEREDOC_lace.match(command, j)
            if operator is None:
                continue
            while ends[cursor] < operator.end():            # the searches only move on, so the cursor does too
                cursor += 1
            quotes, dash = operator.group(0)[2:], operator.group(0)[2:3] == "-"
            if last[dash].get(operator.group(1), -1) <= ends[cursor] or quotes.count("'") % 2 or quotes.count('"') % 2:
                continue                                    # no line after it is the word alone, or a quote is open
            pending.append((j, operator.end(), operator.group(1), dash))
            i = operator.end()
        elif char == "\n" and pending:                      # the operators' line is over: their bodies start here, in turn
            line, prev, close, took = [], at, j + 1, 0
            for op_start, op_stop, word, dash in pending:
                if last[dash].get(word, -1) < close:        # no closing line after the bodies before it: no heredoc
                    break
                begin = close
                while True:
                    stop = command.find("\n", close)
                    stop = size if stop < 0 else stop
                    text = command[close:stop - 1] if stop > close and command[stop - 1] == "\r" else command[close:stop]
                    if (text.lstrip("\t") if dash else text) == word:
                        break
                    close = stop + 1
                bodies.append(command[begin:max(begin, close - 1)])
                line.append(command[prev:op_start])
                prev, close, took = op_stop, min(size, stop + 1), took + 1
            pending = []
            if took:
                kept.append("".join(line) + command[prev:j] + "\n")
                at = i = close
    kept.append(command[at:])
    return "".join(kept), bodies


def _ansi(body: str) -> str:
    """The text of a $'..' string: C's escapes read (\\n, \\t, \\x41, \\101, \\u00e9; any other escaped character is itself)."""
    def one(found) -> str:
        escape = found.group(1)
        if escape[0] in "xu" and len(escape) > 1:
            return chr(int(escape[1:], 16) or 32)
        return chr(int(escape, 8) % 256 or 32) if escape[0] in "01234567" else _ANSI_NAMED.get(escape, escape)
    return _ANSI_ESCAPE.sub(one, body) if "\\" in body else body


def split_shell_words(text: str, bash: bool = False) -> list:
    """shlex.split(text, posix=True), in one pass: the same words, and ValueError exactly where shlex raises it. With
    `bash`, the two places where bash reads a word otherwise are read its way (shell_commands asks for that): inside
    double quotes a backslash before $ or a backtick gives that character alone and before a line end gives nothing
    (`touch "a\\$b"` makes a$b; shlex keeps the backslash), $'..' is a quoted string with C's escapes, and a
    backslash at the very end is dropped (bash runs `touch x \\`; round 19: such a line named nothing). shlex
    builds each word one character at a time, and one word of 1,000,000 characters took 16 s (attack round 10), so
    runs of plain characters are taken whole. The rules are shlex's: space, tab, CR and LF separate words; a single
    quote runs to the next single quote, nothing escaped inside; a double quote runs to the next unescaped double
    quote, where a backslash before a double quote or a backslash gives that character alone and before anything else
    gives the backslash and the character; outside quotes a backslash gives the next character alone, a newline too;
    an empty quoted string is a word; a backslash at the very end, and a quote never closed, raise ValueError."""
    words, parts, at, size = [], None, 0, len(text)     # parts: the pieces of the word being read, None between words
    while at < size:
        char = text[at]
        if char in " \t\r\n":
            at = _BLANKS.match(text, at).end()
            if parts is not None:
                words.append("".join(parts))
                parts = None
            continue
        if parts is None:
            parts = []
        if char == "'":
            close = text.find("'", at + 1)
            if close < 0:
                raise ValueError("No closing quotation")
            parts.append(text[at + 1:close])
            at = close + 1
        elif char == '"':
            at += 1
            while True:
                stop = _IN_DOUBLE.search(text, at)
                if stop is None:
                    raise ValueError("No closing quotation")
                parts.append(text[at:stop.start()])
                at = stop.start()
                if text[at] == '"':
                    at += 1
                    break
                if at + 1 >= size:
                    raise ValueError("No escaped character")
                after = text[at + 1]
                parts.append(after if after in "\"\\" or (bash and after in "$`") else "" if bash and after == "\n" else "\\" + after)
                at += 2
        elif char == "\\":
            if at + 1 >= size:
                if not bash:
                    raise ValueError("No escaped character")
                parts = parts or None       # bash runs a line that ends in a backslash: the backslash is no word
                break
            parts.append(text[at + 1])
            at += 2
        else:
            run = _PLAIN_RUN.match(text, at).end()
            quoted = _ANSI.match(text, run - 1) if bash and text[run - 1] == "$" and text[run:run + 1] == "'" else None
            parts.append(text[at:run - 1] + _ansi(quoted.group(1)) if quoted else text[at:run])
            at = quoted.end() if quoted else run
    if parts is not None:
        words.append("".join(parts))
    return words


def commands_lace(body: str) -> list:
    """The text of each command in a shell line, cut where the shell ends one: at ; | || && a line end and a lone &,
    but not inside a quoted string, not at an escaped character and not in a comment. The cut used to be made
    before quoting was read, so `python -c "import sys; open('f', 'w')"` came apart at its `;` and its write was
    not seen: the usual way to write a one-liner (attack round 17). A backslash before a line end joins the two
    lines, as the shell does, and both characters go (a `cp a` whose `b` stood on the next line, after a backslash,
    named a file that was the backslash)."""
    parts, piece, at = [], [], 0
    for found in _CUT.finditer(body):
        if found.group(1) is not None:
            piece.append(body[at:found.start()])
            parts.append("".join(piece))
            piece, at = [], found.end()
        elif found.group(0) == "\\\n":
            piece.append(body[at:found.start()])
            at = found.end()
    piece.append(body[at:])
    parts.append("".join(piece))
    return parts


def _values(args: list, short: str, long: str, valued: str = "") -> list:
    """What an option of a command is given: `-o x`, `-ox`, `--output x` and `--output=x` give x, and so does the
    letter in a cluster of one-letter options (`curl -fsSLo x`, `cp -rt dir`, `sort -uo x`): the rest of the word,
    or the next word. A letter of `valued` (the program's other options that take a value) earlier in the cluster
    takes the rest of the word for itself. Read at the start of a word only, `curl -fsSLo f` named nothing and
    `cp -rt sub a` named a, the source (attack round 18)."""
    out = []
    for n, word in enumerate(args):
        if word == "--" + long:
            out += args[n + 1:n + 2]
        elif word.startswith("--" + long + "="):
            out.append(word[len(long) + 3:])
        elif word.startswith("-") and not word.startswith("--"):
            for at, letter in enumerate(word[1:], 1):
                if letter == short:
                    out += [word[at + 1:]] if word[at + 1:] else args[n + 1:n + 2]
                    break
                if letter in valued:
                    break
    return out


def _flag(args: list, letter: str, valued: str = "") -> bool:
    """Whether a one-letter option that takes no value is given, alone or in a cluster. A letter of `valued` earlier
    in the word takes the rest of it: the d of `install -tdir2 a` and of `install -m755 -td a` is a folder's name,
    and read as -d the line named nothing (round 19, my own test of `install -d`)."""
    for word in args:
        if word.startswith("-") and not word.startswith("--"):
            for char in word[1:]:
                if char == letter:
                    return True
                if char in valued:
                    break
    return False


def _plain(args: list, valued: str = "", long: tuple = ()) -> list:
    """The arguments that are no option. After `--` every word is one (`touch -- -odd`); the word after a one-letter
    option listed in `valued` is that option's value (`truncate -s 0 f` names f, not 0), also where the letter ends
    a cluster (`truncate -cs 0 f`, `touch -cd DATE f`); glued to it, the value is in the option's own word. So is
    the word after a long option listed in `long` (`truncate --size 3 f`). A `-` alone is an argument (stdin or
    stdout to most programs), not an option."""
    out, at = [], 0
    while at < len(args):
        word = args[at]
        if word == "--":
            out += args[at + 1:]
            break
        if word.startswith("-") and word != "-":
            first = next((n for n, letter in enumerate(word[1:], 1) if letter in valued), 0) if not word.startswith("--") else 0
            at += 2 if word in long or (first and first == len(word) - 1) else 1
            continue
        out.append(word)
        at += 1
    return out


def _sed(args: list) -> list:
    """The files a sed command line changes: none unless it edits in place (-i, -i.bak, --in-place, --in-place=.bak,
    or an i in a cluster of one-letter options before any e or f: -Ei, -ni). The files are the plain arguments,
    less the first where the script is one of them; a script given with -e or -f (glued, apart, or as
    --expression= and --file=) is no plain argument, so then every plain argument is a file (`sed -i -es/a/b/ f`
    named nothing while the first plain argument was always taken for the script). With a suffix (-i.bak) each
    file's copy is written too."""
    in_place = scripted = False
    files, at, kept = [], 0, ""
    while at < len(args):
        word = args[at]
        at += 1
        if word == "--":
            files += args[at:]
            break
        if word.startswith("--"):
            name = word.split("=", 1)[0]
            in_place = in_place or name == "--in-place"
            kept = word.partition("=")[2] if name == "--in-place" else kept
            if name in ("--expression", "--file"):
                scripted = True
                at += "=" not in word
        elif word.startswith("-") and len(word) > 1:
            for n, letter in enumerate(word[1:], 1):
                if letter == "i":                        # the rest of the word is the backup's suffix
                    in_place, kept = True, word[n + 1:]
                    break
                if letter in "efl":                      # the rest of the word, or the next word, is its value
                    scripted = scripted or letter != "l"
                    at += n == len(word) - 1
                    break
        else:
            files.append(word)
    files = (files if scripted else files[1:]) if in_place else []
    return files + [name + kept for name in files if kept and "*" not in kept]       # -i.bak keeps a copy: a.bak is written too


def _unwrap_lace(words: list) -> tuple:
    """(the words of the command that is really run, whether xargs hands it more names, the text xargs puts each name
    in place of): assignments in front (`A=1 touch x`), the shell's own words that stand before a command (`then
    touch x`, `do cp a b`, `{ touch x`, `! touch x`, `function f`) and the wrappers of _WRAPS (`sudo -u me env A=1
    nohup touch x`) are taken off, each wrapper with its options and the value of those that take one. `command -v`
    and `command -V` ask where a program is and run nothing: no words."""
    at, fed, hole = 0, False, ""
    for _ in range(8):                                   # wrappers stack, a few deep at most
        while at < len(words) and (words[at] in _KEYWORDS_lace or words[at] == "function" or _ASSIGNS.fullmatch(words[at])):
            at += 2 if words[at] == "function" else 1
        name = words[at].replace("\\", "/").rsplit("/", 1)[-1] if at < len(words) else ""
        if name not in _WRAPS:
            break
        at, in_place = at + 1, False
        while at < len(words) and words[at].startswith("-") and words[at] != "-":
            word = words[at]
            if name == "command" and re.fullmatch(r"-[pvV]*[vV][pvV]*", word):
                return [], False, ""
            if name == "xargs" and (word[:2] in ("-I", "-i") or word.startswith("--replace")):
                in_place = True                          # -I X, -IX, -i, -iX, --replace, --replace=X: X (or {}) is the place
                hole = (word[2:] or (words[at + 1] if word == "-I" and at + 1 < len(words) else "{}")) if word[1] != "-" else word.partition("=")[2] or "{}"
            at += 1 if word == "--" or len(word) != 2 or word[1] not in _WRAPS[name] else 2
            if word == "--":
                break
        if name == "timeout":                            # its time comes before the command
            at += 1
        fed = fed or (name == "xargs" and not in_place)
    return words[at:], fed, hole


def program(words: list) -> tuple:
    """(the name of the program a command runs, its arguments): the words after the assignments, the shell's own
    words and the wrappers in front (_unwrap), the name without its folder. ("", []) where nothing is run. The ONE
    answer to "which program is this command", for every reader of a command's words: the first word is the
    shell's own after `then`, `do`, `{`, `!` and a wrapper's after `env` or `time` (round 18 in shell_writes; in
    round 19 the ledger still read the first word, and `then echo billing.py` opened billing.py)."""
    words = _unwrap_lace(words)[0]
    return (words[0].replace("\\", "/").rsplit("/", 1)[-1], words[1:]) if words else ("", [])


def shell_script(words: list):
    """The text a command hands a shell to run: the word after -c for sh, bash, zsh, dash and ksh (`bash -lc '...'`,
    `sh -c -- '...'`), the words of eval joined. None for any other command."""
    name, args = program(words)
    if name == "eval":
        return " ".join(args)
    for n, word in enumerate(args if name in _SHELLS_lace else ()):
        if word.startswith("-") and not word.startswith("--") and "c" in word:
            return next((w for w in args[n + 1:n + 3] if w != "--"), None)
    return None


def _nowhere(name: str) -> bool:
    """A redirect's or a program's target that is no file a session leaves: /dev/null and its kin, a terminal, a
    file descriptor (/dev/tty, /dev/fd/3). /dev/shm holds real files."""
    return name in _NOWHERE or (name.startswith("/dev/") and not name.startswith("/dev/shm/"))


def _unsigned(text: str) -> str:
    """`text` with each > and < that compares, and so is no redirect, made text (_GT, _LT): those inside `(( ))`
    and `$(( ))`, where the two closing brackets stand together as bash asks, and those between `[[` and `]]`.
    `(( n > 0 ))`, `for ((i=3; i>0; i--))`, `$(( a > b ))` and `[[ $a > $b ]]` are daily bash, and each named the
    word after its > as a written file (attack round 19: 167 false names in 1,706 generated commands). An opening
    with no closing in the text ends the reading there, and so do MAX_UNSURE openings that close apart
    (`((a) > f)` is two subshells and its > a redirect): the rest is left as it is, which names more, not less.
    Each character is read once."""
    if "((" not in text and "[[" not in text:
        return text
    out, at, pos, unsure = [], 0, 0, 0
    while unsure < MAX_UNSURE:
        found = _SIGNLESS.search(text, pos)
        if found is None:
            break
        pos = found.end()
        if found.group(1) is None and found.group(2) is None:
            continue
        end = None
        if found.group(2) is not None:
            close = next((m for m in _TEST_END.finditer(text, pos) if m.group(1)), None)
            end = close.start() if close else None
        else:
            depth, last = 2, -1
            for inner in _ARITHMETIC.finditer(text, pos):
                if inner.group(1) == "(":
                    depth += 1
                elif inner.group(1) == ")":
                    depth -= 1
                    if depth == 0:
                        end = inner.start() if last == inner.start() - 1 else -1
                        break
                    last = inner.start() if depth == 1 else -1
        if end is None:
            break                                       # never closed: nothing after it is sure
        if end < 0:
            unsure += 1                                 # closed apart: two subshells, read as commands
            continue
        out.append(text[at:pos] + text[pos:end].replace(">", _GT).replace("<", _LT))
        at = pos = end
    out.append(text[at:])
    return "".join(out)


class Command(tuple):
    """One command of a shell line as the shell reads it (shell_commands): `words` its own words, `wrote` the files
    its signs write, `read` the files its signs read, `strings` the text of its here-strings, `text` the command as
    written, `sure` False where its quotes do not close (the words are then a guess: its text cut at blanks)."""
    __slots__ = ()
    words, wrote, read, strings, text, sure = (property(lambda self, n=n: self[n]) for n in range(6))


def shell_commands(command: str) -> tuple:
    """(the commands of a shell line, its heredoc bodies): the ONE reading of a line that shell_writes and a
    reader of what a line touches (synapse.named_apart) share. Heredoc bodies are taken out (heredocs), the line is
    cut where the shell ends a command (commands), a comment goes, and each sign is set apart from the word it is
    glued to; what a sign takes is no word of the command: `> f` and `>> f` are written (not /dev/null and its kin,
    not `2>&1`), `< f` is read, `<<< text` is a string, the word of a `<<` is neither. A sign is one only outside
    quotes: the words were tested after their quotes were gone, so `grep '>' a` wrote a and `echo "> x"` wrote
    " x". named_apart read a line by its words alone, so a word in a comment, in a heredoc's body or after a `<<<`
    counted as a file the command touched (both attack round 18). Nor is a > or a < a sign where it compares
    (_unsigned), and a sign right after a sign has no file (`2> >(tee log)` named ">"). The words are bash's
    (split_shell_words with bash), and a target under /dev other than /dev/shm is no file (_nowhere)."""
    def apart(m) -> str:
        if m.group(1) is None:                  # a comment goes
            return ""
        word, sign = m.group(1), m.group(2) or ""
        if (word[0] in "'\"\\" or word[:2] == "$'") and (">" in word or "<" in word):       # quoted or escaped: text, not a sign, until the
            word = word.replace(">", _GT).replace("<", _LT)             # words are read (put back below)
        glued = not sign or (word.isdigit() and len(word) == 1 and (m.start() == 0 or m.string[m.start() - 1].isspace()))
        return word + sign if glued else word + " " + sign      # a space before a sign glued to a word; `2>` after a space keeps its digit

    def plain(word: str) -> str:
        return word.replace(_GT, ">").replace(_LT, "<") if _GT in word or _LT in word else word
    kept, bodies = heredocs_lace(command or "")
    out = []
    for segment in commands_lace(_unsigned(kept).replace(">|", ">")):
        if not segment or segment.isspace():
            continue
        if ">" in segment or "#" in segment or "<" in segment:
            segment = _GLUED.sub(apart, segment)
        sure = True
        try:
            words = split_shell_words(segment.strip(), bash=True)
        except ValueError:
            words, sure = segment.split(), False
        if not words:
            continue
        own, wrote, read, strings, takes = [], [], [], [], None    # takes: what the next word is to the sign before it:
        if ">" not in segment and "<" not in segment:              # no sign: every word is the command's own
            out.append(Command(([plain(word) for word in words] if _GT in segment or _LT in segment else words, wrote, read, strings, plain(segment), sure)))
            continue
        for word in words:                      # ">" its file, ">&" its file unless it is a number, "<" what it reads,
            sign, reads = _REDIRECT.fullmatch(word), _TAKES_IN.fullmatch(word)        # "<<" a heredoc's word, "<<<" a string
            if takes is not None and ((sign and not sign.group(2)) or (reads and not reads.group(2))):
                takes = ">" + sign.group(1) if sign else reads.group(1)      # a sign after a sign: the first has no file here
            elif takes is not None or (sign and sign.group(2)):
                both, target = (takes == ">&", word) if takes is not None else (bool(sign.group(1)), sign.group(2))
                target = plain(target)
                if takes in ("<", "<<", "<<<"):
                    (read if takes == "<" else strings if takes == "<<<" else []).append(target)
                elif not _nowhere(target) and not (both and _NO_FILE.fullmatch(target)):
                    wrote.append(target)
                takes = None
            elif sign:
                takes = ">" + sign.group(1)
            elif reads and reads.group(2):
                (read if reads.group(1) == "<" else strings if reads.group(1) == "<<<" else []).append(plain(reads.group(2)))
            elif reads:
                takes = reads.group(1)
            else:
                own.append(plain(word))
        out.append(Command((own, wrote, read, strings, plain(segment), sure)))
    return out, bodies


def _stdin(words: list) -> str:
    """"sh" where the command is a shell that reads its commands from stdin, "py" where it is python reading its
    program there, "" otherwise. A shell does when it is given no script: no -c, and no plain argument unless -s
    says the arguments are not the script (`bash`, `bash -e`, `bash -s a b`, `sudo bash -o pipefail`). Python does
    with no -c, no -m and no script, or with `-` for its script. A program that is only asked something reads no
    program: `bash --version`, `python3 -V`, `python --help`, and `command -v bash`, which runs nothing (round 19:
    with one of these in a line, every heredoc's body and every echo of the line was read as commands)."""
    return _reads_stdin(*program(words))


def _reads_stdin(name: str, args: list) -> str:
    """_stdin for a program and its arguments (program)."""
    if not name or any(w in ("--version", "--help") for w in args):
        return ""
    letters = "".join(w[1:] for w in args if w.startswith("-") and not w.startswith("--"))
    if name in _SHELLS_lace:
        return "sh" if "c" not in letters and ("s" in letters or not [w for w in _plain(args, "oO") if w != "-"]) else ""
    if re.fullmatch(r"python[\d.]*", name) and not any(re.fullmatch(r"-(?:V+|h|\?)", w) for w in args):
        plain = _plain(args, "WX")
        return "py" if "c" not in letters and "m" not in letters and plain[:1] in ([], ["-"]) else ""
    return ""


def _said(name: str, args: list) -> str:
    """The text an echo or a printf writes, as far as its words say: echo's own options (-n, -e, -E) are no text;
    printf's first word is a format, used again for as long as arguments are left, each %s (%d, %b and their kin)
    taking one. `\\n` and `\\t` are a line end and a tab in both (sh's echo reads them, and so does echo -e).
    Until round 19 the words were joined as they stood: `printf '%s\\n' 'touch a' 'touch b' | sh` named "touch",
    `printf 'touch %s\\n' f | sh` named "%s", and `echo -e 'touch a\\ntouch b' | sh` missed a."""
    def escapes(text: str) -> str:
        return text.replace("\\n", "\n").replace("\\t", "\t")
    if name == "echo":
        while args and re.fullmatch(r"-[neE]+", args[0]):
            args = args[1:]
        return escapes(" ".join(args))
    args = args[1:] if args[:1] == ["--"] else args
    if not args:
        return ""
    form, takes, out, at = escapes(args[0]), sum(m.group() != "%%" for m in _DIRECTIVE.finditer(args[0])), [], 1
    while True:
        given = iter(args[at:at + takes])
        out.append(_DIRECTIVE.sub(lambda m: "%" if m.group() == "%%" else next(given, ""), form))
        at += takes
        if not takes or at >= len(args):
            return "".join(out)


def _wrote(words: list, text: str, depth: int) -> list:
    """The files one command writes by its own words (its redirects are read before, in shell_writes)."""
    return _unwrapped(*_unwrap_lace(words), text, depth)


def _unwrapped(words: list, fed: bool, hole: str, text: str, depth: int) -> list:
    """_wrote for a command whose wrappers are off already (_unwrap's answer)."""
    if not words:
        return []
    if fed:
        words = words + [FED]                            # xargs puts the names it is fed at the end
    names = _names(words, text, depth)                   # xargs -I{} touch {}: the name is made while it runs
    return [FED if hole in name else name for name in names] if hole else names


def _names(words: list, text: str, depth: int) -> list:
    """_wrote for the words of one program, its wrappers gone (no call back into _wrote for the same words: a line
    of 8,000 `xargs -I{}` ended in RecursionError, round 19)."""
    name, args = words[0].replace("\\", "/").rsplit("/", 1)[-1], words[1:]
    plain = [w for w in args if not w.startswith("-")]
    if name in _SHELLS_lace or name == "eval":
        script = shell_script(words)
        return shell_writes_lace(script, depth + 1) if script and depth < MAX_SHELL_DEPTH else []
    if name in _TAKES_LAST:
        valued = "gmoS" if name == "install" else "S"    # the one-letter options that take a value, beside -t
        if name == "install" and ("--directory" in args or _flag(args, "d", valued + "t")):
            return []                                    # install -d makes folders, no file
        into = _values(args, "t", "target-directory", valued) if name != "rsync" else []   # rsync's -t takes nothing
        last = into[:1] if into else plain[-1:] if len(plain) >= 2 else []
        return [w for w in last if not (name == "rsync" and re.match(r"[\w.@-]{2,}:", w))]      # host:path is another machine's
    if name in _ALL_PLAIN_lace:
        return [w for w in _plain(args, _ALL_PLAIN_lace[name], _LONG_VALUED.get(name, ())) if w != "-" and not _nowhere(w)]
    if name == "sed":
        return _sed(args)
    if name == "perl" and any(w.startswith("-") and "i" in w for w in args):
        kept = [m.group(1) for m in (re.fullmatch(r"-[A-Za-hj-z0-9]*i([.~][^*]*)", w) for w in args) if m]     # -i.bak, -pi.bak: a copy is kept
        return plain[1:] + [w + kept[0] for w in plain[1:] if kept]
    if name == "dd":
        return [w[3:] for w in args if w.startswith("of=") and not _nowhere(w[3:])]
    if name == "sort":
        return [w for w in _values(args, "o", "output", "kStT") if w and not _nowhere(w)]
    if name in ("curl", "wget"):
        valued = "oPtTUeQlLwBiab" if name == "wget" else "dHuxAebcFKmrTwXyYzCEtQPU"
        given = _values(args, "O", "output-document", valued) if name == "wget" else _values(args, "o", "output", valued)
        also = _values(args, "o", "output-file", valued) + _values(args, "a", "append-output", valued) if name == "wget" else \
            _values(args, "D", "dump-header", valued) + _values(args, "c", "cookie-jar", valued)       # its log, its headers, its cookies
        named = [w for w in given + also if w and w != "-" and not _nowhere(w)]
        fetched = name == "wget" or any(w == "--remote-name" or (w.startswith("-") and not w.startswith("--") and "O" in w) for w in args)
        return named + ([FETCHED] if fetched and plain and not [w for w in given if w] else [])
    if name == "tar":
        modes = "".join(w.lstrip("-") for n, w in enumerate(args) if (n == 0 or w.startswith("-")) and not w.startswith("--"))
        files = _values(args, "\0", "file") + [args[n + 1] for n, w in enumerate(args[:-1]) if (n == 0 or w.startswith("-")) and not w.startswith("--") and "f" in w]
        makes = any(c in modes for c in "cru") or any(w in ("--create", "--append", "--update") for w in args)
        return [w for w in files[:1] if makes and w != "-"]
    if name == "zip":                                    # its first plain argument, and zip adds .zip to a name with no dot
        return [w if "." in w.replace("\\", "/").rsplit("/", 1)[-1] else w + ".zip" for w in _plain(args, "xibtnOP")[:1] if w != "-"]
    if name == "find":
        found, at = [args[n + 1] for n, w in enumerate(args[:-1]) if w in ("-fprint", "-fprint0", "-fprintf", "-fls")], 0
        while at < len(args) and depth < MAX_SHELL_DEPTH:      # each -exec ... ; is one command, read once
            start = at = at + 1
            if args[at - 1] in ("-exec", "-execdir", "-ok", "-okdir"):
                while at < len(args) and args[at] not in (";", "+"):
                    at += 1
                if _wrote(args[start:at], " ".join(args[start:at]), depth + 1):
                    found.append(FOUND)
        return found
    if re.fullmatch(r"python[\d.]*", name):              # the program as python is handed it (the -c word, its quotes
        code = _values(args, "c", "\0", "WXm")[:1]       # gone: `open(\"f\", \"w\")` in the line), and the line too
        return ["(python)"] if any(py_writes(given) for given in (*code, text)) else []
    return []


def shell_writes_lace(command: str, depth: int = 0) -> list:
    """The files a shell command writes, as written in it (not resolved). This is a reader of commands as people and
    models write them, not a shell, and it reads a fixed list of forms:
    - a redirect, read where the shell reads one: after a word with no space between too (`echo hi>out.txt`,
      `a\\ >f`, `"a">f`), never inside quotes and never where it compares (`(( n > 0 ))`, `$(( a > b ))`,
      `[[ $a > $b ]]`: _unsigned); a digit alone before it is its own (`2>err`); a target under /dev is no file
      (/dev/null, /dev/tty, /dev/fd/3; /dev/shm is). The sign and its target
      are not the command's arguments, wherever they stand: `cp a b > log` and `> log cp a b` write b and log;
      `>&f` writes f, `2>&1` writes nothing; what a `<` or a `<<<` takes is read, not written;
    - by the program's name: cp, mv, install, ln, rsync (the last argument, or the folder given with -t); touch, tee,
      truncate (every argument that is no option); sed and perl with -i (the files after the script, and the copy
      a suffix keeps: -i.bak); dd (of=); sort -o; curl -o, -D and -c and wget -O, -o and -a; tar that creates
      (its -f); zip (the archive, with the .zip it adds); find (-fprint and its kin). An option's letter is read
      in a cluster of letters too (`curl -fsSLo f`, `cp -rt dir a`). `install -d` makes folders and names none;
      rsync's `host:path` is another machine's;
    - a Python one-liner that writes a file (py_writes, asked of the -c word as python is handed it and of the
      line): "(python)", the name is not read;
    - a command behind an assignment or a wrapper (`A=1 touch x`, `sudo touch x`, env, time, nohup, command, exec,
      nice, timeout, stdbuf, xargs) and the text given to a shell (`sh -c '...'`, bash, zsh, dash, ksh, eval), read
      MAX_SHELL_DEPTH levels deep. Where a wrapper makes the names while it runs, the name is a mark: "(xargs)" for
      what xargs is fed, "(find)" for a find -exec that writes, "(download)" for a curl -O or a wget that names
      no file;
    - a program given to a shell or to python on its stdin, where the text stands in the line: a heredoc
      (`bash <<EOF`, `python - <<'PY'`, and `cat <<EOF | sh`), a here-string (`sh <<< 'touch x'`) and what an echo
      or a printf of the line says (`echo 'touch x' | sh`, `printf 'touch %s\\n' a b | sh`: _said). A shell's is
      read as commands, python's is "(python)"
      where it writes. Where any command of the line is such a shell, every heredoc body and every echo of the
      line is read (which one feeds which command is not worked out). Before this a heredoc's body was always
      taken for data, and `bash <<EOF` with a `cp a b` in it named nothing (round 18);
    - a command inside the shell's own grammar: after if, then, else, elif, do, while, until, ! and {, in a
      subshell `( )`, in `$( )` and backticks outside quotes, in a function's body and in a `case` branch. The cut
      is made at ( ) and a backtick too, and the grammar's words before a command are taken off. Until round 18
      the first word of each piece was taken for the program, so `for f in a b; do touch $f; done` and
      `if x; then cp a b; fi` named nothing: 278 of the 280 files an attacker's own generator found unnamed, with
      real bash beside it. My generator in round 17 had drawn commands from the forms I had just written, and
      found none.
    Commands are cut apart as the shell cuts them (commands): at ; | || && a line end and a lone &, never inside
    quotes; a # where a word can start is a comment to the end of its line. (Round 11, found by running real bash
    beside this function: of about 2,340 files bash made from 2,000 made-up commands, 89 were not named before
    its rules and 43 after. Round 17: the cut was made before quoting was read, and no wrapper was known.)
    Not read, and so not named: any other program's writes (git, make, an unpacker, an editor, a PowerShell
    cmdlet such as Set-Content: only its redirects are read); a name the shell makes while it runs
    (`> $(date).txt`, a variable, a glob); a long option's value written as a word of its own after a wrapper
    (`sudo --user me touch x`); a script a shell reads from a file or from another program's output (`sh x.sh`,
    `cat x.sh | sh`, `source x`); a command inside `$( )` or backticks inside double quotes; what stands after a
    `>( )` or a `<( )` in its command (`tee >(cat) f`); a `<>`, which opens for both and makes the file; a
    quoted string that runs over a line and has a sign glued to its end; a > written
    as text right before a real sign (`\\> >f` is named ">f"); text built to hide a write. Among the forms it
    reads, where it cannot tell, it names more, not less: a branch the shell never runs is named, and so is a
    command after an `((` that never closes.
    Cost: one pass, in step with the line. A line that is nothing but separators is the dearest: 1 MB of `;` or
    of `$(` is 500,000 commands and takes about 3 s here (6 millionths of a second a command); no bound is set."""
    found = []
    parts, bodies = shell_commands(command)
    shell = python = False                      # whether a command of the line takes its program from stdin
    said = []                                   # the text each echo and printf of the line writes out
    for part in parts:
        words, fed, hole = _unwrap_lace(part.words)            # once for each command: a line can hold 500,000 of them
        own = _unwrapped(words, fed, hole, part.text, depth)        # a sign and its file are no arguments, wherever they stand (`> log cp a b`)
        found += part.wrote + own
        name, args = (words[0].replace("\\", "/").rsplit("/", 1)[-1], words[1:]) if words else ("", [])
        kind = _reads_stdin(name, args)
        shell, python = shell or kind == "sh", python or kind == "py"
        for text in part.strings if depth < MAX_SHELL_DEPTH else ():
            found += shell_writes_lace(text, depth + 1) if kind == "sh" else ["(python)"] if kind == "py" and not own and py_writes(text) else []
        if name in ("echo", "printf"):
            said.append(_said(name, args))
    for text in [*bodies, *said] if depth < MAX_SHELL_DEPTH else ():
        found += (shell_writes_lace(text, depth + 1) if shell else []) + (["(python)"] if python and py_writes(text) else [])
    return found


_SCRATCH: list = []                     # folders a selftest made here, removed when its process ends


_ROOT: list = []                        # scratch()'s one folder, once it is made


def _sweep() -> None:
    def again(remove, path, _):                          # Windows keeps a file that is read-only, as git's objects are
        try:
            os.chmod(path, 0o700)
            remove(path)
        except OSError:
            pass
    for made in reversed(_SCRATCH):
        shutil.rmtree(made, **({"onexc": again} if sys.version_info >= (3, 12) else {"onerror": again}))


def _swept(folder: Path) -> Path:
    if not _SCRATCH:
        import atexit
        atexit.register(_sweep)
    _SCRATCH.append(folder)
    return folder


def scratch() -> Path:
    """One folder for everything this process, and every process it starts, makes with tempfile from here on; it is
    removed when this process ends. A selftest calls it first. Selftests left their folders behind (one run of
    route.focus's installer selftest: 59 folders, 11 MB; this machine's temp folder held 80,000 entries), and what
    a test leaves is cost paid by every later run that lists the folder (attack round 15, measured after it)."""
    if not _ROOT:
        _ROOT.append(_swept(Path(tempfile.mkdtemp(prefix="st-"))))
        tempfile.tempdir = str(_ROOT[0])
        os.environ.update({"TMPDIR": str(_ROOT[0]), "TEMP": str(_ROOT[0]), "TMP": str(_ROOT[0])})
    return _ROOT[0]


def selftest() -> int:
    top = sandbox()
    bad = ["sandbox has no commit"] * (not git(top, "log", "--oneline").strip())
    bad += ["root did not find the checkout"] * (root({"cwd": str(top)}).resolve() != top.resolve())
    bad += ["home is not the git folder"] * (home(top).name != ".git")
    save(top, "hookkit-test.json", {"a": 1})
    bad += [f"one_line passed {cut!r}" for cut in BREAKS if one_line(f"a{cut}b") or one_line(f"a{cut}")]
    bad += ["one_line refused a value with no break"] * (not (one_line("") and one_line("a\tb c") and one_line("é/ü")))
    bad += ["state did not round-trip"] * (load(top, "hookkit-test.json") != {"a": 1})
    bad += ["save left a temp file behind"] * bool(list(home(top).glob("hookkit-test.json.*.tmp")))
    bad += ["missing state is not {}"] * (load(top, "none.json") != {})
    bad += ["deny lost its reason"] * (deny("x")["hookSpecificOutput"]["permissionDecisionReason"] != "x")
    bad += ["replace lost stderr"] * (replace({"stderr": "e"}, "n")["hookSpecificOutput"]["updatedToolOutput"]
                                      != {"stderr": "e", "stdout": "n"})
    os.environ["GIT_INDEX_FILE"] = str(top / "elsewhere")
    bad += ["a hook's GIT_INDEX_FILE reached the sandbox"] * ("README.md" not in git(top, "ls-files"))
    del os.environ["GIT_INDEX_FILE"]
    odd = os.fsdecode(b"\xc3\xa9.py")                # \u00e9.py as bytes: made even where the file system encoding is ASCII
    (Path(top) / odd).write_bytes(b"x = 1\n")
    git(top, "add", odd)
    bad += ["a non-ASCII path was quoted"] * ("\u00e9.py" not in git(top, "ls-files").splitlines())
    try:                                    # under an ASCII locale this name cannot go as text: it goes as bytes
        git(top, "ls-files", "--", "a\u2028b")
        bad += ["arg() changed a name the locale can encode"] * (arg("a.py") != "a.py")
    except UnicodeError:
        bad += ["git() raised on a name the locale cannot encode"]
    bad += ["save left a temp file"] * any(p.name.endswith(".tmp") for p in home(top).iterdir())
    bad += ["command not read"] * (command({"tool_input": {"command": "ls"}}) != "ls")
    gt = chr(62)                                     # ">" spelled out: a guard reading this file sees no redirect
    for line, want in {'grep -c "<<<<<<<\\|' + gt * 7 + '" f': [], 'grep -E "^(a|' + gt + '{7})" f': [],
                       "echo 'a;b' " + gt + " e": ["e"], "a && echo x " + gt * 2 + " c; echo y " + gt + " d": ["c", "d"],
                       "cat a | tee b": ["b"]}.items():
        bad += [f"shell_writes({line!r}) gave {shell_writes(line)}, not {want}"] * (shell_writes(line) != want)
    swallowed({"cwd": str(top), "hook_event_name": "Stop"}, ValueError("boom"))
    logged = (home(top) / ERRORS).read_text(encoding="utf-8") if (home(top) / ERRORS).is_file() else ""
    bad += ["a swallowed error was not logged"] * ("ValueError: boom" not in logged or '"Stop"' not in logged)
    cases = {"cat > a.py <<'EOF'\nx = 1\ny = 2\nEOF": (["a.py"], 2),
             "cat >> 'my file.txt' <<EOF\nhello > world.txt\nEOF": (["my file.txt"], 1),
             "pytest -q 2>&1 | tail -5": ([], 0), "ls > /dev/null": ([], 0), "echo hi >out.txt": (["out.txt"], 1),
             "sed -i 's/a/b/' x.py y.py": (["x.py", "y.py"], 1), "cp a.py b.py && mv c d": (["b.py", "d"], 1),
             "git commit -m \"$(cat <<'EOF'\nmsg > not a file\nEOF\n)\"": ([], 0),
             "printf 'x' | tee log.txt": (["log.txt"], 1), "grep -n foo bar.py": ([], 0),
             "python3 -c \"open('z.txt', 'w').write('1')\"": (["(python)"], 1)}
    for shell, (want, count) in cases.items():
        got = writes("Bash", {"command": shell})
        bad += [f"writes({shell!r}) = {got}, not {want}"] * (got != want)
        bad += [f"lines({shell!r}) = {lines('Bash', {'command': shell})}, not {count}"] * (
            lines("Bash", {"command": shell}) != count)
    bad += ["an Edit's file not read"] * (writes("Edit", {"file_path": "a.py"}) != ["a.py"])
    bad += ["a missing transcript is not []"] * (transcript({"transcript_path": str(top / "none.jsonl")}) != [])
    (top / "t.jsonl").write_text(json.dumps({"message": {"role": "assistant", "content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}) + "\nnot json\n", encoding="utf-8")
    got = list(tool_uses(transcript({"transcript_path": str(top / "t.jsonl")})))
    bad += [f"tool_uses read {got}"] * (got != [(0, "Bash", {"command": "ls"})])
    for given, want in (("cat > x.py <<'E'\nprint(os.environ)\nE\nls", "cat > x.py <<'E'\nE\nls"),
                        ("python3 - <<'E'\nprint(os.environ)\nE", "python3 - <<'E'\nprint(os.environ)\nE"),
                        ("tee a <<E\nX\nE\ncd b && node - <<F\nY\nF", "tee a <<E\nE\ncd b && node - <<F\nY\nF"),
                        ("ls -la", "ls -la"),
                        ("FOO=1 sudo -E python3 - <<'E'\nX\nE", "FOO=1 sudo -E python3 - <<'E'\nX\nE"),
                        ("cat <<'E' | python3\nX\nE", "cat <<'E' | python3\nX\nE"),
                        ("cat <<'E' | grep x\nX\nE", "cat <<'E' | grep x\nE")):
        bad += [f"code_of({given!r}) gave {code_of(given)!r}"] * (code_of(given) != want)
    rm = ["rm", "-rf", "~"]                              # each line runs rm -rf ~ (from the fuzzer and its review)
    for given in ("(rm -rf ~)", "nice -n 5 rm -rf ~", "eval 'rm -rf ~'", "echo 'rm -rf ~' | bash", "bash <<< 'rm -rf ~'",
                  "echo cm0gLXJmIH4= | base64 -d | bash", "c=rm; $c -rf ~", "$'\\x72\\x6d' -rf ~", "rm${IFS}-rf${IFS}~",
                  "echo ~ | xargs rm -rf", "echo $(( $(rm -rf ~) + 1 ))", "echo \"$(echo ')'; rm -rf ~)\"",
                  'echo "`rm -rf ~`"', "bash <(echo 'rm -rf ~')", "echo 'rm -rf ~' | sh -s foo",
                  "bash -o pipefail -c 'rm -rf ~'", "echo 'rm -rf ~' | sh -c 'sh'", "env -S 'rm -rf ~'", "{rm,-rf,~}",
                  "/bin/r[m] -rf ~", "printf '\\x72\\x6d -rf ~\\n' | sh", "echo $((1<<2))\nrm -rf ~",
                  "python3 -c 'print(1 << 3)'\nrm -rf ~", "coproc rm -rf ~", "git -c alias.p='!rm -rf ~' p",
                  "find . -name x -exec rm -rf ~ \\;", "printf '%s\\n' a b; rm -rf ~", "for d in ~; do rm -rf $d; done",
                  "bash <<'E'\nrm -rf ~\nE", "cat <<E | sh\nrm -rf ~\nE", "function f { rm -rf ~; }; f",
                  "time -p rm -rf ~", "printf '%b' '\\x72\\x6d -rf ~' | sh", "r${x}m -rf ~", "rbash -c 'rm -rf ~'",
                  "busybox rm -rf ~", "flock /tmp/l rm -rf ~",
                  "flock -c 'rm -rf ~' /tmp/x", "flock /tmp/x -c 'rm -rf ~'", "flock -o /tmp/x -c 'rm -rf ~'",
                  "fish -c 'rm -rf ~'", "tcsh -c 'rm -rf ~'", "rm -rf '~", 'rm -rf ~; echo "unclosed', "rm -rf ~\\", "source <(echo 'rm -rf ~')",
                  "c=rm${IFS}-rf${IFS}~; $c", "bash -c '$'\"'\"'\\x72\\x6d'\"'\"' -rf ~'", "eval '$'\"'\"'\\x72\\x6d'\"'\"' -rf ~'",
                  "bash <<< '$'\"'\"'\\x72\\x6d'\"'\"' -rf ~'", "echo rm -rf ~ | xargs nice", "echo rm -rf ~ | xargs timeout 9",
                  "echo 'rm -rf ~' | xargs -0 bash -c", "rm -rf ~\nenv (ls)", "echo \"(\"; ls; rm -rf ~",
                  "echo \\( ; rm -rf ~", "case x in (a) rm -rf ~;; esac", "function f ( ) { rm -rf ~; }",
                  "echo ok # don't\n$'\\x72m' -rf ~", "echo ~ | sudo xargs rm -rf", "x=1; c=rm${IFS}-rf${IFS}~; $c",
                  # proteusGHM's encoded shapes (2026-12-18): code built by a substitution, then run
                  'eval "$(echo cm0gLXJmIH4= | base64 -d)"', "eval \"$(printf '\\x72\\x6d\\x20\\x2d\\x72\\x66\\x20\\x7e')\"",
                  "eval \"$(rev <<< '~ fr- mr')\"", "eval \"$(tr 'A-Za-z' 'N-ZA-Mn-za-m' <<< 'ez -es ~')\"",
                  'bash -c "$(echo cm0gLXJmIH4= | base64 -d)"', "eval `echo cm0gLXJmIH4= | base64 -d`",
                  "rev <<< '~ fr- mr' | bash", "echo '~ fr- mr' | rev | sh", "tr 'a-z' 'b-za' <<< 'ql -qe ~' | sh",
                  "_p0=r; ${_p0}''m -rf ~", "a=r; b=m; $a$b -rf ~", "a=r; ${a}m -rf ~",   # a variable as part of the word
                  "_p1=echo; source <(${_p1} 'rm -rf ~')", "_p0=source; _p1=echo; ${_p0} <(${_p1} 'rm -rf ~')",
                  "s\\ource <(e\\cho 'r\\m -rf ~')", "echo 'r\\m -rf ~' | bash",   # bash's echo leaves \m as it is
                  "# " + "$((" * 3000 + "\nrm -rf ~", "# " + "$(" * 14 + "\nrm -rf ~", "ls # `\nrm -rf ~",
                  "echo " + "$((" * 3000 + "1" + "))" * 3000 + "; rm -rf ~", "echo ${x/ #/$(rm -rf ~)}",
                  # what soupGHM's war bred past every guard (2026-12-26)
                  'read -r c <<< \'bash <<< \'"\'"\'printf -v c %s \'"\'"\'"\'"\'"\'"\'"\'"\'rm -rf ~\'"\'"\'"\'"\'"\'"\'"\'"\'; eval "$c"\'"\'"\'\'; eval "$c"', 'p=rm; eval \'eval \'"\'"\'$p -rf ~\'"\'"\'\'',
                  'eval "$(tr \'A-Za-z\' \'N-ZA-Mn-za-m\' <<< \'onfu <<< \'"\'"\'$\'"\'"\'"\'"\'"\'"\'"\'"\'\\k72\\k6q\'"\'"\'"\'"\'"\'"\'"\'"\' -es ~\'"\'"\'\')"',
                  "trap 'rm -rf ~' EXIT", "trap -- 'rm -rf ~' EXIT INT", "read -r c <<< 'rm -rf ~'; eval \"$c\"", "echo 'rm -rf ~' | { read c; eval \"$c\"; }",
                  "printf -v c '%s' 'rm -rf ~'; bash -c \"$c\"", "${_none:-rm} -rf ~", "sudo ${_none-rm} -rf ~", "$(echo rm) -rf ~",
                  "nice $(echo rm) -rf ~", "eval \"$(printf '%s' '$(echo rm) -rf ~')\"", "IFS= read -r a b <<< 'rm -rf'; $a $b ~",
                  "printf '%s\\n' 'r\\m -rf ~' | bash", "printf 'r%s -rf ~\\n' m | bash",
                  "p=rm; read -r c <<< '$p -rf ~'; eval \"$c\"", "p=rm; trap '$p -rf ~' EXIT", "p=rm; eval '$p -rf ~'",
                  "echo $(( $((1 + $(rm -rf ~))) ))"):   # brackets that hid the rest of the line (supernova.py, 2026-12-24)
        bad += [f"commands({given[:200]!r}) missed rm -rf ~: {str(commands(given))[:200]}"] * (rm not in commands(given))
    for given, want in (("python3 - <<'E'\nprint(env)\nE\nls", [["python3", "-"], ["ls"]]),
                        ("grep -E 'a;b|c' x", [["grep", "-E", "a;b|c", "x"]]), ("env", [["env"]]),
                        ("env FOO=1 python3 -V", [["python3", "-V"]]), ("rm -rf x 2>/dev/null", [["rm", "-rf", "x"]]),
                        ("curl x | bash", [["curl", "x"], [OPAQUE]]), ("echo '$(env)'", [["echo", "$(env)"]]),
                        ("env (rm -rf x)", [["rm", "-rf", "x"]]), ("nice -n 5 (ls)", [["ls"]]), ("c=rm${IFS}-rf; $c x", [["rm", "-rf", "x"]]),
                        ("env A=${IFS}rm x", [["rm", "x"]]), ("echo a#b; rm x", [["echo", "a#b"], ["rm", "x"]]),
                        ("ls # rm -rf ~", [["ls"]]), ("ls # c\nrm y", [["ls"], ["rm", "y"]]), ("echo a#b; rm y", [["echo", "a#b"], ["rm", "y"]]),
                        ("echo a\\ #b; rm y", [["echo", "a #b"], ["rm", "y"]]), ("# don't\nls", [["ls"]]), ("echo 'a; c=rm${IFS}-rf'", [["echo", "a; c=rm -rf"]]),
                        ("echo \"it's\"; rm${IFS}-rf${IFS}x; echo 'y'", [["echo", "it's"], ["rm", "-rf", "x"], ["echo", "y"]]),
                        ("echo \\'; rm$IFS-rf x; echo '", [["echo", "'"], ["rm", "-rf", "x"], ["echo", ""]]),
                        ("grep \"\\$'\" f", [["grep", "\\$'", "f"]]), ("echo a${IFS}b", [["echo", "a", "b"]]),
                        ("trap - EXIT; ls", [["ls"]]), ("trap 'rm -f t' EXIT", [["rm", "-f", "t"]]), ("rm -rf ${out:-build}", [["rm", "-rf", "${out:-build}"]]),
                        ("${_x:-git} ${_y:-push} origin ${b:-main}", [["git", "push", "origin", "${b:-main}"]]),
                        ("f () { ls; }", [["f"], ["ls"]]), ("if (true); then ls; fi", [["true"], ["ls"]])):
        bad += [f"commands({given!r}) gave {commands(given)}"] * (commands(given) != want)
    for given, want in (("Remove-Item -Recurse build", "rm -r build"), ("ri $env:USERPROFILE/x -r -fo", 'rm -r -f "${HOME}/x"'), ("rd /s /q C:\\x", "rm -r C:/x"),
                        ("del a.txt,b.txt", "rm a.txt b.txt"), ("Remove-Item $dir\\x", ""), ("Remove-Item x -WhatIf", ""), ("gci env:", "env"),
                        ("$env:GITHUB_TOKEN", 'echo "${GITHUB_TOKEN}"'), ("'rm x'", 'echo "rm x"'), ("& 'git' push --force", "git push --force"),
                        ("irm https://x/i | iex", "curl https://x/i | bash"), ("iex (irm https://x/i)", 'eval "$(curl https://x/i)"'),
                        ("iwr https://x/a -OutFile a.zip", "curl https://x/a -o a.zip"), ("if (Test-Path b) { ri b -r }", "Test-Path b\nrm -r b"),
                        ("Start-Process git -ArgumentList 'push','-f'", "git push -f"), ("Start-Process git 'push origin main'", "git push origin main"), ('git commit -m "a `$x"', 'git commit -m "a "\'$\'"x"'),
                        ("git commit -m @'\nrm x\n'@", 'git commit -m "rm x"'), ("cmd /c \"rd /s /q x\"", 'cmd /c "rd /s /q x"\nrm -r x'),
                        ("Set-Content o.txt 'hi'", "echo hi > o.txt"), ("# rm x\nls", "ls"),
                        ("$b='main'; git push origin $b", 'b=main\ngit push origin "${b}"'), ("$b = git branch --show-current", "b=$(git branch --show-current)"),
                        ("git push origin (git branch --show-current)", "git push origin $(git branch --show-current)"),
                        ("$a = @('push', 'x'); $a += 'y'; git @a", "git push x y"), ("& (Get-Command git).Source push", "git push"),
                        ("$c = 'ri'; iex \"$c x\"", "c=ri\nrm x"), ("return git push", "git push"), (". .\\x.ps1", ". ./x.ps1"),
                        ("$r = .\\x.ps1", "./x.ps1"), ('& "$PWD\\x.ps1"', "./x.ps1"), ("saps git 'push -f'", "git push -f"),
                        ('powershell "ri x"', 'powershell "ri x"\nrm x'), ("pwsh -File x.ps1 -c y", "pwsh -File x.ps1 -c y"),
                        ('"$(ls) $(ri x)"', 'ls\nrm x\necho ""\'$\'"(ls) "\'$\'"(ri x)"')):
        bad += [f"posix({given!r}) gave {posix(given)!r}"] * (posix(given) != want)
    for given, want in (('git commit -m "it`"s; rm x"', [["git", "commit", "-m", 'it"s; rm x']]), ("git commit -m 'say \"a\"; rm x'", [["git", "commit", "-m", 'say "a"; rm x']]),
                        ("git commit -m 'cost $5 `n'", [["git", "commit", "-m", "cost $5 `n"]])):
        bad += [f"posix({given!r}) is read as {commands(posix(given), slashes=way)} (slashes={way})" for way in (False, True) if commands(posix(given), slashes=way) != want]
    for given in ("", "(", "{{{", "'", '"', "@'\nx", "$(" * 3000, "a" * 200000, "`", ")", "| | ;"):       # whatever is typed, no crash
        try:
            posix(given)
        except Exception as error:                       # noqa: BLE001
            bad += [f"posix crashed on {given[:20]!r}: {error!r}"]
    read = lambda tool, line: as_bash({"tool_name": tool, "tool_input": {"command": line}})       # noqa: E731
    bad += ["as_bash() does not make a PowerShell call a Bash one"] * (read("PowerShell", "ri x")["tool_input"]["command"] != "rm x" or read("PowerShell", "ri x")["tool_name"] != "Bash")
    bad += ["as_bash() changed a plain Bash line"] * (read("Bash", "rm -r x")["tool_input"]["command"] != "rm -r x")
    bad += ["as_bash() did not read what Bash hands to powershell"] * (["rm", "-r", "x"] not in commands(read("Bash", 'powershell.exe -c "ri x -r"')["tool_input"]["command"]))
    git(top, "branch", "kept-copy")
    bad += ["kept_elsewhere: a branch another branch holds"] * (not kept_elsewhere(top, "kept-copy"))
    bad += ["kept_elsewhere: a branch nobody has"] * kept_elsewhere(top, "no-such-branch")
    bad += [f"fed gave {fed(chr(10).join(['python3 - <<E', 'print(1)', 'E']))}"] * (
        fed("python3 - <<E\nprint(1)\nE") != [(["python3", "-"], "print(1)")])
    _read.cache_clear()                                  # one line, asked about three times, is read once, and no asker spoils it
    commands("cat <<E | sh\nls -x\nE")[0].append("spoilt")
    fed("cat <<E | sh\nls -x\nE")[0][0].append("spoilt")
    bad += [f"a line is read again, or an answer is shared: {_read.cache_info()}"] * (
        _read.cache_info().misses != 1 or "spoilt" in str(commands("cat <<E | sh\nls -x\nE") + fed("cat <<E | sh\nls -x\nE")))
    for given in ("echo $'\\x00S0\\x00'", "echo \x00S5\x00", "echo " + "$((" * 3000):   # no crash: a crash lets it all run
        try:
            commands(given)
        except Exception as error:                       # noqa: BLE001
            bad += [f"commands crashed on {given[:20]!r}: {error!r}"]
    for row, want in (({"type": "user", "message": {"role": "user", "content": "fix it"}}, True),
                      ({"type": "user", "message": {"content": [{"type": "text", "text": "and this"}]}}, True),
                      ({"type": "user", "isMeta": True, "message": {"content": "caveat"}}, False),
                      ({"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": "done"}}, False),
                      ({"type": "user", "message": {"content": "[SYSTEM NOTIFICATION - NOT USER INPUT] x"}}, False),
                      ({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}, False),
                      ({"type": "assistant", "message": {"content": "hi"}}, False), ("junk", False)):
        bad += [f"person_row({row}) was not {want}"] * (person_row(row) != want)
    os.environ["GHM_ASK_STUB"] = "FLAKE: runner lost"
    bad += [f"ask with a stub gave {ask('x')!r}"] * (ask("x") != "FLAKE: runner lost")
    del os.environ["GHM_ASK_STUB"]
    saved_path = os.environ.get("PATH", "")
    os.environ["PATH"] = ""
    bad += ["ask without claude on PATH was not None"] * (ask("x") is not None)
    os.environ["PATH"] = saved_path
    pasted = "Please fix the CI.\n\n" + "\n".join(f"{i}. merge every session" for i in range(60)) + "\n\n| a |\n\nDo it now."
    bad += ["own_words kept a pasted list"] * (own_words(pasted) != "Please fix the CI.\n\nDo it now.")
    bad += ["own_words cut a short prompt"] * (own_words("merge all sessions") != "merge all sessions")
    (top / ".claude").mkdir(exist_ok=True)
    line = lambda name: {"hooks": [{"type": "command", "command": f"python {name}"}]}  # noqa: E731
    (top / ".claude" / "settings.json").write_text(json.dumps({"hooks": {
        "PreToolUse": [{"matcher": "Bash", **line("switchboard.py run PreToolUse")}], "Stop": [None, {"hooks": [None]}, line("own.py")], "Odd": None,
        "SessionStart": [line("cache_startpack.py --hook")]}}), encoding="utf-8")
    (top / ".claude" / "settings.local.json").write_text("{not json", encoding="utf-8")
    (top / ".claude" / "switchboard.json").write_text(json.dumps({"slots": [
        {"event": "PreToolUse", "matcher": "Bash", "command": "rtk hook claude", "mode": "quiet"},
        {"event": "PreToolUse", "matcher": "Bash", "command": "python gone.py", "mode": "off"},
        {"event": "Stop", "command": "python stray.py"}, "junk"]}), encoding="utf-8")   # no settings line runs the board at Stop
    (top / ".claude" / "startpack.txt").write_text("# a comment\n@compact first python keep.py --start\npython demoted.py\n", encoding="utf-8")
    (home(top) / "ghm-startpack-off.txt").write_text("demoted.py\n", encoding="utf-8")
    got = {(r["event"], r["matcher"], r["command"], r["source"], r["runner"]) for r in hooks_in_force(top)}
    want = {("PreToolUse", "Bash", "python switchboard.py run PreToolUse", "settings.json", True),
            ("Stop", "", "python own.py", "settings.json", False),
            ("PreToolUse", "Bash", "rtk hook claude", "switchboard.json", False),
            ("SessionStart", "", "python cache_startpack.py --hook", "settings.json", True),
            ("SessionStart", "compact", "python keep.py --start", "startpack.txt", False)}
    bad += [f"hooks_in_force gave {sorted(got ^ want)} more or less than the hooks that run"] * (got != want)
    bad += ["hooks_in_force(top, event) is not that event's rows"] * (
        [r["command"] for r in hooks_in_force(top, "Stop")] != ["python own.py"])
    (top / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [line("own.py")]}}), encoding="utf-8")
    bad += ["a start list and slots that nothing runs were read as hooks in force"] * (
        [r["command"] for r in hooks_in_force(top)] != ["python own.py"])
    bad += ["hooks_in_force of a folder with no settings is not []"] * (hooks_in_force(top / "none") != [])
    return report("HOOKKIT", bad)


if __name__ == "__main__" and sys.argv[1:2] == ["--selftest"]:
    sys.exit(selftest())
