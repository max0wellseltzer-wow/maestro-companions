"""The shutdown ritual, run by a hook so nobody has to remember it. Installed by shutdown.stub as
.claude/hooks/shutdown_stub.py. Standard library only. No model is called: every line is read off git or the
session's own transcript.

Cal Newport's shutdown ritual: before stopping, write down what is open and the next step, then stop. Leroy &
Glomb (2018) measured the same: a short "ready-to-resume" plan cuts the attention left behind on unfinished work.
An agent session has the same problem in machine form: the next session starts cold and explores again what the
last one already knew. A handoff note fixes that, but only when somebody remembers to write one.

  SessionEnd   (also fired by /clear) and PreCompact: write a stub, facts only, into the checkout's own git
               folder: <git dir>/ghm-shutdown/<time>_<session>.md. Never tracked, never a stray, one per worktree.
               It holds: when and why the session ended, the branch, the session's goal (goal.line's file
               <git dir>/ghm-goal/<session>.json, when that kit is installed), the commits made during the
               session, the files left uncommitted, and the session's own last words on what is open (the
               OPEN / Next / Not done block of its last reply, else its last lines). The newest KEEP stay.
               At SessionEnd it also runs the end-of-session upkeep (idea #54, 2026-12-18: one sweep instead of
               separate hooks), each script found in .claude/hooks/ or this repo's loadout/checks/, side by side,
               UPKEEP_CAP seconds each: nap.stale (cards idle 30 days),
               sweep.project's stray_check (files outside the layout), and a handoff check (one written in a
               handoff folder since the session began?). What they say goes into the stub, so the next start sees it.
  SessionStart (startup and clear only): print the newest stub once, at most CAP bytes, then never again.
               A resumed or compacted session already has the context, so it is told nothing.
               Then what earlier sessions left OPEN and nobody closed: each line a last reply put under OPEN is kept
               (<git dir>/ghm-shutdown/open.json) and said at every fresh start until it is closed, SHOWS times or
               OPEN_DAYS at most. The stub alone was shown once, and only the newest: what the session before last
               left open, or one of two that ended together, was never said again (Deck: a handoff's Watch becomes a
               question that rides along until someone answers it; built in 2026-12-24).
  Stop         (only with the variant shutdown.stub+ask): when files are left uncommitted and the reply that
               ends the turn says nothing on what is left (no RESULT / FILES / OPEN / Next line), send the
               session back once to say it. Once per session, never on a turn already sent back
               (stop_hook_active), so it cannot loop. The stub then carries the session's own words.

It prints nothing at the end of a session and nothing at a start with no new stub. Only --ask refuses, once.

    --end | --start | --ask     what Claude Code runs (install.py wires the first two, +ask the third)
    open                        what is still open, with its id;  done ID ...  closes it
    --selftest
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = next((p for p in HERE.parents if (p / ".git").exists() or (p / ".claude").is_dir()), HERE.parent)   # copied, or where it lives
_SESSION = os.environ.get("CLAUDE_PROJECT_DIR")   # run from a plugin, this file is in none of the session's folders:
if _SESSION and Path(_SESSION).is_dir() and Path(_SESSION).resolve() not in (ROOT, *HERE.parents):
    ROOT = Path(_SESSION).resolve()               # the session's repo, which Claude Code names to every hook
FOLDER = "ghm-shutdown"     # in the checkout's git folder
GOALS = "ghm-goal"          # goal.line writes <git dir>/ghm-goal/<session>.json
KEEP = 10                   # stubs kept; older ones are deleted
CAP = 1500                  # bytes printed at the next start
FILES = 15                  # uncommitted files named; past this they are counted
COMMITS = 10
BOOK, SHOWS, OPEN_DAYS, OPEN_TOLD, OPEN_KEPT = "open.json", 6, 14, 5, 40     # told: items said at one start
NOTHING = re.compile(r"^\W*(none|nothing|no|n/?a|-)?\W*$|^\W*(none|nothing)\b[^,;:]{0,30}$", re.I)
LABEL = re.compile(r"^\W*(result|files|open|next|done|not done|waiting on|left|todo|still to do|falsifier)\b\W*:", re.I)
UPKEEP = (("idle cards", "nap_stale.py", ["--days", "30"]),
          ("strays", "stray_check.py", []), ("memory", "memory.py", ["learn"]))
UPKEEP_CAP = 5              # seconds each; they run side by side
HANDOFFS = ("handoffs", "docs/80-sessions/handoffs", "brain/handoffs")
SAID_WORDS = re.compile(r"^\W*(result|files|open|next|not done|waiting on)\b", re.I)   # what +ask looks for
OPEN_WORDS = re.compile(r"^\W*(open|next|not done|waiting on|left|todo|still to do)\b", re.I)


def git(*args: str) -> list[str]:
    try:
        done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line for line in done.stdout.splitlines() if line.strip()] if done.returncode == 0 else []


def home() -> Path | None:
    """The checkout's own git folder: in a git worktree that is .git/worktrees/<name>, so each keeps its own stubs."""
    found = git("rev-parse", "--absolute-git-dir")
    return Path(found[0]) if found else None


