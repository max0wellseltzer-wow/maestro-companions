"""The state packet: where the work stands, written by code at every reply's end and given back after a /clear.

    Stop, SessionEnd and SessionStart hook:  python -S -B .claude/hooks/state_packet.py
    python state_packet.py now [repo]          print the packet as it would be given
    python state_packet.py expire FILE --days N    move lines dated @YYYY-MM-DD older than N days under `expired:`
    python state_packet.py --selftest

Max's STATE_PACKET rule, made a hook: "AUTO-REGENERATED, never hand-append". No model writes or reads a summary to
carry work across a /clear: at every Stop this hook writes, from the repo and the transcript, what the person typed
(the last message, then every earlier one, a short "yes, the second" with what it answers), what the session last
said, the files it edited, its commits, git's branch, status and diff size, the last test run
(trim.pointer records it in scratch/out/last-test.txt), the plan's open items, and the path of the newest handoff
under a week old (cache.handoff has a session write one before its cache is lost). It goes in the git folder
(ghm-packet.md), never in the tree. SessionStart gives it back after a /clear or a compaction, and at a fresh start only while the tree has
uncommitted changes and the packet is under two hours old, so a new session finishes the work in flight without
re-reading to find it. SessionEnd writes it too, and a compaction has it made again, since a reply that was stopped
or compacted halfway had no Stop. What was typed before a /clear is carried into the next session's packet
(ghm-packet-carried.json beside it), so "go on" twice over does not lose the job.
A compaction's summary is a user line Max did not type, so it is never taken for the task:
on the 10 real transcripts here with a /compact, read as they stood before the next prompt, the task was the
summary in 10 of 10 until this was skipped, and is Max's last typed prompt in 10 of 10 now. Until 2026-12-26 only the
last message was given, and a rule typed earlier was lost (workshop/research/2026-12-26_handover-drill). At most
8,000 characters, about 2,500 on that drill's jobs; every line from code. Standard library only; copied alone into a
repo, so it asks git for its folder itself rather than importing rule_guard's helper.

With GHM_PACKET=brief in the settings' env (the piece packet.handbrief sets it) the same facts are laid out as ops-lean's handbrief: L0, Now, Changed,
Open, Files, Do not redo. Each part has its own byte allowance, so the last part is never the one cut off, and the
whole stays under 1,470 bytes: 600 tokens at 2.45 bytes a token, the densest this repo has measured. It has no room for the
earlier messages, only the last. "Do not redo" is the commits made since the session began, worded "closed" and "never": in Max's fresh-reader test those
words were read right 14 times of 14 where "seal" and "refuse" were read right 12 of 14.

Carries the open questions (the assistant's last lines ending in "?" with no user turn after, up to 3 of 60 characters,
about 200 bytes inside the same CAP) from handoff.ask, the session's type where goal.word set one in this session, and the age-out of @dated lines from packet.expiry (folded 2026-12-18).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

# The files a tool call writes, shell writes included: kits/hookkit.py, beside this script (the installer copies it)
# or in the source tree. Without it (an install older than 2026-11-30), the editing tools only.
sys.path[:0] = [str(Path(__file__).resolve().parent)]
if not (Path(__file__).resolve().parent / "hookkit.py").is_file():      # beside decides; in GithubMaster the kit's folder, after the standard library
    sys.path += [str(p / "kits") for p in Path(__file__).resolve().parents if p.name == "loadout"][:1]
try:
    from hookkit import block_writes as _writes
except ImportError:
    _writes = lambda block: [str((block.get("input") or {}).get("file_path"))] * bool(  # noqa: E731
        block.get("name") in ("Edit", "Write", "MultiEdit", "NotebookEdit") and (block.get("input") or {}).get("file_path"))

FRESH, CAP, WEEK = 2 * 3600, 8000, 7 * 86400
BEFORE, KEPT, SHORT = 2400, 16, 80     # characters for all earlier messages; how many of them; a message this short is given with what it answers
NEXT = "next"      # carried()'s name for the session that is given the packet, before it has one
HANDOFFS = ("docs/80-sessions/handoffs", "brain/handoffs", "handoffs")     # where cache.handoff writes and layout.project reads
PARTS = {"L0": 120, "Now": 520, "Changed": 180, "Open": 300, "Files": 150, "Do not redo": 200}     # bytes; 1,470 together


def git(repo: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def saved_at(repo: Path) -> Path | None:
    """Where the packet lives: ghm-packet.md in the repo's git folder (a worktree's own), or None outside git."""
    found = git(repo, "rev-parse", "--absolute-git-dir")
    return Path(found) / "ghm-packet.md" if found else None


def words(content) -> str:
    """What a person typed in one user line, or '': not a tool's result, a command's output or an interrupt mark. A slash
    command counts by its arguments when they are a sentence (over 20 characters: "/model opus" is not the task)."""
    if isinstance(content, list):
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str) or content.startswith("[Request interrupted"):
        return ""
    if content.startswith("<"):
        name, args = (re.search(rf"<command-{tag}>(.*?)</command-{tag}>", content, re.S) for tag in ("name", "args"))
        return f"{name.group(1).strip()} {args.group(1).strip()}" if name and args and len(args.group(1).strip()) > 20 else ""
    return content.strip()


def turns(path: str | None) -> tuple[list[tuple[str, str]], str, list[str]]:
    """Every message the person typed, each with what the session had last said before it; the last thing said; the files
    edited, in order. An answer picked in a question box (AskUserQuestion) is a message too. Left out, as nobody typed
    them: a compaction's summary (isCompactSummary), a skill's text (isMeta), a helper's lines (isSidechain)."""
    typed, said, edited, asking = [], "", [], set()
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines() if path else []
    except OSError:
        lines = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("isCompactSummary") or event.get("isMeta") or event.get("isSidechain"):
            continue
        content = (event.get("message") or {}).get("content")
        if event.get("type") == "user":
            answers = [b.get("content") for b in content if isinstance(b, dict) and b.get("tool_use_id") in asking] if isinstance(content, list) else []
            for text in [words(answer) for answer in answers] + [words(content)]:
                typed += [(text, said)] * bool(text)
        elif event.get("type") == "assistant" and isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text", "").strip():
                    said = block["text"]
                if block.get("type") == "tool_use":
                    if block.get("name") == "AskUserQuestion" and block.get("id"):
                        asking.add(block["id"])
                    for name in _writes(block):
                        if name and name not in edited:
                            edited.append(name)
    return typed, said, edited


