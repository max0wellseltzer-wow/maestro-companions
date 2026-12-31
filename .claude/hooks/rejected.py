"""The counterfactual ledger: ideas a session weighed and turned down, kept through compaction so it does not weigh them again.

    a command      python .claude/hooks/rejected.py add "<the idea>" "<why not>"
                   python .claude/hooks/rejected.py list
    a hook         SessionStart and PreCompact:  python -S -B .claude/hooks/rejected.py
                   Stop (idea #53, 2026-12-18): once per session, after ASK_AFTER tool calls with no `rejected.py add`
                   among them, the end of a reply is held with one question: was anything turned down? Asked, not
                   scraped from the reply (phrase-matching misfires on quoted text, IDEAS.md Crucible verdict).
                   Never twice in a session, never while a Stop hook already holds the reply (stop_hook_active).
    python rejected.py --selftest

A summary keeps what was done, and drops what was decided against: the library ruled out, the fix tried and undone,
the design turned down and why. After a compaction or a /clear the session meets the same question with none of the
reasons and pays to weigh it all again, sometimes to pick the idea it already refused. This piece keeps those calls
outside the context: the session writes one with `add` (an idea and why not, at most SIZE characters each), into
.claude/state/rejected.jsonl in the repo. At a compaction the summary is told to carry them word for word
(PreCompact prints instructions for the summary); after a compaction or a /clear (SessionStart compact, clear) the
ones of the last HOURS hours are given back, newest last, at most SHOWN, so a reason that went with the summary is
still there. At a fresh start the session is told the command in one line (RULE) and nothing else: an old refusal is
not shown to a new task. nearest: goal.line (the one goal, kept through compaction) and memory.base (what is true
for good); delta: here it is what was ruled out, for the task at hand only. Cost every session: RULE at start (about
50 tokens); after a compaction, the ledger's lines. Standard library only.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

HOURS = 24
SHOWN = 15
SIZE = 300
ASK_AFTER = 20          # tool calls: a short session has weighed little, and a question costs a turn
ASK = ("compact.rejected: before you end, did this session weigh an approach and turn it down? Record each in one call: "
       '`python .claude/hooks/rejected.py add "<idea>" "<why not>"`. If none, end now; this is asked once a session.')
RULE = ('[compact.rejected: when you turn an approach down after weighing it, record it in one call: '
        '`python .claude/hooks/rejected.py add "<idea>" "<why not>"`. It comes back after a compaction or /clear.]')


def ledger(root: Path | None = None) -> Path:
    return Path(root or os.environ.get("CLAUDE_PROJECT_DIR") or ".") / ".claude" / "state" / "rejected.jsonl"


def recent(root: Path | None = None, now: float | None = None) -> list[dict]:
    edge = (now or time.time()) - HOURS * 3600
    try:
        rows = [json.loads(line) for line in ledger(root).read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, ValueError):
        return []
    return [row for row in rows if row.get("t", 0) >= edge][-SHOWN:]


def add(idea: str, why: str, root: Path | None = None, now: float | None = None) -> Path:
    path = ledger(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"t": now or time.time(), "idea": " ".join(idea.split())[:SIZE],
                                 "why": " ".join(why.split())[:SIZE]}) + "\n")
    return path


def shown(rows: list[dict]) -> str:
    return "\n".join(f"- {row['idea']}  -- no, because: {row['why']}" for row in rows)


def calls(transcript: str) -> list[str]:
    """The text of each tool call in the transcript (name and input), in order."""
    out = []
    try:
        lines = Path(transcript).read_text(encoding="utf-8", errors="replace").splitlines() if transcript else []
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        msg = row.get("message") if isinstance(row, dict) else None
        parts = msg.get("content") if isinstance(msg, dict) and msg.get("role") == "assistant" else None
        for part in parts if isinstance(parts, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                out.append(json.dumps(part.get("input"), ensure_ascii=False))
    return out


def stop(told: dict, root: Path | None = None) -> dict | None:
    """Hold the end of a reply once a session to ask for refusals (see the docstring), else None."""
    session = "".join(c for c in str(told.get("session_id") or "") if c.isalnum() or c in "-_")
    if not session or told.get("stop_hook_active"):
        return None
    done = calls(str(told.get("transcript_path") or ""))
    if len(done) < ASK_AFTER or any("rejected.py add" in c or "rejected.py\" add" in c for c in done):
        return None
    mark = ledger(root).parent / "rejected-asked.txt"
    try:
        asked = mark.read_text(encoding="utf-8").split()
    except OSError:
        asked = []
    if session in asked:
        return None
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text(" ".join((asked + [session])[-200:]), encoding="utf-8")
    return {"decision": "block", "reason": ASK}


def reply(told: dict, root: Path | None = None, now: float | None = None) -> str:
    event, source = told.get("hook_event_name"), told.get("source")
    rows = recent(root, now)
    if event == "PreCompact":
        return ("compact.rejected: carry these word for word into the summary; they are approaches already turned down:\n"
                + shown(rows)) if rows else ""
    if event == "SessionStart" and source in ("compact", "clear"):
        return (f"[compact.rejected: approaches this work already weighed and turned down. Do not reopen one unless "
                f"something it depended on has changed:\n{shown(rows)}]\n{RULE}") if rows else RULE
    return RULE if event == "SessionStart" else ""


def selftest() -> int:
    import tempfile
    bad, root, now = [], Path(tempfile.mkdtemp()), time.time()
    bad += ["a fresh start was not told the rule"] * (reply({"hook_event_name": "SessionStart", "source": "startup"}, root) != RULE)
    bad += ["an empty ledger gave the summary instructions"] * bool(reply({"hook_event_name": "PreCompact"}, root))
    add("use sqlite for the cache", "two writers lock it on Windows", root, now - 60)
    add("old idea", "from days ago", root, now - (HOURS + 1) * 3600)
    before = reply({"hook_event_name": "PreCompact"}, root, now)
    bad += ["the summary was not told to carry the refusal"] * ("use sqlite for the cache" not in before)
    after = reply({"hook_event_name": "SessionStart", "source": "compact"}, root, now)
    bad += ["the refusal was not given back after a compaction"] * ("two writers lock it" not in after)
    bad += ["an old refusal was given back"] * ("old idea" in after)
    bad += ["a fresh start was shown old refusals"] * ("sqlite" in reply({"hook_event_name": "SessionStart", "source": "startup"}, root, now))
    tx = root / "t.jsonl"
    use = lambda cmd: json.dumps({"message": {"role": "assistant", "content": [{"type": "tool_use", "input": {"command": cmd}}]}})
    tx.write_text("\n".join(use("ls") for _ in range(ASK_AFTER - 1)) + "\n", encoding="utf-8")
    ev = {"hook_event_name": "Stop", "session_id": "s1", "transcript_path": str(tx)}
    bad += ["a short session was asked"] * (stop(ev, root) is not None)
    tx.write_text(tx.read_text() + use("ls") + "\n", encoding="utf-8")
    bad += ["stop_hook_active was asked"] * (stop({**ev, "stop_hook_active": True}, root) is not None)
    got = stop(ev, root) or {}
    bad += ["a long session with no refusal recorded was not asked"] * (got.get("decision") != "block" or "rejected.py add" not in got.get("reason", ""))
    bad += ["asked twice in one session"] * (stop(ev, root) is not None)
    tx.write_text(tx.read_text() + use('python .claude/hooks/rejected.py add "a" "b"') + "\n", encoding="utf-8")
    bad += ["a session that recorded one was asked"] * (stop({**ev, "session_id": "s2"}, root) is not None)
    add("x" * 1000, "y", root, now)
    bad += ["a long idea was not cut"] * any(len(row["idea"]) > SIZE for row in recent(root, now))
    for item in bad:
        print("  " + item)
    print("COMPACT REJECTED FAILED" if bad else "COMPACT REJECTED OK")
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--selftest"]:
        sys.exit(selftest())
    if sys.argv[1:2] == ["add"]:
        if len(sys.argv) < 4:
            sys.exit('usage: rejected.py add "<the idea>" "<why not>"')
        print(f"recorded in {add(sys.argv[2], sys.argv[3])}")
        sys.exit(0)
    if sys.argv[1:2] == ["list"]:
        print(shown(recent()) or "nothing turned down in the last day")
        sys.exit(0)
    try:
        event = json.loads(sys.stdin.read() or "{}")
        event = event if isinstance(event, dict) else {}
        if event.get("hook_event_name") == "Stop":
            held = stop(event, Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or "."))
            print(json.dumps(held)) if held else None
            sys.exit(0)
        said = reply(event)
        if said:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            print(said)
    except Exception:                                        # the session goes on without the ledger
        pass
    sys.exit(0)
