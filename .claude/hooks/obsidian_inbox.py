"""obsidian.inbox: At session start, name each vault note the owner changed since the last session ended, and the code it points to, found through graphify's graph.

    SessionStart (startup), Stop hook:  python -S -B .claude/hooks/obsidian_inbox.py --hook
    python obsidian_inbox.py --selftest

Stop: notes the time (hookkit's state folder: .git/obsidian_inbox.json in a repo), says nothing. What a session
wrote before it stopped is then older than the mark, so only what changed between sessions (the owner, in Obsidian)
is told. Known gap, kept for cheapness: a note the owner edits WHILE a session runs is older than that session's
last Stop, so it is not told; the owner edits between sessions. Cost: one walk of the checkout's folders at start
(pruned by folder name, not measured on a large Windows repo).
SessionStart: every Markdown note changed after the mark, newest first, at most NOTES of them, one line each: the
note, how long ago, and the code it names, as `[[wikilinks]]` or `backticked` names, each looked up with
`graphify def <name>` (file:line). A name the graph does not hold is shown as it is; no graphify on this PC: names
only. Then the mark moves to now. Silent when nothing changed, and on the first start (it only sets the mark).
Folders never read: .git, .claude, .obsidian, graphify-out, node_modules, archived, __pycache__. At most LOOKUPS
`graphify def` calls a start, each with a 2-second limit.
Standard library only (checkup's `stdlib` check): it runs as `python -S`. The helpers: loadout/kits/hookkit.py.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)] + [str(p) for p in HERE.parents if p.name == "kits"][:1]
import hookkit as kit  # noqa: E402

STATE = "obsidian_inbox.json"
SKIP = {".git", ".claude", ".obsidian", "graphify-out", "node_modules", "archived", "__pycache__"}
NOTES, NAMES, CAP, LOOKUPS = 8, 3, 1200, 6
LINK = re.compile(r"\[\[([^\]|#]+)")
TICK = re.compile(r"`([A-Za-z_][\w.]{2,60})(?:\(\))?`")


def changed(top: Path, since: float) -> list[tuple[float, Path]]:
    found = []
    for folder, dirs, files in os.walk(top):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for name in files:
            if name.endswith(".md"):
                path = Path(folder) / name
                try:
                    when = path.stat().st_mtime
                except OSError:
                    continue
                if when > since:
                    found.append((when, path))
    return sorted(found, reverse=True)


def names(text: str) -> list[str]:
    seen = [n.strip() for n in LINK.findall(text)] + TICK.findall(text)
    return list(dict.fromkeys(n for n in seen if n))[:NAMES]


def where(top: Path, name: str, tool: str | None) -> str:
    """`name path:line` when `graphify def` finds it (exit 0, first word `path:line`), else the name alone."""
    if not tool:
        return name
    try:
        done = subprocess.run([tool, "def", name], cwd=top, capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return name
    words = done.stdout.split()
    first = words[0] if done.returncode == 0 and words else ""
    return f"{name} {first}" if re.fullmatch(r"[^\s:]+:\d+", first) else name


def ago(seconds: float) -> str:
    return f"{int(seconds // 60)} min" if seconds < 3600 else f"{seconds / 3600:.0f} h" if seconds < 172800 \
        else f"{seconds / 86400:.0f} d"


def reply(ev: dict) -> dict | None:
    top, now = kit.root(ev), time.time()
    mark = kit.load(top, STATE).get("mark")
    kit.save(top, STATE, {"mark": now})
    if ev.get("hook_event_name") != "SessionStart" or not mark:
        return None
    notes = changed(top, float(mark))
    if not notes:
        return None
    tool, budget = shutil.which("graphify"), LOOKUPS
    lines = []
    for when, path in notes[:NOTES]:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        code = []
        for name in names(text):
            code.append(where(top, name, tool if budget > 0 else None))
            budget -= 1
        lines.append(f"- {path.relative_to(top).as_posix()} ({ago(now - when)} ago)"
                     + (f": names {', '.join(code)}" if code else ""))
    more = len(notes) - NOTES
    head = ("[obsidian.inbox] notes changed since the last session (the owner, in Obsidian): read one before "
            "asking about it")
    kept = []
    for line in lines:                                   # whole lines only, and the count of the rest always fits
        if len("\n".join([head, *kept, line])) > CAP - 20:
            break
        kept.append(line)
    more = len(notes) - len(kept)
    return kit.context("SessionStart", "\n".join([head, *kept]) + (f"\n(+{more} more)" if more > 0 else ""))


def selftest() -> int:
    top = kit.sandbox()
    ev = lambda name, **kw: {"hook_event_name": name, "cwd": str(top), **kw}
    bad = ["spoke on the first start"] * (reply(ev("SessionStart")) is not None)
    bad += ["spoke with nothing changed"] * (reply(ev("SessionStart")) is not None)
    (top / "notes").mkdir()
    (top / "notes" / "session.md").write_text("old work", encoding="utf-8")
    bad += ["spoke at Stop"] * (reply(ev("Stop")) is not None)
    bad += ["told a note written before Stop"] * (reply(ev("SessionStart")) is not None)
    time.sleep(0.05)
    (top / "notes" / "rtk.md").write_text("Tried [[rtk_guard]], saved 0%. See `session_row()`.", encoding="utf-8")
    (top / ".claude" / "hidden.md").parent.mkdir(exist_ok=True)
    (top / ".claude" / "hidden.md").write_text("x", encoding="utf-8")
    said = reply(ev("SessionStart"))
    text = said["hookSpecificOutput"]["additionalContext"] if said else ""
    bad += [f"the owner's note not told ({text!r})"] * ("notes/rtk.md" not in text)
    bad += ["its names not told"] * ("rtk_guard" not in text or "session_row" not in text)
    bad += ["a skipped folder was read"] * ("hidden.md" in text)
    bad += ["a note before the mark was told"] * ("session.md" in text)
    bad += ["told twice"] * (reply(ev("SessionStart")) is not None)
    many = top / "many"
    many.mkdir()
    for n in range(30):
        (many / f"n{n:02d}.md").write_text("x" * 300, encoding="utf-8")
    said = reply(ev("SessionStart"))["hookSpecificOutput"]["additionalContext"]
    bad += ["over CAP, or the rest not counted"] * (len(said) > CAP or "more)" not in said.splitlines()[-1])
    bad += ["names wrong"] * (names("[[A b|alias]] [[C#h]] `x.y()` `no space ok`") != ["A b", "C", "x.y"])
    bad += ["ago is wrong at its edges"] * ([ago(x) for x in (120, 3599, 3600, 7200, 172799, 172800, 259200)]
                                            != ["2 min", "59 min", "1 h", "2 h", "48 h", "2 d", "3 d"])
    if os.name != "nt":                                          # a stand-in for graphify: logs each call, finds src/x.py:1
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        fake = tmp / "graphify"
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{tmp / "log"}"\n[ "$2" = fail ] && exit 1\necho src/x.py:1 extra\n', encoding="utf-8", newline="\n")
        fake.chmod(0o755)
        bad += ["a found name has no path:line"] * (where(top, "thing", str(fake)) != "thing src/x.py:1")
        bad += ["a lookup that failed still gave a place"] * (where(top, "fail", str(fake)) != "fail")
        bad += ["no tool did not give the bare name"] * (where(top, "thing", None) != "thing")
        bad += ["a tool that is not there broke the lookup"] * (where(top, "thing", str(tmp / "nope")) != "thing")
        silent = tmp / "silent"
        silent.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8", newline="\n")
        silent.chmod(0o755)
        bad += ["a tool that said nothing gave a place"] * (where(top, "thing", str(silent)) != "thing")
        (tmp / "log").write_text("", encoding="utf-8")
        was = shutil.which
        shutil.which = lambda name: str(fake)
        try:
            lk = top / "lk"
            lk.mkdir()
            time.sleep(0.05)
            for n in range(NOTES + 1):
                (lk / f"w{n}.md").write_text(f"[[name{n}]]", encoding="utf-8")
            said = reply(ev("SessionStart"))
        finally:
            shutil.which = was
        text = said["hookSpecificOutput"]["additionalContext"] if said else ""
        calls = len((tmp / "log").read_text(encoding="utf-8").split("\n")) - 1
        bad += [f"lookups were {calls}, not {LOOKUPS}"] * (calls != LOOKUPS)
        bad += ["one note over NOTES not counted"] * ("(+1 more)" not in text or "src/x.py:1" not in text)
    if (HERE / "install.py").is_file():     # the installer copies the hook and wires it (absent once installed)
        import subprocess
        repo = kit.sandbox()
        done = subprocess.run([sys.executable, "-B", str(HERE / "install.py"), str(repo)], capture_output=True, text=True)
        wired = repo / ".claude" / "settings.json"
        bad += ["install.py did not copy and wire obsidian_inbox.py"] * (
            done.returncode != 0 or not (repo / ".claude" / "hooks" / "obsidian_inbox.py").is_file()
            or "obsidian_inbox.py" not in (wired.read_text(encoding="utf-8") if wired.is_file() else ""))
    return kit.report("OBSIDIAN INBOX", bad)


if __name__ == "__main__":
    sys.exit(selftest()) if sys.argv[1:2] == ["--selftest"] else kit.run(reply)