def transcript_lines(path: str) -> list[dict]:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except (OSError, TypeError, ValueError):
        return []
    out = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def reply_text(item: dict) -> str:
    content = (item.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content or [] if isinstance(part, dict) and part.get("type") == "text")


def open_block(lines: list[dict]) -> tuple[str, list[str]]:
    """The session's own last words on what is left: the OPEN / Next / Not done block of its last reply that has
    text, else that reply's last three lines."""
    for item in reversed(lines):
        if item.get("type") != "assistant" or item.get("isSidechain"):
            continue
        text = [line.rstrip() for line in reply_text(item).splitlines() if line.strip()]
        if not text:
            continue
        for at, line in enumerate(text):
            if OPEN_WORDS.match(line):
                return "what the last reply says is open", [line[:200] for line in text[at:at + 8]]
        return "the last reply ended with", [line[:200] for line in text[-3:]]
    return "", []


def open_items(lines: list[dict]) -> list[str]:
    """What the session's last reply lists under OPEN / Not done / Waiting on: one item a line or bullet, [] for none.
    Next: is the first step of the same work, so it is an item only when nothing is listed."""
    label, block = open_block(lines)
    if not label.startswith("what the last reply says"):
        return []
    items, step, on = [], [], ""
    for line in block:
        found = LABEL.match(line)
        if found:
            on = found.group(1).lower()
            line = line[found.end():]
        elif not re.match(r"^\s*(?:[-*+\u2022]|\d+[.)])\s|^\s{2,}\S", line):
            on = ""                                       # an unlabelled paragraph after the block is not of it
        text = re.sub(r"^\s*(?:[-*+\u2022]|\d+[.)])\s+", "", line).strip(" *")
        if on in ("open", "not done", "waiting on", "left", "todo", "still to do") and not NOTHING.match(text):
            items.append(text)
        elif on == "next" and not NOTHING.match(text):
            step.append(text)
    return items or step


def same(a: str, b: str) -> bool:
    """One item said twice: most of the shorter one's words are in the other."""
    x, y = (set(re.findall(r"[a-z0-9_./#-]{3,}", t.lower())) for t in (a, b))
    return bool(x and y) and len(x & y) >= 0.7 * min(len(x), len(y)) and min(len(x), len(y)) * 3 >= max(len(x), len(y))


