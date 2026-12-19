"""One goal per session, said once and kept through compaction. Installed by goal.line as
.claude/hooks/goal_line.py. Standard library only. No model is called and nothing is refused.

Deep Work's time block has one task, and crossing its wall for another drills a hole in it. The agent has the
same failure in measured form: one task spread across turns scored 39% lower on average (Breunig, "How Long
Contexts Fail", 2025), and a session that holds three unrelated tasks re-reads all three on every turn of the
fourth (Claude Code best practices). Models use the start and end of their context best and the middle worst
(Liu et al., "Lost in the Middle"), so the goal is put where it is read: when it is set, and again right after
a compaction. A goal line printed only when it changes cost 314 bytes a session against 2,672 for printing it
on every prompt (hooklab L3, 2026-11-17).

  UserPromptSubmit  a message whose first line is `goal: <one line>` or `goal: <one line> | done: <command>`
                    sets the session's goal. It is stored in <git dir>/ghm-goal/<session>.json (shutdown.stub
                    carries it into the next session) and said back once. A second, different goal in the same
                    session is said back with one line: one task per session works best, and /clear is free.
                    Any other message: nothing is said. But the first message of a session with no goal yet has its
                    first sentence kept, silently, as an inferred goal (idea #45, 2026-12-18: infer, don't nag), so a
                    compaction still carries what the session was asked; a later `goal:` line replaces it and counts
                    as the first goal. Slash commands, messages under 15 characters and harness text (`<...`) are not
                    taken.
  SessionStart      after a compaction: the goal again, once. Otherwise nothing (the line on how to set a goal
                    was cut 2026-12-18: sessions ignored it).
  PreCompact        the goal, word for word, for the summary to keep.

The `done:` command is recorded, never run: only an installer adds a check (config/checks.txt).

    --prompt | --start | --compact     what Claude Code runs (install.py wires all three)
    --selftest
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = next((p for p in HERE.parents if (p / ".git").exists() or (p / ".claude").is_dir()), HERE.parent)   # copied, or where it lives
_SESSION = os.environ.get("CLAUDE_PROJECT_DIR")   # run from a plugin, this file is in none of the session's folders:
if _SESSION and Path(_SESSION).is_dir() and Path(_SESSION).resolve() not in (ROOT, *HERE.parents):
    ROOT = Path(_SESSION).resolve()               # the session's repo, which Claude Code names to every hook
GOALS = "ghm-goal"          # in the checkout's git folder: never tracked, one per worktree
SET = re.compile(r"\A\s*goal\s*:\s*(.+?)\s*(?:\|\s*done\s*:\s*(.+?)\s*)?$", re.I | re.M)
LONGEST = 300               # characters of a goal kept


def home() -> Path | None:
    """The checkout's own git folder: in a git worktree that is .git/worktrees/<name>."""
    try:
        done = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None


def goal_file(event: dict) -> Path | None:
    folder = home()
    session = re.sub(r"[^\w-]", "", str(event.get("session_id") or ""))
    return folder / GOALS / f"{session}.json" if folder and session else None


def stored(event: dict) -> dict:
    path = goal_file(event)
    try:
        found = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def inferred(text: str) -> str:
    """The first sentence of a message, as a goal ('' for a slash command, harness text or a message too short)."""
    body = " ".join(text.split())
    if len(body) < 15 or body.startswith(("/", "<", "[")):
        return ""
    first = re.split(r"(?<=[.!?])\s", body, maxsplit=1)[0]
    return first[:120].rstrip() + ("..." if len(first) > 120 else "")


def said(goal: dict) -> str:
    return f"GOAL of this session{' (inferred from its first message)' if goal.get('inferred') else ''}: {goal['goal']}" + (f"  DONE WHEN: `{goal['done']}` passes." if goal.get("done") else "")


def prompt(event: dict) -> int:
    text = event.get("prompt") if isinstance(event.get("prompt"), str) else ""
    first = text.strip().splitlines()[0] if text.strip() else ""
    hit = SET.match(first)
    path = goal_file(event)
    if not path:
        return 0
    old = stored(event)
    if not hit:
        guess = "" if old.get("goal") else inferred(text)
        if guess:
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({"goal": guess, "done": "", "goals": 0, "inferred": True}), encoding="utf-8")
        return 0
    new = {"goal": hit.group(1)[:LONGEST], "done": (hit.group(2) or "")[:LONGEST]}
    if old.get("goal") == new["goal"] and old.get("done") == new["done"]:
        return 0
    new["goals"] = int(old.get("goals", 0)) + 1
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(new), encoding="utf-8")
    out = [said(new), "Work that is not this goal belongs in another session."]
    if new["goals"] > 1:
        out.append(f"This is goal {new['goals']} of this session. One task per session works best: the old one is "
                   "re-read on every turn. /clear is free, and shutdown.stub carries the next step across it.")
    print("\n".join(out))
    return 0


