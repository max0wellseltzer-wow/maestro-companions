"""Save ladder: work climbs three rungs, commit -> push -> merge. A session is told at each rung, then held from NEW work.

    Stop, UserPromptSubmit, PreToolUse (Write|Edit|MultiEdit|NotebookEdit):  python -S -B .claude/hooks/save_ladder.py
    python save_ladder.py --status [<folder>]     the three rungs now, for a person
    python save_ladder.py --selftest

Why: sessions pile up hours of work that is uncommitted, unpushed or never merged; one bad step, a dead container or
a stale branch loses it or makes it unmergeable. Any domain (code, docs, data, notes): it reads only git (files, lines,
commits, ages), never what the files hold. A save point is any moment the work could be shown to someone: a turn ended,
a check passed, a part done. Each rung has a soft line (told) and a hard line (held):

  rung    measures                                                      soft            hard
  commit  files changed or new / lines changed / this session's turns   8 / 400 / 8     25 / 1500 / 20
          since a commit (a new session counts from 0; files and lines do not reset)
  push    commits on no remote (a merged-in master's are on one) /      3 / 2           10 / 24
          hours the oldest has waited
  merge   commits on this branch not in the default / lines / days      15 / 800 / 2    40 / 3000 / 5

Told: at Stop a systemMessage for the owner; at UserPromptSubmit context for Claude: save before starting the new
request, with the command. Said again when a rung climbs or after 8 more turns; silent under every soft line.
Held: past a commit or push hard line, Stop is blocked once per HEAD (never while stop_hook_active), so the session
saves before it ends its turn. Past any hard line, a tool call that writes a file not already changed is refused
(Write, Edit, NotebookEdit, and Bash redirects as hookkit.writes reads them; cp/mv/scripts are not read); editing a
file already changed is allowed (finish it, then save). The merge rung resets when the branch is merged or new work
starts on a fresh branch cut from the default. Nothing is held while a merge, rebase, cherry-pick or revert is under way,
nor before the first commit (`ghm new project` makes none: nothing to come back to, and the first commit is the
owner's), nor when settings ask or deny `git commit`: a headless run (no sure sign of one: a `claude -p` child inherits
its parent's CLAUDE_CODE_ENTRYPOINT) can never save, so a hold would stall it for good (only told).
A tool call that writes no file runs no git.
Push rung skipped with no remote; merge rung skipped on the default branch, on a detached HEAD, or with no default found (origin/HEAD,
origin/main, origin/master, main, master). No git: told once a day that nothing there can be got back.
The default is fetched at most once an hour (10 s cap; a failed fetch also waits the hour). Unset (owner, since 2026-12-19): the Stop line to the owner only. GHM_SAVE=on: told and held as above; soft never holds; off is silent. State: save-ladder.json in the git folder (.claude/ without git).
Cost to a session: 0 bytes under every soft line; ~3 lines when told. Not measured.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)] + [str(p) for p in HERE.parents if p.name == "kits"][:1]   # installed, then in GithubMaster


class _Kit:
    """hookkit, imported on first use: a Bash call that reads only (quiet() below) never pays its ~100 ms."""

    def __getattr__(self, name):
        import hookkit
        globals()["kit"] = hookkit
        return getattr(hookkit, name)


kit = _Kit()
READ_ONLY = {"ls", "cat", "head", "tail", "grep", "rg", "wc", "pwd", "echo", "find", "diff", "stat", "which", "cd", "true",
             "sort", "uniq", "cut", "tr", "date", "env", "printf", "test", "file", "du", "df", "basename", "dirname"}
GIT_READ = {"status", "log", "diff", "show", "branch", "rev-parse", "ls-files", "remote", "blame", "grep", "describe"}


def quiet(raw: str) -> bool:
    """True when this event can ask nothing of the ladder: a tool call that is not an edit tool, or a Bash command with no
    redirect or heredoc whose every part starts with a read-only command (hookkit.writes would find no file in it)."""
    try:
        ev = json.loads(raw or "{}")
        if ev.get("hook_event_name") != "PreToolUse":
            return False
        if ev.get("tool_name") not in EDITS:
            return True
        ask = ev.get("tool_input")
        cmd = str(ask.get("command") or "") if ev["tool_name"] == "Bash" and isinstance(ask, dict) else None
        if not cmd or ">" in cmd or "<<" in cmd:
            return False
        import re
        for part in re.split(r"\|\||&&|[;|\n]", cmd):
            words = part.split()
            if not words:
                continue
            first = words[0].rsplit("/", 1)[-1]
            if first == "git" and len(words) > 1 and words[1] in GIT_READ:
                continue
            if first not in READ_ONLY:
                return False
        return True
    except (ValueError, AttributeError, KeyError, TypeError):
        return False

STATE = "save-ladder.json"
AGAIN = 8                     # turns before the same news is said again
LINES = {                     # rung: (soft, hard), each a tuple in the order of the measures above
    "commit": ((8, 400, 8), (25, 1500, 20)),
    "push": ((3, 2), (10, 24)),
    "merge": ((15, 800, 2), (40, 3000, 5)),
}
EDITS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "Bash"}
KEEP = 20                     # sessions kept in the state file; the oldest go
SAVE = 'git commit -m "savepoint: x"'   # the save a rule must match to stop it


STATUS: dict = {}               # the one `git status` text of a run, by folder (dirty() is read again in reply(): after measure())
ASKED: dict = {}               # git asked ahead, by (folder, args): measure() asks its questions at once, not one by one


def ask_ahead(top, *asks: tuple) -> None:
    """Start these git questions side by side; told() reads each answer once. Read-only questions only."""
    import subprocess
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}     # as kit.git: the folder alone decides
    for args in asks:
        if (str(top), args) not in ASKED:
            try:
                ASKED[str(top), args] = subprocess.Popen(["git", *args], cwd=str(top), stdin=subprocess.DEVNULL,
                                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                                         encoding="utf-8", errors="replace", env=env)
            except OSError:
                pass                    # told() asks again, as kit.git, and gets its ""


def settle() -> None:
    """Wait out every question asked ahead and not read: none is left running, nor answers a later state."""
    for run in ASKED.values():
        run.communicate()
    ASKED.clear()


def told(top, *args: str) -> str:
    """What kit.git(top, *args) prints, from the question asked ahead when it was."""
    run = ASKED.pop((str(top), args), None)
    if run is None:
        return kit.git(top, *args)
    import subprocess
    try:
        return run.communicate(timeout=60)[0]
    except subprocess.SubprocessError:
        run.kill()
        run.communicate()
        return ""


def git(top, *args: str) -> str:
    return told(top, *args).strip()


def is_git(top: Path) -> bool:
    return git(top, "rev-parse", "--is-inside-work-tree") == "true"


def status_text(top: Path) -> str:
    """One `git status` per run (the tree walk is the cost): dirty() and untracked() both read this."""
    key = str(top)
    if key not in STATUS:
        STATUS[key] = told(top, "status", "--porcelain", "-z", "-uall")
    return STATUS[key]


def untracked(top: Path) -> list:
    """The `??` paths of that status (what `ls-files --others --exclude-standard` lists, without a second tree walk)."""
    return [e[3:] for e in status_text(top).split("\0") if e.startswith("?? ")]


def dirty(top: Path) -> set:
    """Paths git status lists (changed, staged, untracked), relative to the checkout. -z: no C-quoting of odd names."""
    out, parts = set(), status_text(top).split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        if len(entry) > 3:
            out.add(entry[3:])
            i += 1 if entry[0] not in "RC" else 2   # a rename is followed by its old name
        else:
            i += 1
    return out


def numstat(text: str) -> int:
    total = 0
    for ln in text.splitlines():
        parts = ln.split("\t")
        total += sum(int(p) for p in parts[:2] if p.isdigit())   # a binary file says "-": 0 lines
    return total


def changed_lines(top: Path) -> int:
    has_head = bool(git(top, "rev-parse", "--verify", "-q", "HEAD"))
    total = numstat(told(top, "diff", "--numstat", "HEAD") if has_head else told(top, "diff", "--numstat", "--cached"))
    for rel in untracked(top)[:300]:
        try:
            path = top / rel
            if path.stat().st_size < 2_000_000:
                total += path.read_bytes().count(b"\n")
        except (OSError, ValueError):   # ValueError: a non-ASCII name the file system encoding cannot spell
            pass
    return total


def default_ref(top: Path) -> str:
    """The branch work is merged into: origin's HEAD, else the first of origin/main, origin/master, main, master."""
    head = git(top, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    if head:
        return head
    for ref in ("origin/main", "origin/master", "main", "master"):
        if git(top, "rev-parse", "--verify", "-q", ref):
            return ref
    return ""


def age(top: Path, *rev: str, unit: float) -> float:
    """How old the oldest commit in `rev` is, in `unit` seconds (0 with none)."""
    stamps = [int(s) for s in told(top, "log", "--format=%ct", *rev).split() if s.isdigit()]
    return (time.time() - min(stamps)) / unit if stamps else 0.0


def level(values: tuple, rung: str) -> int:
    soft, hard = LINES[rung]
    return 2 if any(v >= h for v, h in zip(values, hard)) else 1 if any(v >= s for v, s in zip(values, soft)) else 0


def measure(top: Path, turns: int) -> dict:
    """Each rung: {level, says}. Level 0 under the soft line, 1 past it, 2 past the hard line."""
    STATUS.clear()                      # state moves between calls (and between selftest steps): read it fresh
    try:
        return _measure(top, turns)
    finally:
        settle()


def _measure(top: Path, turns: int) -> dict:
    ask_ahead(top, ("status", "--porcelain", "-z", "-uall"), ("rev-parse", "--verify", "-q", "HEAD"), ("diff", "--numstat", "HEAD"),
        ("rev-parse", "--abbrev-ref", "HEAD"), ("remote",),
        ("rev-list", "--count", "HEAD", "--not", "--remotes"), ("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"),
        ("rev-parse", "--verify", "-q", "origin/main"), ("rev-parse", "--verify", "-q", "origin/master"))
    out = {}
    files = dirty(top)
    if files:
        lines = changed_lines(top)
        lv = level((len(files), lines, turns), "commit")
        out["commit"] = {"level": lv, "says": f"commit: {len(files)} files, {lines} lines unsaved, {turns} turns since "
                         'the last commit -> `git add -A && git commit -m "savepoint: <what works now>"`'}
    branch = git(top, "rev-parse", "--abbrev-ref", "HEAD")
    if git(top, "remote"):
        rev = ["HEAD", "--not", "--remotes"]   # on no remote at all: a merge brings in master's commits, already saved
        ask_ahead(top, ("log", "--format=%ct", *rev))
        ahead = int(git(top, "rev-list", "--count", *rev) or 0)
        if ahead:
            hours = age(top, *rev, unit=3600)
            lv = level((ahead, hours), "push")
            how = (f"`git push -u origin {branch}`" if branch != "HEAD" else
                   "`git switch -c <name>` (HEAD is detached), then `git push -u origin <name>`")
            out["push"] = {"level": lv, "says": f"push: {ahead} commits not on the remote, oldest {hours:.0f}h -> {how}"}
    base = default_ref(top)
    if base and branch not in ("HEAD", base.split("/", 1)[-1]):
        ask_ahead(top, ("rev-list", "--count", f"{base}..HEAD"), ("diff", "--shortstat", f"{base}...HEAD"),
            ("log", "--format=%ct", f"{base}..HEAD"))
        ahead = int(git(top, "rev-list", "--count", f"{base}..HEAD") or 0)
        if ahead:
            short = git(top, "diff", "--shortstat", f"{base}...HEAD")
            lines = sum(int(w) for w, nxt in zip(short.split(), short.split()[1:]) if w.isdigit() and nxt.startswith(("insert", "delet")))
            days = age(top, f"{base}..HEAD", unit=86400)
            lv = level((ahead, lines, days), "merge")
            out["merge"] = {"level": lv, "says": f"merge: branch {branch} holds {ahead} commits, {lines} lines not in "
                            f"{base}, oldest {days:.1f} days -> stop adding; push, open its PR, get it merged, then cut "
                            f"the next work from {base}"}
    return {k: v for k, v in out.items() if v["level"]}


def freshen(top: Path, marks: dict) -> bool:
    """A stale origin/<default> calls merged work unmerged (a false hold). Fetch that one branch, quietly, at most once
    an hour and for 10 seconds at most; True when fetched (measure again)."""
    base = default_ref(top)
    if not base.startswith("origin/") or time.time() - float(marks.get("fetched", 0)) < 3600:
        return False
    marks["fetched"] = time.time()
    import subprocess
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_TERMINAL_PROMPT": "0"}
    try:
        subprocess.run(["git", "fetch", "-q", "origin", base.split("/", 1)[1]], cwd=str(top), env=env,
                       capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def midway(top: Path) -> str:
    """A merge, rebase, cherry-pick or revert under way, by name ('' when none). Finishing it IS the save, so nothing is
    held then (found 2026-12-05: the ladder refused the commands that resolve a merge conflict)."""
    gitdir = kit.home(top)
    for name, what in (("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"), ("rebase-apply", "rebase"),
                       ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert")):
        if (gitdir / name).exists():
            return what
    return ""


def unsavable(top: Path) -> bool:
    """Settings that ask or deny `git commit`: a headless run can never commit (found 2026-12-11: a `ghm new project`
    build, born past the hard line, could write neither code nor its handoff). Headless cannot be told apart: a
    `claude -p` child inherits its parent's CLAUDE_CODE_ENTRYPOINT (remote_desktop, cli), so any session is only told."""
    import fnmatch
    for path in (top / ".claude/settings.json",top / ".claude/settings.local.json", Path.home() / ".claude/settings.json"):
        try:
            rules = json.loads(path.read_text(encoding="utf-8")).get("permissions") or {}
            for rule in (rules.get("ask") or []) + (rules.get("deny") or []):   # one that matches the save itself
                tool, _, pat = str(rule).partition("(")                         # (not `git commit*--no-verify*`)
                if tool in ("Bash", "PowerShell") and fnmatch.fnmatchcase(SAVE, (pat[:-1] or "*").replace(":*", "*")):
                    return True
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    return False


def rung_rose(before: str | None, rungs: dict) -> bool:
    """News: a rung that was not there, or one at a higher level, since `before` (the key last said). A rung that went
    away (a commit made) is no news."""
    if before is None:
        return True
    was = {part[:-1]: int(part[-1]) for part in before.split(",") if part and part[-1].isdigit()}
    return any(r["level"] > was.get(k, 0) for k, r in rungs.items())


def words(rungs: dict, held: bool) -> str:
    head = ("[save.ladder] HELD: past a hard line, new files are refused until this is saved."
            if held else "[save.ladder] SAVE POINT: work is piling up unsaved.")
    return "\n".join([head] + ["  " + r["says"] for r in rungs.values()])


def reply(ev: dict) -> dict | None:
    # Unset means "owner" since 2026-12-19 (Max: "cut down on what claude can use automatically with no user
    # command"): the Stop line to the owner only; no text for Claude, no held stop, no refused write.
    # GHM_SAVE=on brings back telling Claude and holding; soft tells without holding; off is silent.
    mode = (os.environ.get("GHM_SAVE") or "owner").lower()
    if mode == "off" or (mode == "owner" and ev.get("hook_event_name") != "Stop"):
        return None
    name, ask = ev.get("hook_event_name") or "", ev.get("tool_input") if isinstance(ev.get("tool_input"), dict) else {}
    paths = [p for p in kit.writes(ev.get("tool_name"), ask) if not p.startswith("(")] if ev.get("tool_name") in EDITS else []
    if name == "PreToolUse" and not paths:
        return None                    # writes no file (most Bash calls): nothing to hold, so no git (18 runs: 128 -> 58 ms)
    top = kit.root(ev)
    ask_ahead(top, ("rev-parse", "--is-inside-work-tree"), ("rev-parse", "--verify", "-q", "HEAD"))
    if not is_git(top):
        settle()
        if name != "Stop":
            return None
        marks = kit.load(top, STATE)
        if time.time() - float(marks.get("nogit", 0)) < 86400:
            return None
        kit.save(top, STATE, {**marks, "nogit": time.time()})
        return {"systemMessage": f"[save.ladder] {top} has no git: nothing here can be got back. Save points need "
                                 "`git init` and a first commit."}
    sid, head = str(ev.get("session_id") or "-"), git(top, "rev-parse", "--verify", "-q", "HEAD")
    marks = kit.load(top, STATE)
    mark = marks.get(sid) if isinstance(marks.get(sid), dict) else {}
    if mark.get("head") != head:
        # what was said lives on across a commit: else the rung still standing (an unmerged branch) was said again
        # after every commit (2026-12-18: 5 times in one session, cache_hookbytes.py --breed)
        mark = {"head": head, "turns": 0, "held": mark.get("held", ""),
                **{k: v for k, v in mark.items() if k.startswith("key")}, **{k: 0 for k in mark if k.startswith("said")}}
    if name == "Stop":
        mark["turns"] += 1
    rungs = measure(top, mark["turns"])
    if "merge" in rungs and freshen(top, marks):
        rungs = measure(top, mark["turns"])
    for k in [k for k in mark if k.startswith("key")]:       # a rung that went away is forgotten: when it comes back (new work after a commit) that is news
        mark[k] = ",".join(f"{part[:-1]}{min(int(part[-1]), rungs[part[:-1]]['level'])}" for part in str(mark[k]).split(",") if part[:-1] in rungs)
    hard = mode not in ("soft", "owner") and head != "" and any(r["level"] == 2 for r in rungs.values()) and not midway(top) and not unsavable(top)
    answer = None
    if name == "PreToolUse" and hard:
        here, changed, new = Path(ev.get("cwd") or top), dirty(top), []
        for path in paths:                                         # Bash redirects too, not only Write/Edit
            try:
                rel = (Path(path) if Path(path).is_absolute() else here / path).resolve().relative_to(top.resolve()).as_posix()
            except (ValueError, OSError):
                continue                                           # outside the checkout: not this work
            if rel not in changed and not git(top, "check-ignore", rel):
                new.append(rel)
        if new:
            answer = kit.deny(words(rungs, True) + f"\nRefused: {', '.join(new)} is not changed yet. Editing files "
                              "already changed is allowed; save (the commands above), then go on. GHM_SAVE=soft turns holding off.")
    elif name in ("Stop", "UserPromptSubmit") and rungs:
        key = ",".join(f"{k}{r['level']}" for k, r in rungs.items())
        climbed = rung_rose(mark.get("key" + name), rungs)   # each channel apart: Stop tells the owner, a prompt Claude
        if name == "Stop" and hard and not ev.get("stop_hook_active") and mark.get("held") != head and \
                any(rungs.get(k, {}).get("level") == 2 for k in ("commit", "push")):
            mark["held"] = head
            answer = kit.block(words(rungs, True) + "\nSave now (commit, then push), then end the turn.")
        elif climbed or mark["turns"] - mark.get("said" + name, -AGAIN) >= AGAIN:
            mark["key" + name], mark["said" + name] = key, mark["turns"]
            text = words(rungs, hard)
            answer = {"systemMessage": text} if name == "Stop" else kit.context(
                "UserPromptSubmit", text + "\nBefore starting this request: save what the last one made (if it is "
                "a separate piece of work), or say why not.")
    marks.pop(sid, None)
    marks[sid] = mark                                      # newest last; only the last KEEP sessions are kept
    sessions = [k for k, v in marks.items() if isinstance(v, dict)]
    for old in sessions[:-KEEP]:
        marks.pop(old)
    kit.save(top, STATE, marks)
    return answer


def status(top: Path) -> int:
    if not is_git(top):
        print(f"{top}: no git, nothing can be got back.")
        return 1
    rungs = measure(top, 0)
    if "merge" in rungs and freshen(top, {}):
        rungs = measure(top, 0)
    held = any(r["level"] == 2 for r in rungs.values()) and git(top, "rev-parse", "--verify", "-q", "HEAD") != ""
    print(words(rungs, held) if rungs else f"{top}: under every soft line. Saved.")
    return 1 if rungs else 0


def selftest() -> int:
    """Run with GHM_SAVE=on (the full ladder): one the shell set (=off for a bench exam, 2026-12-11) made every
    line fail; unset is now owner-only, checked at the end of _selftest."""
    held = os.environ.pop("GHM_SAVE", None)
    os.environ["GHM_SAVE"] = "on"
    try:
        return _selftest()
    finally:
        if held is not None:
            os.environ["GHM_SAVE"] = held
        else:
            os.environ.pop("GHM_SAVE", None)


def _selftest() -> int:
    import shutil
    import tempfile
    top, bad, born = kit.sandbox(), [], Path(tempfile.mkdtemp(prefix="ladder-unborn-"))
    bad += ["a rung that went away was news"] * rung_rose("commit1,merge1", {"merge": {"level": 1}})
    bad += ["a rung that climbed was no news"] * (not rung_rose("merge1", {"merge": {"level": 2}}))
    bad += ["a new rung was no news"] * (not rung_rose("merge1", {"merge": {"level": 1}, "push": {"level": 1}}))
    kit.git(born, "init", "-q")                                   # `ghm new project`: 30 files, no commit, any entrypoint
    for i in range(30):
        (born / f"f{i}.txt").write_text("x\n", encoding="utf-8")
    unborn = lambda **m: reply({"cwd": str(born), "session_id": "s0", **m})  # noqa: E731
    bad += ["no commit yet: a new file refused (an unattended build deadlocks)"] * bool(unborn(
        hook_event_name="PreToolUse", tool_name="Write", tool_input={"file_path": str(born / "handoff.md")}))
    said = unborn(hook_event_name="Stop")
    bad += ["no commit yet: Stop held, or not told"] * (not said or "decision" in said or "commit: 30 files" not in str(said))
    os.environ["CLAUDE_CODE_ENTRYPOINT"] = "cli"                 # a person's session, even when run from claude -p
    ev = lambda name, **more: reply({"cwd": str(top), "session_id": "s1", "hook_event_name": name, **more})  # noqa: E731
    stop, prompt = (lambda **m: ev("Stop", **m)), (lambda: ev("UserPromptSubmit"))
    write = lambda rel: ev("PreToolUse", tool_name="Write", tool_input={"file_path": str(top / rel)})  # noqa: E731
    commit = lambda msg: (kit.git(top, "add", "-A"), kit.git(top, "commit", "-q", "--no-verify", "-m", msg))  # noqa: E731
    bad += ["spoke on a clean tree"] * any([stop(), prompt(), write("x.txt")])
    for i in range(9):
        (top / f"f{i}.txt").write_text("x\n", encoding="utf-8")
    said = stop()
    bad += ["9 files: no commit nudge at Stop"] * (not said or "commit: 9 files" not in said.get("systemMessage", ""))
    bad += ["Stop turns not counted (clean Stop plus this one = 2)"] * ("2 turns since" not in str(said))
    said = prompt()
    bad += ["Claude not told at the next prompt"] * (not said or "commit: 9 files" not in str(said))
    bad += ["a prompt counted as a turn"] * ("2 turns since" not in str(said))
    bad += ["prompt repeated it too soon"] * bool(prompt())
    bad += ["soft line refused a new file"] * bool(write("new.txt"))
    for i in range(9, 24):
        (top / f"f{i}.txt").write_text("x\n", encoding="utf-8")
    bad += ["24 files: held below the hard line"] * bool((stop() or {}).get("decision"))
    (top / "f24.txt").write_text("x\n", encoding="utf-8")
    said = stop()
    bad += ["25 files: Stop not held"] * (not said or said.get("decision") != "block")
    bad += ["Stop held twice for one HEAD"] * bool((stop() or {}).get("decision"))
    (top / "f25.txt").write_text("x\n", encoding="utf-8")
    bad += ["Stop held twice in a row"] * bool((stop(stop_hook_active=True) or {}).get("decision"))
    bad += ["hard line let a new file through"] * (not write("new.txt"))
    bad += ["hard line refused editing a changed file"] * bool(write("f3.txt"))
    (top / ".claude").mkdir()
    (top / ".claude/settings.json").write_text('{"permissions": {"deny": ["Edit(.githooks/pre-commit)", '
                                               '"Bash(git commit*--no-verify*)"]}}', encoding="utf-8")
    bad += ["a deny that leaves a plain commit free turned holding off"] * (not write("new.txt"))
    (top / ".claude/settings.json").write_text('{"permissions": {"ask": ["Bash(git commit*)"]}}', encoding="utf-8")
    bad += ["a session asked before a commit refused a new file (if headless, a deadlock)"] * bool(write("new.txt"))
    os.environ["CLAUDE_CODE_ENTRYPOINT"] = "sdk-cli"
    bad += ["headless run that can never commit refused a new file (deadlock)"] * bool(write("handoff.md"))
    os.environ["CLAUDE_CODE_ENTRYPOINT"] = "remote_desktop"       # a `claude -p` child of a desktop session inherits it
    bad += ["inherited entrypoint, commits, ask rule: new file refused (headless deadlock)"] * bool(write("handoff.md"))
    os.environ["CLAUDE_CODE_ENTRYPOINT"] = "cli"
    (top / ".claude/settings.json").unlink()                       # no rule: held again from here on
    bash = lambda c: ev("PreToolUse", tool_name="Bash", tool_input={"command": c})  # noqa: E731
    bad += ["hard line let a Bash redirect make a new file"] * (not bash("echo hi > made.txt"))
    bad += ["hard line refused a Bash append to a changed file"] * bool(bash("echo hi >> f3.txt"))
    # named in bytes: where the file-system encoding is ASCII (LC_ALL=C) a str path with an accent cannot be made
    Path(os.fsdecode(os.fsencode(top) + os.sep.encode() + "café notes.txt".encode("utf-8"))).write_bytes(b"x\n")
    bad += ["an odd-named changed file was read as new"] * bool(write("café notes.txt"))
    bad += ["file outside the checkout refused"] * bool(write(str(Path(tempfile.gettempdir()) / "elsewhere.txt")))
    os.environ["GHM_SAVE"] = "soft"
    bad += ["GHM_SAVE=soft still held"] * bool(write("new.txt"))
    os.environ["GHM_SAVE"] = "off"
    bad += ["GHM_SAVE=off spoke"] * bool(stop() or prompt())
    os.environ.pop("GHM_SAVE")
    bad += ["unset GHM_SAVE told Claude or refused a write"] * bool(prompt() or write("newer.txt"))
    os.environ["GHM_SAVE"] = "on"
    commit("save")
    bad += ["silent after a commit on the default branch (no remote)"] * bool(stop() or prompt())
    os.environ["GHM_SAVE"] = "soft"
    for i in range(9):
        (top / f"again{i}.txt").write_text("x\n", encoding="utf-8")
    first = str(stop())
    commit("saved again")
    stop()
    for i in range(9):
        (top / f"more{i}.txt").write_text("x\n", encoding="utf-8")
    bad += ["new unsaved files after a commit are not named until 8 turns later"] * ("commit: 9 files" not in first or "commit: 9 files" not in str(stop()))
    bad += ["the same pile is named twice in a row"] * bool(stop())
    commit("and again")
    os.environ["GHM_SAVE"] = "on"
    base = git(top, "rev-parse", "--abbrev-ref", "HEAD")
    kit.git(top, "checkout", "-q", "-b", "feat")
    for i in range(16):
        (top / "work.txt").write_text(f"{i}\n", encoding="utf-8")
        commit(f"c{i}")
    said = stop()
    bad += ["16 commits off the default: no merge nudge"] * (not said or "merge: branch feat holds 16" not in said.get("systemMessage", ""))
    for i in range(16, 41):
        (top / "work.txt").write_text(f"{i}\n", encoding="utf-8")
        commit(f"c{i}")
    bad += ["41 commits off the default: new file let through"] * (not write("new2.txt"))
    kit.git(top, "checkout", "-q", base)
    kit.git(top, "checkout", "-q", "-b", "fresh")
    bad += ["fresh branch from the default still held"] * bool(write("new2.txt") or stop())
    remote = Path(tempfile.mkdtemp(prefix="ladder-remote-"))
    kit.git(remote, "init", "-q", "--bare")
    kit.git(top, "remote", "add", "origin", str(remote))
    kit.git(top, "push", "-q", "-u", "origin", "fresh")
    for i in range(4):
        (top / "p.txt").write_text(f"{i}\n", encoding="utf-8")
        commit(f"p{i}")
    said = stop()
    bad += ["4 unpushed commits: no push nudge"] * (not said or "push: 4 commits" not in said.get("systemMessage", ""))
    kit.git(top, "push", "-q", "origin", base)
    old = git(top, "rev-parse", f"origin/{base}")
    kit.git(top, "checkout", "-q", "feat")
    bad += ["41 commits off origin's default: new file let through"] * (not write("new3.txt"))
    kit.git(top, "push", "-q", "origin", f"feat:{base}")                 # merged on the remote...
    kit.git(top, "update-ref", f"refs/remotes/origin/{base}", old)      # ...but this clone has not heard
    kit.save(top, STATE, {**kit.load(top, STATE), "fetched": 0})
    bad += ["stale origin ref: merged work still held"] * bool(write("new3.txt"))
    kit.git(top, "checkout", "-q", "fresh")
    kit.git(top, "push", "-q", "origin", "fresh")
    kit.git(top, "fetch", "-q", "origin")
    kit.git(top, "merge", "-q", "--no-edit", f"origin/{base}")       # brings in 41 commits already on the remote
    said = stop()
    bad += ["a merge of pushed commits counted them as unpushed"] * ("push:" in str(said))
    (top / "clash.txt").write_text("ours\n", encoding="utf-8")
    commit("ours")
    kit.git(top, "checkout", "-q", "-b", "other", f"origin/{base}")
    (top / "clash.txt").write_text("theirs\n", encoding="utf-8")
    commit("theirs")
    kit.git(top, "checkout", "-q", "fresh")
    for i in range(30):
        (top / f"m{i}.txt").write_text("x\n", encoding="utf-8")
    kit.git(top, "merge", "-q", "other")                               # conflicts: MERGE_HEAD is there
    bad += ["test setup: no merge under way"] * (midway(top) != "merge")
    bad += ["held a write in the middle of a merge"] * bool(write("resolved.txt"))
    plain = Path(tempfile.mkdtemp(prefix="ladder-nogit-"))
    first = reply({"cwd": str(plain), "session_id": "s", "hook_event_name": "Stop"})
    bad += ["no git: not told"] * (not first or "git init" not in first.get("systemMessage", ""))
    bad += ["no git: told twice in a day"] * bool(reply({"cwd": str(plain), "session_id": "s", "hook_event_name": "Stop"}))
    import contextlib
    import io
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        code = status(top)
    bad += [f"--status said nothing of the rungs (exit {code})"] * (code != 1 or "files" not in said.getvalue())
    for path in (top, remote, plain, born):
        shutil.rmtree(path, ignore_errors=True)
    return kit.report("SAVE LADDER", bad)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--selftest"]:
        sys.exit(selftest())
    if sys.argv[1:2] == ["--status"]:
        sys.exit(status(Path(sys.argv[2] if len(sys.argv) > 2 else ".").resolve()))
    if sys.stdin is not None and not sys.stdin.isatty():
        raw = sys.stdin.read()
        if quiet(raw):
            sys.exit(0)
        import io
        sys.stdin = io.StringIO(raw)
    kit.run(reply)