def book(folder: Path) -> list[dict]:
    """The open items kept, too old and too often said ones left out."""
    try:
        rows = json.loads((folder / BOOK).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    fresh = time.time() - OPEN_DAYS * 86400
    return [r for r in rows if isinstance(r, dict) and r.get("text") and r.get("at", 0) > fresh and r.get("shown", 0) < SHOWS] \
        if isinstance(rows, list) else []


def write_book(folder: Path, rows: list[dict]) -> None:
    tmp = folder / f"{BOOK}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(rows[-OPEN_KEPT:]), encoding="utf-8")
    os.replace(tmp, folder / BOOK)


def note_open(folder: Path, session: str, items: list[str]) -> None:
    """Add what this session left open. An item said before is the same one: its words and date are renewed."""
    rows = book(folder)
    for text in items:
        old = next((r for r in rows if same(r["text"], text)), None)
        if old:
            old.update(text=text[:160], at=int(time.time()), by=session)
        else:
            top = max((int(r["id"][1:]) for r in rows if re.fullmatch(r"o\d+", str(r.get("id")))), default=0)
            rows.append({"id": f"o{top + 1}", "text": text[:160], "at": int(time.time()), "by": session, "shown": 0})
    write_book(folder, rows)


def still_open(folder: Path, but: str = "") -> str:
    """The lines a fresh start is told: the newest OPEN_TOLD items, those of session `but` (its stub says them) left out."""
    rows = book(folder)
    told = [r for r in rows if r.get("by") != but][-OPEN_TOLD:]
    if not told:
        return ""
    for r in told:
        r["shown"] = r.get("shown", 0) + 1
    write_book(folder, rows)
    return ("Left open by earlier sessions (settled? `python .claude/hooks/shutdown_stub.py done ID`):\n"
            + "\n".join(f"  {r['id']} ({time.strftime('%b %d', time.gmtime(r['at']))}) {r['text']}" for r in told))


def close(words: list[str]) -> int:
    """`done ID ...` closes items; `open` lists what is kept."""
    folder = home()
    folder = folder / FOLDER if folder else None
    rows = book(folder) if folder else []
    if words[0] == "done":
        ids = {w.lower() for w in words[1:]}
        gone = [r for r in rows if r["id"] in ids]
        if not gone:
            print("nothing closed. Usage: shutdown_stub.py done ID ...   (`shutdown_stub.py open` lists the ids)")
            return 1
        write_book(folder, [r for r in rows if r not in gone])
        print("\n".join(f"closed {r['id']}: {r['text']}" for r in gone))
        return 0
    print("\n".join(f"{r['id']} ({time.strftime('%b %d', time.gmtime(r['at']))}) {r['text']}" for r in rows) or "nothing is open")
    return 0


def started(lines: list[dict]) -> str:
    for item in lines:
        if isinstance(item.get("timestamp"), str):
            return item["timestamp"]
    return ""


def stub(event: dict) -> str:
    """The stub's text. Facts only."""
    session = str(event.get("session_id") or "unknown")
    lines = transcript_lines(event.get("transcript_path") or "")
    why = event.get("reason") or ("compaction" if event.get("hook_event_name") == "PreCompact" else "end")
    out = [f"# Ready to resume: what session {session[:8]} left ({why}, {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())})",
           "Written by a hook from git and the transcript, so it holds facts, not a plan."]
    branch = git("branch", "--show-current")
    out.append(f"Branch: {branch[0] if branch else '(none)'}   Folder: {ROOT.as_posix()}")
    goal_file = (home() or ROOT) / GOALS / f"{session}.json"
    try:
        goal = json.loads(goal_file.read_text(encoding="utf-8"))
        out.append(f"Goal: {goal.get('goal', '')}" + (f"   Done when: `{goal['done']}` passes" if goal.get("done") else ""))
    except (OSError, ValueError, AttributeError):
        pass
    since = started(lines)
    made = git("log", f"--since={since}", f"-{COMMITS}", "--format=%h %s") if since else []
    out.append(f"Commits made in the session: {len(made)}" + ("" if made else " (none)"))
    out += ["  " + line[:120] for line in made]
    left = git("status", "--porcelain")
    out.append(f"Left uncommitted: {len(left)}" + ("" if left else " (nothing)"))
    out += ["  " + line for line in left[:FILES]] + ([f"  (+{len(left) - FILES} more: `git status`)"] if len(left) > FILES else [])
    label, block = open_block(lines)
    if block:
        out.append(f"In its own words, {label}:")
        out += ["  " + line for line in block]
    return "\n".join(out) + "\n"


def upkeep(event: dict, since: float) -> list[str]:
    """One line or a few per upkeep script that had something to say, then the handoff check."""
    from concurrent.futures import ThreadPoolExecutor

    def where(name: str) -> Path | None:
        found = [ROOT / ".claude" / "hooks" / name] + sorted((ROOT / "loadout" / "checks").glob(f"*/*/{name}"))
        return next((path for path in found if path.is_file()), None)

    def one(job: tuple) -> list[str]:
        label, name, args = job
        path = where(name)
        if not path:
            return []
        try:
            done = subprocess.run([sys.executable, "-S", "-B", str(path), *args], cwd=ROOT, input=json.dumps(event),
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=UPKEEP_CAP,
                                  env=dict(os.environ, CLAUDE_PROJECT_DIR=str(ROOT)))
        except (OSError, subprocess.TimeoutExpired):
            return [f"  {label}: did not finish in {UPKEEP_CAP} s"]
        said = [line for line in (done.stdout + ("\n" + done.stderr if done.returncode else "")).splitlines() if line.strip()]
        return [f"  {label}: " + line[:160] for line in said[:3]] + ([f"  {label}: (+{len(said) - 3} more lines)"] if len(said) > 3 else [])

    with ThreadPoolExecutor(len(UPKEEP)) as pool:
        out = [line for lines in pool.map(one, UPKEEP) for line in lines]
    newest = max((f for d in HANDOFFS if (ROOT / d).is_dir() for f in (ROOT / d).rglob("*.md")),
                 key=lambda f: f.stat().st_mtime, default=None)
    if newest and newest.stat().st_mtime >= since:
        out.append(f"  handoff: written ({newest.relative_to(ROOT).as_posix()})")      # none is no fault: a handoff is pasted
    return ["Upkeep at the end:"] + out


def end(event: dict) -> int:
    folder = home()
    if not folder:
        return 0
    folder = folder / FOLDER
    folder.mkdir(exist_ok=True)
    session = re.sub(r"\W", "", str(event.get("session_id") or "unknown"))[:8] or "unknown"
    text = stub(event)
    if event.get("hook_event_name") == "SessionEnd":
        began = started(transcript_lines(event.get("transcript_path") or ""))
        try:
            since = time.mktime(time.strptime(began[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone if began else time.time() - 86400
        except ValueError:
            since = time.time() - 86400
        text += "\n".join(upkeep(event, since)) + "\n"
        note_open(folder, session, open_items(transcript_lines(event.get("transcript_path") or "")))
    (folder / f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}_{session}.md").write_text(text, encoding="utf-8")
    for old in sorted(folder.glob("*_*.md"))[:-KEEP]:
        old.unlink(missing_ok=True)
    return 0


def idle(text: str) -> bool:
    """A stub of a session that left nothing: no commit, nothing uncommitted, no goal, no words on what is open."""
    return ("Commits made in the session: 0 (none)" in text and "Left uncommitted: 0 (nothing)" in text
            and "\nGoal: " not in text and "\nIn its own words" not in text)


def start(event: dict) -> int:
    if event.get("source") not in ("startup", "clear", None):
        return 0
    folder = home()
    stubs = sorted((folder / FOLDER).glob("*_*.md")) if folder and (folder / FOLDER).is_dir() else []
    if not stubs:                       # open items can outlive the stubs (a cleaned folder)
        rest = still_open(folder / FOLDER, "") if folder else ""
        if rest:
            print(rest)
        return 0
    seen, said, newest = folder / FOLDER / "shown", "", stubs[-1].stem.rpartition("_")[2]
    try:
        new = seen.read_text(encoding="utf-8").strip() != stubs[-1].name
    except OSError:
        new = True
    text = stubs[-1].read_text(encoding="utf-8", errors="replace") if new else ""
    if text and not idle(text):          # an idle stub: nothing to resume, and saying so is bytes and no fact (2026-12-14)
        said = text if len(text) <= CAP else text[:CAP] + f"\n(cut; the whole stub: {stubs[-1].as_posix()})"
    rest = still_open(folder / FOLDER, newest if said else "")
    if said or rest:
        print("\n".join(part for part in (said.rstrip("\n"), rest) if part))
    if new:
        seen.write_text(stubs[-1].name, encoding="utf-8")
    return 0


def ask(event: dict) -> int:
    """shutdown.stub+ask: send the session back once to name what is open before it leaves work uncommitted."""
    folder = home()
    if event.get("stop_hook_active") or not folder:
        return 0
    session = re.sub(r"\W", "", str(event.get("session_id") or "unknown"))[:8] or "unknown"
    mark = folder / FOLDER / f"asked_{session}"
    left = git("status", "--porcelain")
    if mark.exists() or not left:
        return 0
    last = next((reply_text(item) for item in reversed(transcript_lines(event.get("transcript_path") or ""))
                 if item.get("type") == "assistant" and not item.get("isSidechain") and reply_text(item).strip()), "")
    if any(SAID_WORDS.match(line) for line in last.splitlines()):
        return 0
    mark.parent.mkdir(exist_ok=True)
    mark.write_text(time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), encoding="utf-8")
    print(json.dumps({"decision": "block", "reason":
        f"shutdown.stub+ask (once per session): {len(left)} file(s) left uncommitted, and your last reply does not say "
        "what is open. End it with an `OPEN:` line (what is left, and whose it is) and a `Next:` line (the first "
        "step), or commit the work. The next session's stub is built from those lines."}))
    return 0


def open_selftest() -> list[str]:
    """Four sessions in one repo: what the first left open is still said to the last, until it is closed."""
    import contextlib
    import io
    problems, folder = [], home() / FOLDER
    kept_names = {f.name for f in folder.iterdir()}
    (folder / BOOK).unlink(missing_ok=True)
    tick = [0]

    def session(name: str, reply: str) -> None:
        path = ROOT / "open.jsonl"
        path.write_text(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": reply}]}}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            end({"session_id": name, "hook_event_name": "SessionEnd", "transcript_path": str(path)})
        tick[0] += 1                                       # stubs are named to the second; the test runs faster
        newest = max(folder.glob(f"*_{name}.md"), key=lambda f: f.name)
        newest.rename(folder / f"29980101-0000{tick[0]:02d}_{name}.md")

    def begin(source: str = "startup") -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            start({"source": source})
        return out.getvalue()

    session("sesone11", "RESULT: ok\nFILES: a.py\nOPEN: rotate the staging key\n- the retry test is flaky on Windows\nNext: open a PR")
    session("sestwo22", "RESULT: typo fixed\nOPEN: none\nNext: nothing")
    got = begin()
    if "rotate the staging key" not in got or "retry test is flaky" not in got or "open a PR" in got:
        problems.append(f"what the session before last left open was not said (or its Next was): {got[-400:]!r}")
    if "rotate the staging key" not in begin() or begin("resume"):
        problems.append("an open item was not said again at the next fresh start, or a resumed session was told")
    session("sesthree", "OPEN: rotate the staging key before Friday")
    if len(book(folder)) != 2 or "Friday" not in json.dumps(book(folder)):
        problems.append(f"an item said again became a second one: {book(folder)}")
    got = begin()
    if got.count("rotate the staging key") != 1:
        problems.append("the newest session's own open item was said twice, in its stub and in the list")
    with contextlib.redirect_stdout(io.StringIO()):
        if close(["done", book(folder)[0]["id"]]) != 0 or close(["done", "o99"]) != 1:
            problems.append("done did not close one item, or closed one that is not there")
    if "rotate the staging key" in begin():
        problems.append("a closed item was said again")
    away = [(f, f.with_suffix(".away")) for f in folder.glob("*_*.md")]
    for f, aside in away:
        f.rename(aside)
    if "Windows" not in begin():
        problems.append("an open item was not said once the stubs were gone")
    for f, aside in away:
        aside.rename(f)
    for _ in range(SHOWS + 1):
        begin()
    if book(folder) or "Windows" in begin():
        problems.append(f"an item nobody closes is said more than {SHOWS} times")
    for text, want in (("All set. OPEN questions remain in the design.", []), ("OPEN: nothing on my side", []), ("OPEN: n/a", []),
                       ("OPEN:\n1. merge PR 7\n2. ask Ann\n\nThanks for the help.", ["merge PR 7", "ask Ann"]),
                       ("Next: run the bench", ["run the bench"])):
        items = open_items([{"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}])
        if items != want:
            problems.append(f"open items of {text!r}: {items}")
    for f in list(folder.iterdir()):
        if f.name not in kept_names:
            f.unlink()
    return problems


def selftest() -> int:
    import contextlib
    import io
    import tempfile
    global ROOT
    problems = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ROOT = Path(tmp).resolve()
        quiet = io.StringIO()
        with contextlib.redirect_stdout(quiet):
            if end({"session_id": "s"}) != 0 or start({"source": "startup"}) != 0 or quiet.getvalue():
                problems.append("a folder that is not a git repo must give no stub and no output, and not fail")
        # 2026-12-04: the fixture repo shuts out the machine's template, hooks, signing and line-ending choices
        shut = ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + os.devnull, "-c", "core.autocrlf=false", "-c", "core.safecrlf=false"]
        subprocess.run(["git", "init", "-q", "--template="], cwd=ROOT, capture_output=True)
        (ROOT / "kept.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", *shut, "add", "."], cwd=ROOT, capture_output=True)
        subprocess.run(["git", *shut, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "the first piece"],
                       cwd=ROOT, capture_output=True)
        (ROOT / "half_done.py").write_text("y = 2\n", encoding="utf-8")
        (home() / GOALS).mkdir()
        (home() / GOALS / "abc12345.json").write_text(json.dumps({"goal": "ship the stub", "done": "python t.py"}),
                                                      encoding="utf-8")
        record = ROOT / "t.jsonl"
        said = "Built it.\n\nRESULT: works\nOPEN: wire the bench\nNext: run --meter on a real workspace"
        record.write_text("\n".join(json.dumps(item) for item in (
            {"type": "user", "timestamp": "2000-01-01T00:00:00Z", "message": {"content": "goal: ship the stub"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": said}]}},
            {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "helper noise"}]}})),
            encoding="utf-8")
        with contextlib.redirect_stdout(quiet):
            end({"session_id": "abc12345", "transcript_path": str(record), "reason": "clear"})
        written = sorted((home() / FOLDER).glob("*_*.md"))
        hooks = ROOT / ".claude" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / "stray_check.py").write_text("import sys\nprint('stray: notes.txt')\nsys.exit(1)\n", encoding="utf-8")
        (hooks / "nap_stale.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        global UPKEEP_CAP
        real_cap, UPKEEP_CAP = UPKEEP_CAP, 0.5      # the cut-off is what is tested, not the 5 s a real session allows
        began = time.time()
        with contextlib.redirect_stdout(quiet):
            end({"session_id": "upk00001", "hook_event_name": "SessionEnd", "transcript_path": str(record)})
        took = time.time() - began
        kept = max((home() / FOLDER).glob("*_upk00001.md")).read_text(encoding="utf-8")
        if "strays: stray: notes.txt" not in kept or "handoff:" in kept:
            problems.append("the SessionEnd upkeep did not reach the stub")
        if "idle cards: did not finish" not in kept or took > UPKEEP_CAP + 4:
            problems.append(f"a hung upkeep script was not cut off ({took:.1f} s)")
        (ROOT / "handoffs").mkdir()
        (ROOT / "handoffs" / "h.md").write_text("Done: x", encoding="utf-8")
        with contextlib.redirect_stdout(quiet):
            end({"session_id": "upk00002", "hook_event_name": "SessionEnd"})
        if "handoff: written (handoffs/h.md)" not in max((home() / FOLDER).glob("*_upk00002.md")).read_text(encoding="utf-8"):
            problems.append("a handoff written in the session was not seen")
        with contextlib.redirect_stdout(quiet):
            end({"session_id": "upk00003", "hook_event_name": "PreCompact"})
        if "Upkeep" in max((home() / FOLDER).glob("*_upk00003.md")).read_text(encoding="utf-8"):
            problems.append("a compaction ran the end-of-session upkeep")
        for name in ("stray_check.py", "nap_stale.py"):
            (hooks / name).unlink()
        UPKEEP_CAP = real_cap
        text = written[-1].read_text(encoding="utf-8") if written else ""
        for want, why in (("half_done.py", "an uncommitted file was not named"),
                          ("the first piece", "a commit made during the session was not named"),
                          ("ship the stub", "goal.line's goal was not carried"),
                          ("OPEN: wire the bench", "the last reply's OPEN block was not carried"),
                          ("Next: run --meter", "the lines after OPEN were not carried")):
            if want not in text:
                problems.append(why)
        if "helper noise" in text:
            problems.append("a helper's reply was taken for the session's own")
        if quiet.getvalue():
            problems.append("the end of a session printed something")
        with contextlib.redirect_stdout(quiet):
            start({"source": "resume"})
            if quiet.getvalue():
                problems.append("a resumed session was shown the stub")
            start({"source": "clear"})
            if "half_done.py" not in quiet.getvalue():
                problems.append("the next session was not shown the stub")
            shown = quiet.getvalue()
            start({"source": "startup"})
            if "half_done.py" in quiet.getvalue()[len(shown):]:
                problems.append("the same stub was shown twice")
        problems += open_selftest()
        for number in range(KEEP + 3):
            (home() / FOLDER / f"19990101-0000{number:02d}_old.md").write_text("old", encoding="utf-8")
        with contextlib.redirect_stdout(quiet):
            end({"session_id": "abc12345"})
        if len(list((home() / FOLDER).glob("*_*.md"))) != KEEP:
            problems.append("old stubs were not cut to KEEP")
        bare = ROOT / "bare.jsonl"
        bare.write_text(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "All set."}]}}),
                        encoding="utf-8")
        told = {"session_id": "ask1", "transcript_path": str(bare)}
        for event, want, why in ((dict(told, stop_hook_active=True), False, "a turn already sent back was sent back again"),
                                 ({"session_id": "ask0", "transcript_path": str(record)}, False,
                                  "a reply that names what is open was sent back"),
                                 (told, True, "uncommitted work and a reply silent on what is open was not sent back"),
                                 (told, False, "+ask sent the same session back twice")):
            with contextlib.redirect_stdout(io.StringIO()) as said_now:
                ask(event)
            if ('"block"' in said_now.getvalue()) != want:
                problems.append(why)
        subprocess.run(["git", *shut, "add", "."], cwd=ROOT, capture_output=True)
        subprocess.run(["git", *shut, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "all in"], cwd=ROOT,
                       capture_output=True)
        with contextlib.redirect_stdout(io.StringIO()) as said_now:
            ask({"session_id": "ask2", "transcript_path": str(bare)})
        if said_now.getvalue():
            problems.append("+ask sent back a session that left nothing uncommitted")
        (home() / FOLDER / "29990101-000000_idle.md").write_text(stub({"session_id": "idle0001"}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as said_now:
            start({"source": "startup"})
        if said_now.getvalue() or not idle(stub({"session_id": "idle0001"})):
            problems.append("a session that left nothing was shown as a stub to resume")
    for line in problems:
        print("  " + line, file=sys.stderr)
    print("SHUTDOWN STUB " + ("FAILED" if problems else "OK"))
    return 1 if problems else 0


def main() -> int:
    global ROOT
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv:
        return selftest()
    if sys.argv[1:2] in (["open"], ["done"]):
        return close(sys.argv[1:])
    try:
        event = {} if sys.stdin.isatty() else json.load(sys.stdin)
    except ValueError:
        event = {}
    event = event if isinstance(event, dict) else {}
    # In a git worktree Claude Code runs the main checkout's hooks and names the worktree only in the event,
    # so the checkout judged is the one that holds the file, or the session's folder: never this file's own.
    # Each worktree keeps its own stubs, so a session resumes its own work and never another's.
    asked = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    at = Path(os.path.abspath(str(asked.get("file_path") or event.get("cwd") or ROOT)))
    ROOT = next((tree for tree in ((note.parent / note.read_text(encoding="utf-8", errors="replace").strip()).resolve().parent
                                   for note in (ROOT / ".git" / "worktrees").glob("*/gitdir")) if tree == at.resolve() or tree in at.resolve().parents), ROOT)
    try:
        return start(event) if "--start" in sys.argv else ask(event) if "--ask" in sys.argv else end(event)
    except OSError:
        return 0       # a stub that cannot be written must never stop a session from ending or starting


if __name__ == "__main__":
    sys.exit(main())