def transcript(path: str | None) -> tuple[str, str, list[str]]:
    """The last message the person typed, the last thing the session said, and the files it edited, in order."""
    typed, said, edited = turns(path)
    return typed[-1][0] if typed else "", said, edited


def carried(repo: Path, session: str, keep: list[str] | None = None) -> list[str]:
    """What the person typed before the /clear this session began with: kept (`keep`) for a session when the packet is
    given to it, and read back when that session's own packet is made. Without it a session that was only told "go on"
    left a packet that said "go on", and the job was lost at the second /clear. The five newest sessions are kept."""
    saved = saved_at(repo)
    if saved is None:
        return []
    note = saved.with_name("ghm-packet-carried.json")
    try:
        held = json.loads(note.read_text(encoding="utf-8"))
        held = held if isinstance(held, dict) else {}
    except (OSError, ValueError):
        held = {}
    if keep is not None and session:
        held.pop(session, None)
        held = dict([*held.items(), (session, keep[:1] + keep[1:][-KEPT:])][-5:])
        note.write_text(json.dumps(held), encoding="utf-8")
    return [str(text) for text in held.get(session, [])]


def shares(sizes: list[int], room: int) -> list[int]:
    """`room` shared out: a short message is kept whole and leaves the rest of its share to the long ones."""
    given = [0] * len(sizes)
    for left, at in zip(range(len(sizes), 0, -1), sorted(range(len(sizes)), key=sizes.__getitem__)):
        given[at] = min(sizes[at], room // left)
        room -= given[at]
    return given


def message(text: str, before: str) -> str:
    """A message as typed; a short one ("yes, the second") with the start and end of what it answers."""
    text = re.sub(r"\s+", " ", text).strip()
    return f'{text} [said just before it: "{ends(before, 240)}"]' if len(text) <= SHORT and before else text


def earlier(repo: Path, typed: list[tuple[str, str]], transcript_path: str | None) -> list[str]:
    """One line for each message typed before the last one, oldest first: a rule given at the start still holds when the
    last message is "ok, commit it". The first and the newest are kept when there are more than KEPT."""
    old = carried(repo, Path(transcript_path).stem) if transcript_path else []
    rows = [("before the last /clear: ", text) for text in old] + [("", message(*one)) for one in typed[:-1]]
    skipped = max(0, len(rows) - KEPT)
    rows = rows[:1] + rows[1 + skipped:]
    lines = [f"  - {mark}{ends(text, size)}" for (mark, text), size in zip(rows, shares([len(t) for _, t in rows], BEFORE))]
    lines[1:1] = [f"  - ({skipped} more left out here)"] * bool(skipped)
    return ["typed before that, oldest first (what they say still holds, unless a later one changed it or it is done):", *lines] if lines else []


def began(path: str | None) -> str:
    """When the session began, as its transcript's first line says; '' when it cannot be read."""
    try:
        with open(path, encoding="utf-8", errors="replace") as lines:
            for line in lines:
                if '"timestamp"' in line:
                    return str(json.loads(line).get("timestamp") or "")
    except (OSError, TypeError, ValueError):
        pass
    return ""


def repos(repo: Path) -> list[Path]:
    """The repos the packet speaks for: the repo itself, or, for a folder of repos with no commit of its own (a
    session with several repos starts there: presetGHM apply --local), each repo in it."""
    inner = sorted(c for c in repo.iterdir() if (c / ".git").exists()) if repo.is_dir() else []
    return inner if inner and not git(repo, "log", "-1", "--format=%h") else [repo]


def state(repo: Path, since: str = "") -> dict:
    """Per repo: one line each for where it stands, what is uncommitted, what differs, what was closed."""
    out = {"at": [], "open": [], "diff": [], "done": []}
    for one in repos(repo):
        name = f"{one.name}: " if one != repo else ""
        status = git(one, "status", "--porcelain").splitlines()
        out["at"].append(f"{name}{git(one, 'branch', '--show-current') or '?'} at {git(one, 'log', '-1', '--format=%h %s')[:90]}")
        out["open"].append(f"{name}uncommitted ({len(status)}): {'; '.join(status[:15])}{' …' if len(status) > 15 else ''}")
        out["diff"].append(f"{name}{git(one, 'diff', '--shortstat') or 'none'}")
        if since:
            out["done"] += [name + line for line in git(one, "log", f"--since={since}", "--format=%h %s").splitlines()]
    return out


def brief(repo: Path, transcript_path: str | None = None) -> str:
    """The same facts as packet(), in the handbrief's six parts, each cut to its own allowance."""
    asked, said, edited = transcript(transcript_path)
    root = repo.resolve()
    names = [Path(p).resolve().relative_to(root).as_posix() if Path(p).resolve().is_relative_to(root) else p for p in edited]
    now = state(repo, began(transcript_path))
    done = now["done"]
    test = repo / "scratch" / "out" / "last-test.txt"
    tested = "; last test run: " + test.read_text(encoding="utf-8", errors="replace") if test.is_file() else ""
    word = kind(repo, transcript_path)
    typed = f"session type {word}; " if word else ""
    said_parts = {
        "L0": f"{root.name} on " + " | ".join(now["at"]),
        "Now": f"{typed}task as last typed: {asked or '(none found)'} / last said: {said or '(none)'}",
        "Changed": " | ".join(now["diff"]).replace("none", "nothing uncommitted differs") if len(now["diff"]) == 1
                   else " | ".join(now["diff"]),
        "Open": " | ".join(now["open"]) + tested,
        "Files": f"{', '.join(names[-8:]) or 'none edited'} (the tree is the authority, not this note)",
        "Do not redo": ("closed, never do again: " + "; ".join(done)) if done else "nothing closed by a commit yet",
    }
    head = f"# Handbrief (by code, {time.strftime('%Y-%m-%d %H:%M')}; nothing in it is a model's claim)"
    return "\n".join([head] + [f"{name}: {short(said_parts[name], size - len(name) - 6)}" for name, size in PARTS.items()])


def short(text: str, size: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= size else text[:size] + " …"


def ends(text: str, size: int, where: str | None = None) -> str:
    """`text` in `size` characters, its start and its end: a long task's last lines are most often what to do now
    and where to leave the rest ("Do 1 and 2 now; leave a handoff in scratch/"), and a cut at the start alone lost
    them (the wide-resume task, 3,000 characters, kept its first change only). Says where the whole text is, and
    names the listed jobs that begin in the part left out, in characters taken from the start shown."""
    bullets = [m.start() for m in re.finditer(r"(?m)^[ \t]*[-*\u2022][ \t]+(?=\S)", text)]
    starts = [len(re.sub(r"\s+", " ", text[:at]).strip()) for at in bullets]
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= size:
        return text
    numbered = []
    for found in re.finditer(r"(?:^|(?<=[\s(#*]))(\d{1,2})[.):](?=[\s*])", text):
        numbered += [found.start()] * (int(found.group(1)) == len(numbered) + 1)       # 1, 2, 3 ..., in order
    starts, tail, lost = numbered if len(numbered) > 1 else starts, size * 2 // 5, ""
    cut = [str(n) for n, at in enumerate(starts, 1) if size - tail - 50 <= at < len(text) - tail] if len(starts) > 1 else []      # under 50 characters of it shown: lost
    if cut:
        lost = f", with job{'s' * (len(cut) > 1)} {cut[0] if len(cut) == 1 else cut[0] + '-' + cut[-1]} of {len(starts)}"
    return (f"{text[:size - tail - len(lost)]} … [{len(text) - size + len(lost)} characters left out{lost}"
            f"{f'; the whole task is in {where}' if where else ''}] … {text[-tail:]}")


def written(note: Path) -> float:
    """When a note was written: the date (and time) in its name, else its last commit, else the file's own time. The
    file's time comes last: in a fresh clone it is the minute of the clone, for every note there is."""
    named = re.match(r"(\d{4})-(\d{2})-(\d{2})(?:_(\d{2})(\d{2})(?!\d))?", note.name)
    try:
        if named:
            return datetime(*(int(part or 0) for part in named.groups())).timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    try:
        return float(git(note.parent, "log", "-1", "--format=%ct", "--", note.name) or note.stat().st_mtime)
    except (OSError, ValueError):
        return 0.0


def handoff(repo: Path) -> Path | None:
    """The newest handoff note under a week old: a dated note in the handoff folder (GHM_HANDOFF_DIR, else the
    first of HANDOFFS that has one), else any *handoff*.md a session left in scratch/, where tasks often ask for
    it. Before 2026-11-30 a note in scratch/ was never named, so a resumed session had to find it by itself."""
    places = [repo / os.environ["GHM_HANDOFF_DIR"]] if os.environ.get("GHM_HANDOFF_DIR") else [repo / known for known in HANDOFFS]
    notes = next((found for found in (sorted(n for n in place.glob("*.md") if n.name[:1].isdigit()) for place in places if place.is_dir()) if found), [])
    if not notes and (repo / "scratch").is_dir():
        notes = sorted((n for n in (repo / "scratch").rglob("*.md") if "handoff" in n.name.lower()),
                       key=lambda n: n.stat().st_mtime)
    return notes[-1] if notes and time.time() - written(notes[-1]) < WEEK else None


def open_questions(path: str | None, window: int = 40, keep: int = 3) -> list[str]:
    """Lines of the assistant's last turns ending in "?" with no user turn after them (from handoff.ask)."""
    turns = []
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines() if path else []
    except OSError:
        lines = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        message = event.get("message") if isinstance(event, dict) and isinstance(event.get("message"), dict) else {}
        content = message.get("content")
        if isinstance(content, list):
            content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
        role = message.get("role") or event.get("type") if isinstance(event, dict) else None
        if role in ("user", "assistant") and isinstance(content, str) and content.strip() and not event.get("isCompactSummary"):
            turns.append((role, content))
    found = []
    for i, (role, text) in enumerate(turns[-window:]):
        if role == "assistant" and not any(r == "user" for r, _ in turns[-window:][i + 1:]):
            found += [x.strip() for x in text.splitlines() if x.strip().endswith("?")]
    return found[-keep:]


DATED = re.compile(r"@(\d{4})-(\d{2})-(\d{2})")


def expire(text: str, days: int, today: date) -> str:
    """Lines carrying @YYYY-MM-DD more than `days` before today move below a line `expired:` at the end; undated lines never
    move and a second run moves nothing twice (from packet.expiry). `python state_packet.py expire FILE --days N`."""
    def age(line: str):
        found = DATED.search(line)
        try:
            return (today - date(*map(int, found.groups()))).days if found else None
        except ValueError:
            return None
    rows = text.splitlines()
    cut = rows.index("expired:") if "expired:" in rows else len(rows)
    live, old = rows[:cut], rows[cut + 1:]
    moved = [x for x in live if (age(x) or -1) > days]
    tail = old + moved
    return "\n".join([x for x in live if x not in moved] + (["expired:"] + tail if tail else [])) + "\n"


def kind(repo: Path, transcript_path: str | None) -> str:
    """The one-word type goal.word wrote (.claude/session-type.txt) for THIS session, with where its steps are; '' when
    the file is older than the session: goal.word never takes it away, so it may be another session's word."""
    chosen, since = repo / ".claude" / "session-type.txt", began(transcript_path)
    try:
        start = datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp()
        word = chosen.read_text(encoding="utf-8").strip()[:20] if chosen.stat().st_mtime >= start else ""
    except (OSError, ValueError):
        return ""
    return f"{word} (go on with its steps: .claude/hooks/session_types.json)" if word else ""


def packet(repo: Path, transcript_path: str | None = None) -> str:
    typed, said, edited = turns(transcript_path)
    asked, answers = typed[-1] if typed else ("", "")
    start = began(transcript_path)
    now = state(repo, start)
    root = repo.resolve()
    rel = lambda p: Path(p).resolve().relative_to(root).as_posix() if Path(p).resolve().is_relative_to(root) else p  # noqa: E731
    lines = [f"# State packet (by code, {time.strftime('%Y-%m-%d %H:%M')}; not a summary, nothing in it is a model's claim)",
             # 500 lost the task's later half (ticket 21-e1); 1200 from the start alone lost its end (2026-11-30)
             f"task, as last typed: {ends(asked, 1200, transcript_path) or '(none found)'}",
             # "Yes, like that." agrees to all of what was said before it, so that is given at length
             *([f"said just before it: {ends(answers, 2200)}"] if answers and len(asked.strip()) <= SHORT else []),
             *earlier(repo, typed, transcript_path),
             f"last said: {'(nothing since that message)' if said and said == answers else ends(said, 1000) or '(none)'}",      # its end too: what is left is most often said last
             f"edited this session: {', '.join(rel(p) for p in edited[-15:]) or 'nothing'}",
             *[f"git: {line}" for line in now["at"]], *now["open"], *[f"diff: {line}" for line in now["diff"]],
             *([f"commits since the session began, newest first: {short('; '.join(now['done']), 500)}"] if now["done"] else [])]
    questions = open_questions(transcript_path)
    if questions:
        lines.append("open questions: " + " | ".join(short(q, 60) for q in questions))
    test = repo / "scratch" / "out" / "last-test.txt"
    if test and test.is_file():
        lines.append("last test run: " + short(test.read_text(encoding="utf-8", errors="replace"), 300))
    plan = repo / "docs" / "60-plans" / "ACTIVE.md"
    if plan.is_file():
        open_items = [l.strip() for l in plan.read_text(encoding="utf-8", errors="replace").splitlines()
                      if l.strip().startswith("- [ ]")][:6]
        if open_items:
            lines.append("plan, open: " + " | ".join(short(i[5:], 90) for i in open_items))
    word = kind(repo, transcript_path)
    if word:
        lines.insert(1, f"session type: {word}")
    note = handoff(repo)
    if note:      # second line, so the cap never cuts it
        lines.insert(1, f"newest handoff ({max(0, int((time.time() - written(note)) // 3600))} h old): {note.as_posix()} ; read it first, unless a handoff was pasted: that one wins.")
    if edited or note or not all("uncommitted (0)" in line for line in now["open"]):      # no file is named above without one of these
        lines.append("Go on from here: check the files named above, not the whole repo.")
    text = "\n".join(lines)
    return text if len(text) <= CAP else text[:CAP] + " …"


def reply(told: dict, as_brief: bool = False) -> dict | None:
    # The session's folder, not where a command last ran: a cd into one repo of several must not narrow the packet.
    repo = Path(os.environ.get("CLAUDE_PROJECT_DIR") or told.get("cwd") or ".")
    saved = saved_at(repo)
    if saved is None:
        return None
    path, make = told.get("transcript_path"), brief if as_brief else packet
    # SessionEnd: a reply stopped by hand has no Stop, and the packet of the reply before it would be given instead. A
    # session in which nothing was typed leaves the last packet as it is.
    if told.get("hook_event_name") == "Stop" or (told.get("hook_event_name") == "SessionEnd" and turns(path)[0]):
        saved.write_text(make(repo, path), encoding="utf-8")
        own = [message(*one) for one in turns(path)[0]]
        carried(repo, NEXT, (carried(repo, Path(path).stem) if path else []) + own)
        return None
    source = told.get("source")
    if told.get("hook_event_name") == "SessionStart" and source == "compact" and turns(path)[0]:
        saved.write_text(make(repo, path), encoding="utf-8")      # most often mid-reply: the packet saved is of the reply before
    if told.get("hook_event_name") != "SessionStart" or not saved.is_file():
        return None
    fresh = time.time() - saved.stat().st_mtime < FRESH and any(git(one, "status", "--porcelain") for one in repos(repo))
    if source in ("clear", "compact") or (source == "startup" and fresh):
        if source != "compact" and path:
            carried(repo, Path(path).stem, carried(repo, NEXT))
        return {"hookSpecificOutput": {"hookEventName": "SessionStart",
                                       "additionalContext": saved.read_text(encoding="utf-8", errors="replace")}}
    return None


def handover(repo: Path) -> list[str]:
    """The selftest's part for what a second session must still know (workshop/research/2026-12-26_handover-drill)."""
    bad, logs = [], {name: repo.parent / f"{repo.name}-{name}.jsonl" for name in ("one", "two", "three")}
    user = lambda text, **more: {"type": "user", "message": {"content": text}, **more}  # noqa: E731
    says = lambda text: {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}  # noqa: E731
    box = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "q1", "name": "AskUserQuestion", "input": {}}]}}
    picked = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "q1", "content": "Colour? = green"}]}}
    rows = [user("Build three kinds. Kind three only from 20 euro. " + "More words here. " * 300 + "Never touch legacy.py."), says("Kind one is built."),
            user("A skill's own text", isMeta=True), user("A helper's order", isSidechain=True), user("[Request interrupted by user]"),
            user("<command-name>/model</command-name><command-args>opus</command-args>"),
            user("<command-name>/goal</command-name>\n<command-args>all three kinds built by noon</command-args>"),
            box, picked, says("Layout A is one file. " + "Why so. " * 300 + "Shall I take layout B?"), user("Yes, like that."), says("Built B. " + "Detail. " * 400 + "Left: kind three.")]

    def told(event: str, name: str, **more) -> str:
        given = reply({"hook_event_name": event, "cwd": str(repo), "transcript_path": str(logs[name]), **more})
        return given["hookSpecificOutput"]["additionalContext"] if given else ""

    def write(name: str, events: list) -> None:
        logs[name].write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")

    write("one", rows)
    told("Stop", "one")
    write("two", [])
    text = told("SessionStart", "two", source="clear")
    for want in ("from 20 euro", "Never touch legacy.py", "/goal all three kinds built by noon", "Colour? = green", "Shall I take layout B?", "Left: kind three."):
        bad += [f"a second session was not told {want!r}"] * (want not in text)
    for wrong in ("A skill's own text", "A helper's order", "Request interrupted", "/model"):
        bad += [f"{wrong!r} was given as typed"] * (wrong in text)
    told("SessionEnd", "two")
    bad += ["a session in which nothing was typed wiped the packet"] * ("from 20 euro" not in told("SessionStart", "two", source="clear"))
    write("two", [user("Go on."), says("Kind three is half built.")])
    told("SessionEnd", "two")                               # stopped by hand: no Stop
    write("three", [])
    text = told("SessionStart", "three", source="clear")
    bad += ["the job was lost at the second /clear"] * ("before the last /clear: Build three kinds" not in text or "last typed: Go on." not in text)
    bad += ["a reply stopped by hand was not in the packet"] * ("half built" not in text)
    write("three", [user("Now the README."), says("Reading it."), user("summary", isCompactSummary=True)])
    text = told("SessionStart", "three", source="compact")
    bad += ["a compaction in the first reply gave the packet of the session before"] * ("last typed: Now the README." not in text)
    bad += ["a compaction gave the session its own message as an older one"] * ("/clear: Now the README" in text)
    write("one", [says("An old reply."), user("One long message, " + "with its reasons, " * 9, timestamp="2020-01-01T00:00:00Z")])
    text = packet(repo, str(logs["one"]))
    bad += ["a long message was given with what was said before it"] * ("said just before it" in text)
    bad += ["a first message was given a list of earlier ones"] * ("typed before that" in text)
    bad += ["the session's commits were not in the packet"] * (not re.search(r"commits since the session began, newest first: \w+ done; \w+ start", text))
    write("one", [user(f"message {n} " + "x" * 400) for n in range(60)])
    text = packet(repo, str(logs["one"]))
    bad += ["many messages: not the first and the newest, with the rest counted"] * (
        "- message 0 " not in text or "- message 58 " not in text or "(43 more left out here)" not in text or len(text) > CAP)
    bad += ["shares() did not keep the short one whole or gave out more than the room"] * (shares([500, 10, 500], 210) != [100, 10, 100])
    return bad