def start(event: dict) -> int:
    source = event.get("source")
    goal = stored(event)
    if source == "compact" and goal.get("goal"):
        print(said(goal) + "  (said again after the compaction)")
    return 0       # no goal set: silent (Max 2026-12-18: what sessions ignore leaves the context; the nag was ignored)


def compact(event: dict) -> int:
    goal = stored(event)
    if goal.get("goal"):
        print("KEEP the session's goal word for word: " + said(goal))
    return 0


def selftest() -> int:
    import contextlib
    import io
    import tempfile
    global ROOT
    problems = []

    def run(step, event: dict) -> str:
        quiet = io.StringIO()
        with contextlib.redirect_stdout(quiet):
            step(event)
        return quiet.getvalue()

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ROOT = Path(tmp).resolve()
        if run(prompt, {"session_id": "s1", "prompt": "goal: x"}) or run(compact, {"session_id": "s1"}):
            problems.append("a folder that is not a git repo must store nothing and say nothing")
        subprocess.run(["git", "init", "-q"], cwd=ROOT, capture_output=True)
        if run(start, {"session_id": "s1", "source": "startup"}).strip():
            problems.append("a fresh start with no goal said something")
        if run(prompt, {"session_id": "s1", "prompt": "please fix the parser. It drops commas."}):
            problems.append("a message that sets no goal printed something")
        if "(inferred from its first message): please fix the parser." not in run(compact, {"session_id": "s1"}):
            problems.append("no goal was inferred from the first message, or the summary was not told it")
        run(prompt, {"session_id": "s1", "prompt": "and now something else entirely"})
        if "please fix the parser" not in run(compact, {"session_id": "s1"}):
            problems.append("a later message replaced the inferred goal")
        run(prompt, {"session_id": "s9", "prompt": "/model opus"})
        if run(compact, {"session_id": "s9"}):
            problems.append("a slash command was taken as a goal")
        first = run(prompt, {"session_id": "s1", "prompt": "goal: ship goal.line | done: python t.py\nmore words"})
        if "ship goal.line" not in first or "`python t.py`" not in first:
            problems.append("a goal and its done-test were not said back")
        if run(prompt, {"session_id": "s1", "prompt": "goal: ship goal.line | done: python t.py"}):
            problems.append("the same goal was said twice")
        if run(start, {"session_id": "s1", "source": "resume"}) or run(start, {"session_id": "s1", "source": "startup"}):
            problems.append("a resumed or started session with a goal was told something")
        if "ship goal.line" not in run(start, {"session_id": "s1", "source": "compact"}):
            problems.append("the goal was not said again after a compaction")
        if "KEEP" not in run(compact, {"session_id": "s1"}):
            problems.append("the compaction summary was not told to keep the goal")
        if "goal 2 of this session" not in run(prompt, {"session_id": "s1", "prompt": "Goal: something else"}):
            problems.append("a second goal in one session was not named as one")
        if "ship goal.line" in run(start, {"session_id": "s2", "source": "compact"}):
            problems.append("one session's goal reached another")
        if run(prompt, {"prompt": "goal: x"}) or run(prompt, {"session_id": "../../x", "prompt": 5}):
            problems.append("an event with no session or a bad prompt was not ignored")
    for line in problems:
        print("  " + line, file=sys.stderr)
    print("GOAL LINE " + ("FAILED" if problems else "OK"))
    return 1 if problems else 0


def main() -> int:
    global ROOT
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv:
        return selftest()
    try:
        event = {} if sys.stdin.isatty() else json.load(sys.stdin)
    except ValueError:
        event = {}
    event = event if isinstance(event, dict) else {}
    # In a git worktree Claude Code runs the main checkout's hooks and names the worktree only in the event,
    # so the checkout judged is the one that holds the file, or the session's folder: never this file's own.
    # Each worktree keeps its own goals, beside its own shutdown stubs.
    asked = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    at = Path(os.path.abspath(str(asked.get("file_path") or event.get("cwd") or ROOT)))
    ROOT = next((tree for tree in ((note.parent / note.read_text(encoding="utf-8", errors="replace").strip()).resolve().parent
                                   for note in (ROOT / ".git" / "worktrees").glob("*/gitdir")) if tree == at.resolve() or tree in at.resolve().parents), ROOT)
    step = prompt if "--prompt" in sys.argv else compact if "--compact" in sys.argv else start
    try:
        return step(event)
    except OSError:
        return 0       # a goal that cannot be stored must never hold a message or a start


if __name__ == "__main__":
    sys.exit(main())