def selftest() -> int:
    import shlex
    import tempfile
    bad, repo = [], Path(tempfile.mkdtemp())
    session = os.environ.pop("CLAUDE_PROJECT_DIR", None)    # each case below names its own folder
    run = lambda *a: subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", "-c", "core.hooksPath=" + os.devnull, "-c", "core.autocrlf=false",
                      "-c", "core.safecrlf=false", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=repo, capture_output=True)  # noqa: E731  (2026-12-04: nothing from the machine's git config)
    run("init", "-q", "--template=")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    run("add", "a.py"); run("commit", "-q", "-m", "start")
    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    log = repo.parent / (repo.name + ".jsonl")
    outside = Path(tempfile.gettempdir()) / "zz-packet-outside.py"       # not in the repo: kept as given
    events = [{"type": "user", "message": {"content": "Add rsi to bars.py and make the tests pass"}},
              {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit",
                                                            "input": {"file_path": str(repo / "a.py")}}]}},
              {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "rsi done; streak next."}]}},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "  "}]}},      # a blank text never replaces what was said
              {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                            "input": {"command": f"echo hi > {shlex.quote(str(repo / 'shellwrote.py'))}"}}]}},
              {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit",
                                                            "input": {"file_path": str(outside)}}]}},
              {"type": "system", "message": {"content": [{"type": "tool_use", "name": "Edit",      # only an assistant's tool calls count
                                                         "input": {"file_path": str(repo / "ghost.py")}}]}}]
    log.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    reply({"hook_event_name": "Stop", "cwd": str(repo), "transcript_path": str(log)})
    saved = saved_at(repo)
    text = saved.read_text(encoding="utf-8") if saved and saved.is_file() else ""
    for want in ("Add rsi to bars.py", "streak next", "a.py", "M a.py", "1 file changed", "Go on from here",
                 f"edited this session: a.py, shellwrote.py, {outside}"):
        bad += [f"the packet lacks {want!r}"] * (want not in text)
    bad += ["a non-assistant row's tool call was counted as an edit"] * ("ghost.py" in text)
    bad += ["the parts no longer add up to 1,470 bytes"] * (sum(PARTS.values()) != 1470)
    cut = ends("a" * 500 + "b" * 500, 100)
    bad += ["ends() did not keep 2/5 of its size from the end"] * (not cut.endswith(" … " + "b" * 40) or "a" * 60 not in cut)
    jobs = "\n".join(f"{n}. " + f"job{n} words " * 40 for n in range(1, 7))
    for listed in (jobs, re.sub(r"(?m)^\d\. ", "- ", jobs)):
        cut = ends(listed, 1200, "x.jsonl")
        bad += [f"the jobs in the part left out were not named: {cut[600:900]}"] * ("left out, with jobs 3-5 of 6; the whole" not in cut or "job3" in cut)
        bad += ["naming them made the text longer"] * (len(cut) > len(ends(listed.replace("- ", "").replace(". ", " "), 1200, "x.jsonl")) + 2)
    bad += ["the packet is in the tree"] * (any(p.name == "ghm-packet.md" for p in repo.iterdir()))
    bad += ["the packet is over its cap"] * (len(text) > CAP + 2)
    given = lambda source: reply({"hook_event_name": "SessionStart", "cwd": str(repo), "source": source})  # noqa: E731
    bad += ["a /clear did not get the packet"] * (not given("clear"))
    bad += ["a fresh start with work in flight did not get it"] * (not given("startup"))
    bad += ["a resume was given it (its context is whole)"] * (given("resume") is not None)
    bad += ["an event that is not SessionStart or Stop got the packet"] * (
        reply({"hook_event_name": "UserPromptSubmit", "cwd": str(repo), "source": "clear"}) is not None)
    run("commit", "-q", "-am", "done")
    bad += ["a fresh start on a clean tree was given an old packet"] * (given("startup") is not None)
    bad += ["outside git it did something"] * (reply({"hook_event_name": "Stop", "cwd": tempfile.mkdtemp()}) is not None)
    events[0]["timestamp"] = "2020-01-01T00:00:00Z"
    events[0]["message"]["content"] = "Add rsi to bars.py " + "and say why " * 200
    log.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    reply({"hook_event_name": "Stop", "cwd": str(repo), "transcript_path": str(log)}, as_brief=True)
    note = saved.read_text(encoding="utf-8")
    bad += [f"the handbrief is {len(note.encode())} bytes, over 1,470"] * (len(note.encode()) > sum(PARTS.values()) + 80)
    bad += [f"the handbrief lacks its part {name}" for name in PARTS if f"\n{name}: " not in note]
    bad += ["a long task cut off the handbrief's last part"] * ("closed, never do again: " not in note or "done" not in note.splitlines()[-1])
    bad += ["a /clear did not get the handbrief"] * ("# Handbrief" not in json.dumps(given("clear")))
    summary = {"type": "user", "isCompactSummary": True, "message": {"content": "This session is being continued"}}
    log.write_text("\n".join(json.dumps(e) for e in events + [summary]), encoding="utf-8")
    bad += ["after a compaction the task as typed was the summary"] * (not transcript(str(log))[0].startswith("Add rsi"))
    events[0]["message"]["content"] = "Do change 1 first. " + "then more " * 300 + "Leave a handoff in scratch/ now."
    log.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
    reply({"hook_event_name": "Stop", "cwd": str(repo), "transcript_path": str(log)})
    text = saved.read_text(encoding="utf-8")
    bad += ["a long task lost its end in the packet"] * ("Leave a handoff in scratch/ now." not in text)
    bad += ["a long task lost its start in the packet"] * ("Do change 1 first." not in text)
    bad += ["a cut task did not say where the whole is"] * (str(log) not in text)
    bad += ["the packet is over its cap"] * (len(text) > CAP + 2)
    told_dir = os.environ.pop("GHM_HANDOFF_DIR", None)
    (repo / "scratch").mkdir(exist_ok=True)
    (repo / "scratch" / "handoff.md").write_text("left: change 3\n", encoding="utf-8")
    bad += ["a handoff in scratch/ was not named"] * ("scratch/handoff.md ; read it first" not in packet(repo, str(log)))
    (repo / "handoffs").mkdir(exist_ok=True)
    old = repo / "handoffs" / "2020-01-01_0000_x_handoff.md"
    old.write_text("long done\n", encoding="utf-8")
    bad += ["an old note in a fresh clone was named as new"] * (old.name in packet(repo, str(log)))
    old.unlink()
    (repo / "handoffs").mkdir(exist_ok=True)                          # a fresh clone: the file is seconds old, the note is not
    (repo / "handoffs" / "2020-10-01_0900_x_handoff.md").write_text("old\n", encoding="utf-8")
    bad += ["an old note in a fresh clone was offered as new"] * ("newest handoff" in packet(repo, str(log)))
    (repo / "handoffs" / f"{time.strftime('%Y-%m-%d_%H%M', time.localtime(time.time() - 7300))}_x_handoff.md").write_text("new\n", encoding="utf-8")
    bad += ["a note's age is not the one in its name"] * ("newest handoff (2 h old)" not in packet(repo, str(log)))
    shutil.rmtree(repo / "handoffs")
    empty = Path(tempfile.mkdtemp())
    subprocess.run(["git", "init", "-q", "--template=", str(empty)], capture_output=True)
    bad += ["a packet that names no file sent the reader to the files named above"] * ("files named above" in packet(empty))
    (empty / "new.py").write_text("x = 1\n", encoding="utf-8")
    bad += ["a packet that names an uncommitted file lost its last line"] * ("files named above" not in packet(empty))
    if told_dir is not None:
        os.environ["GHM_HANDOFF_DIR"] = told_dir
    (repo / ".claude").mkdir(exist_ok=True)
    typed = repo / ".claude" / "session-type.txt"
    typed.write_text("deep\n", encoding="utf-8")              # goal.word's file, written after this session began (2020)
    bad += ["the session's type was not in the packet or the handbrief"] * (
        "session type: deep (go on with its steps" not in packet(repo, str(log)) or "session type deep (go on" not in brief(repo, str(log)))
    os.utime(typed, (0, 0))
    bad += ["a type older than the session was given to it"] * (kind(repo, str(log)) != "")
    typed.unlink()
    qlog = repo.parent / (repo.name + "-q.jsonl")
    ask = lambda role, text: {"type": role, "message": {"role": role, "content": [{"type": "text", "text": text}]}}  # noqa: E731
    qlog.write_text("\n".join(json.dumps(e) for e in [ask("user", "go"), ask("assistant", "Done.\nShip it?")]), encoding="utf-8")
    bad += ["an unanswered question was not in the packet (from handoff.ask)"] * ("open questions: Ship it?" not in packet(repo, str(qlog)))
    qlog.write_text("\n".join(json.dumps(e) for e in [ask("user", "go"), ask("assistant", "Which branch?"), ask("user", "main"),
                                                    ask("assistant", "Done.")]), encoding="utf-8")
    bad += ["an answered question was listed as open"] * ("open questions" in packet(repo, str(qlog)))
    bad += handover(repo)
    aged = "- keep @2026-12-03 a\n- old @2026-10-01 b\n- undated\n"
    gone = expire(aged, 10, date(2026, 12, 4))
    bad += ["expire: an old dated line stayed live (from packet.expiry)"] * ("old @2026-10-01" in gone.split("expired:")[0])
    bad += ["expire: a fresh or undated line moved"] * ("keep @2026-12-03" not in gone.split("expired:")[0] or "undated" not in gone.split("expired:")[0])
    bad += ["expire: a second run moved a line again"] * (expire(gone, 10, date(2026, 12, 4)) != gone)
    for item in bad:
        print("  " + item)
    top = Path(tempfile.mkdtemp())                        # a folder of repos (a multi-repo session's folder)
    subprocess.run(["git", "init", "-q", "--template=", str(top)], capture_output=True)
    shutil.move(str(repo), str(top / "one"))
    many = packet(top)
    bad += [f"a folder of repos did not name the repo inside: {many!r}"] * (
        "git: one: " not in many or "one: uncommitted" not in many or "one:" not in brief(top))
    if session is not None:
        os.environ["CLAUDE_PROJECT_DIR"] = session
    print("STATE PACKET FAILED" if bad else f"STATE PACKET OK ({len(text)} bytes)")
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--selftest"]:
        sys.exit(selftest())
    if sys.argv[1:2] == ["expire"] and len(sys.argv) >= 5 and sys.argv[3] == "--days":
        target = Path(sys.argv[2])
        target.write_text(expire(target.read_text(encoding="utf-8"), int(sys.argv[4]), date.today()), encoding="utf-8")
        sys.exit(0)
    if sys.argv[1:2] == ["now"]:
        print(packet(Path(sys.argv[2] if len(sys.argv) > 2 else ".")))
        sys.exit(0)
    try:
        event = json.loads(sys.stdin.read() or "{}")
        event = event if isinstance(event, dict) else {}
        answer = reply(event, as_brief=os.environ.get("GHM_PACKET") == "brief")
        if answer:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            print(json.dumps(answer))
    except Exception:                                        # a packet that cannot be made is no reason to stop a session
        pass
    sys.exit(0)
