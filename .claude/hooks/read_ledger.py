"""PostToolUse and SessionStart hook: what this session already read and edited, given back after it forgets.
Installed by recall.ledger as .claude/hooks/read_ledger.py. Standard library only.

REPAY (ticket 25) is what a session pays again when it forgets: after a compaction or a /clear it reads again the
files it had read, to learn what it knew. This keeps the knowing in a file, by code, no model:

  PostToolUse (Read, Bash, Edit, Write): each file read (Read with its offset and limit; `cat`, `sed -n A,Bp`, `head`,
  `tail`, `nl` in a shell command) and each file edited is added to .claude/ledger/<session>.tsv.
  SessionStart, source compact, clear or resume: the newest LIMIT entries come back as context, one line a file:
  the line ranges already read, and whether it was edited after (then the new lines are worth a look; the rest is
  in the summary or can be read by range). Nothing at a fresh start: there is nothing to forget yet.
  Each such start also marks the ledger (a `#forgot` line), so the next one knows what came after it.

  --edits (the hook's argument): give back only the files edited since the last mark, at most EDITS lines.
  Ticket 26: the full ledger (up to 40 lines) cost 35% on a task that compacts 5-9 times, since what it gave back
  filled the context and brought the next compaction sooner; this gives back what the summary is likeliest to lose
  (the newest edits) in a few lines.

  --claims (the hook's argument, on UserPromptSubmit): show the last failed claim in config/claims.jsonl whose words
  match the prompt (3 shared words of 4+ letters, at most 200 bytes); silent otherwise.
  Carries failed-claim surfacing from receipts.recall (folded 2026-12-18).

    --selftest
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path[:0] = [str(HERE.parent)]
if not (HERE.parent / "hookkit.py").is_file():      # beside decides; in GithubMaster the kit's folder, after the standard library
    sys.path += [str(p) for p in HERE.parents if p.name == "kits"][:1]
import hookkit as kit  # noqa: E402
ROOT = next((p for p in HERE.parents if (p / ".claude").is_dir()), HERE.parent)
_SESSION = os.environ.get("CLAUDE_PROJECT_DIR")   # run from a plugin, this file is in none of the session's folders:
if _SESSION and Path(_SESSION).is_dir() and Path(_SESSION).resolve() not in (ROOT, *HERE.parents):
    ROOT = Path(_SESSION).resolve()               # the session's repo, which Claude Code names to every hook
LIMIT = 40          # files given back after a compaction; past this they are counted
KEPT_DAYS = 30      # a session's ledger is deleted when a new session starts one and it is older than this
EDITS = 10          # with --edits: files edited since the last compaction, at most this many
MARK = "#forgot"    # a line the ledger gets at each compaction, /clear or resume
LEDGERS = ".claude/ledger/"


SHELL_READ = re.compile(r"(?:^|[;&|]\s*)(?:cat|nl|head(?:\s+-n?\s*\d+)?|tail(?:\s+-n?\s*\d+)?|sed\s+-n\s+'?\"?(\d+),(\d+)p'?\"?)\s+([^\s;&|<>]+)")


def entries(event: dict) -> list[tuple[str, str]]:
    """(path, what) for one tool call: what is `read a-b`, `read whole` or `edited`."""
    tool, given = event.get("tool_name"), event.get("tool_input")
    given = given if isinstance(given, dict) else {}
    if tool == "Read" and given.get("file_path"):
        start = int(given.get("offset") or 1)
        return [(given["file_path"], f"read {start}-{start + int(given['limit']) - 1}" if given.get("limit") else "read whole")]
    if tool in ("Edit", "Write", "MultiEdit") and given.get("file_path"):
        return [(given["file_path"], "edited")]
    if tool in ("Bash", "PowerShell"):
        return [(path, f"read {a}-{b}" if a else "read whole") for a, b, path in SHELL_READ.findall(str(given.get("command", "")))]
    return []


def ledger(root: Path, session: str) -> Path:
    return root / ".claude" / "ledger" / f"{re.sub(r'[^A-Za-z0-9_-]', '_', session or 'session')}.tsv"


def record(root: Path, event: dict) -> int:
    found = [(path, what) for path, what in entries(event) if kit.one_line(path) and "\t" not in path]  # a path with a break
    # or a tab would be read back as two records or two fields: "x\u2028#forgot" forges a mark that hides earlier edits
    if found:
        target = ledger(root, event.get("session_id", ""))
        if not target.parent.is_dir():
            kit.exclude(root, LEDGERS)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():                      # a new session: ledgers of sessions untouched for KEPT_DAYS go (one file per session, forever)
            import time
            for old in target.parent.glob("*.tsv"):
                try:
                    if old.stat().st_mtime < time.time() - KEPT_DAYS * 86400:
                        old.unlink()
                except OSError:
                    pass
        with target.open("a", encoding="utf-8") as out:
            out.writelines(f"{path}\t{what}\n" for path, what in found)
    return len(found)


def recall(root: Path, session: str) -> str:
    target = ledger(root, session)
    if not target.is_file():
        return ""
    files: dict = {}
    for line in target.read_text(encoding="utf-8").splitlines():
        if line.startswith(MARK):
            continue
        path, _, what = line.partition("\t")
        files.setdefault(path, [])
        if what == "edited":
            files[path] = [w for w in files[path] if w != "edited (after the reads)"] + ["edited (after the reads)"]
        elif what not in files[path]:
            files[path].append(what)
    newest = list(files)[-LIMIT:]
    lines = [f"- {path}: {', '.join(files[path])}" for path in newest]
    more = len(files) - len(newest)
    return ("What this session read and edited before it forgot (recall.ledger; REPAY is paying for it again): read "
            "only what changed or what you need and do not have; the summary holds the rest.\n" + "\n".join(lines)
            + (f"\n- and {more} older files" if more else ""))


def recall_edits(root: Path, session: str) -> str:
    """The files edited since the last mark, newest last, at most EDITS: the short form of recall()."""
    target = ledger(root, session)
    if not target.is_file():
        return ""
    lines = target.read_text(encoding="utf-8").splitlines()
    since = max((i for i, line in enumerate(lines) if line.startswith(MARK)), default=-1) + 1
    edited = list(dict.fromkeys(line.partition("\t")[0] for line in lines[since:] if line.endswith("\tedited")))
    if not edited:
        return ""
    more = len(edited) - EDITS
    return ("Edited since the last compaction (recall.ledger --edits): " + ", ".join(edited[-EDITS:])
            + (f", and {more} more" if more > 0 else "") + ". Read only what you need of them, by range.")


def mark(root: Path, session: str) -> None:
    target = ledger(root, session)
    if target.is_file():
        with target.open("a", encoding="utf-8") as out:
            out.write(MARK + "\n")


CLAIMS = Path("config") / "claims.jsonl"


def failed_claim(root: Path, prompt: str) -> str:
    """The last failed claim ({"id", "claim", "held": false} in config/claims.jsonl) sharing 3+ words (4+ letters) with the prompt,
    as at most 200 bytes; "" when none."""
    words = lambda t: set(re.findall(r"[a-z]{4,}", t.lower()))
    want, found = words(prompt), ""
    try:
        lines = (root / CLAIMS).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for text in lines:
        try:
            row = json.loads(text)
            if row["held"] is False and len(want & words(str(row["claim"]))) >= 3:
                found = f"[recall] failed before, {row.get('id', '?')}: {row['claim']}"
        except (ValueError, KeyError, TypeError):
            continue
    return found.encode("utf-8")[:200].decode("utf-8", "ignore")


def selftest() -> int:
    bad = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".claude").mkdir()
        calls = [{"tool_name": "Read", "tool_input": {"file_path": "a.py", "offset": 10, "limit": 20}},
                 {"tool_name": "Bash", "tool_input": {"command": "cd x && sed -n '5,9p' b.py && cat c.md"}},
                 {"tool_name": "Edit", "tool_input": {"file_path": "a.py"}},
                 {"tool_name": "Grep", "tool_input": {"pattern": "x"}}]
        counts = [record(root, {**c, "session_id": "s1"}) for c in calls]
        bad += [f"recorded {counts}, not 1, 2, 1, 0"] * (counts != [1, 2, 1, 0])
        bad += ["a non-dict tool_input was recorded"] * (record(root, {"tool_name": "Bash", "tool_input": [1], "session_id": "s1"}) != 0)
        said = recall(root, "s1")
        for want in ("a.py: read 10-29, edited (after the reads)", "b.py: read 5-9", "c.md: read whole"):
            bad += [f"recall lacks {want!r}"] * (want not in said)
        bad += ["another session's ledger was given back"] * (recall(root, "s2") != "")
        for cut in kit.BREAKS + ("\t",):            # a path that would read back as two records (a forged #forgot mark) or fields
            record(root, {"tool_name": "Edit", "tool_input": {"file_path": f"x{cut}#forgot"}, "session_id": "s1"})
            record(root, {"tool_name": "Edit", "tool_input": {"file_path": f"y{cut}z.py"}, "session_id": "s1"})
        bad += [f"a path with a break or tab was written: {recall_edits(root, 's1')!r}"] * ("a.py" not in recall_edits(root, "s1") or "z.py" in recall(root, "s1"))
        import time
        stale = ledger(root, "ancient")
        stale.write_text("old.py\tread whole\n", encoding="utf-8")
        os.utime(stale, (time.time() - 90 * 86400,) * 2)
        record(root, {"tool_name": "Read", "tool_input": {"file_path": "n.py"}, "session_id": "s9"})
        bad += ["a ledger 90 days old was kept"] * stale.exists()
        bad += ["a recent session's ledger was deleted"] * (not ledger(root, "s1").exists())
        short = recall_edits(root, "s1")
        bad += [f"--edits gave {short!r}"] * ("a.py" not in short or "b.py" in short or "c.md" in short)
        mark(root, "s1")
        bad += ["--edits gave back an edit from before the mark"] * (recall_edits(root, "s1") != "")
        record(root, {"tool_name": "Write", "tool_input": {"file_path": "d.py"}, "session_id": "s1"})
        bad += ["--edits missed an edit after the mark"] * ("d.py" not in recall_edits(root, "s1"))
        bad += ["the mark broke the full recall"] * ("#forgot" in recall(root, "s1") or "a.py" not in recall(root, "s1"))
    with tempfile.TemporaryDirectory() as tmp:
        clone = Path(tmp)
        subprocess.run(["git", "init", "-q", str(clone)], capture_output=True)
        for name in ("a.py", "b.py"):
            record(clone, {"tool_name": "Edit", "tool_input": {"file_path": name}, "session_id": "s1"})
        status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=clone,
                                capture_output=True, text=True).stdout
        bad += [f"the ledger is not kept out of git: {status!r}"] * ("ledger" in status or not ledger(clone, "s1").is_file())
        excluded = (clone / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        bad += ["the exclude line is there more than once"] * (excluded.count(LEDGERS) != 1)
        def start(source):
            return subprocess.run([sys.executable, "-S", "-B", str(Path(__file__).resolve())], capture_output=True, text=True,
                                  input=json.dumps({"hook_event_name": "SessionStart", "source": source, "session_id": "s1"}),
                                  env={**os.environ, "CLAUDE_PROJECT_DIR": str(clone)})
        fresh, after = start("startup"), start("compact")
        bad += [f"the SessionStart hook spoke at startup: {fresh.stdout[:80]!r}"] * bool(fresh.stdout.strip())
        bad += [f"the SessionStart hook did not give the ledger back after a compaction: {after.stdout[:120]!r}"] * (
            after.returncode != 0 or "a.py" not in after.stdout or "additionalContext" not in after.stdout)
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "config").mkdir()
        rows = [{"id": "c1", "claim": "the warm prefix cache hit rate improves", "held": False},
                {"id": "c2", "claim": "the warm prefix cache hit rate is stable", "held": False},
                {"id": "c3", "claim": "warm prefix cache works everywhere " + "x" * 300, "held": True}]
        (Path(tmp) / CLAIMS).write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
        said = failed_claim(Path(tmp), "does the warm prefix cache hit rate hold up")
        bad += [f"failed claim not surfaced: {said!r}"] * (not said or "c2" not in said or len(said.encode()) > 200)
        bad += ["spoke on 2 shared words"] * bool(failed_claim(Path(tmp), "warm cache please"))
        bad += ["spoke on a held claim"] * bool(failed_claim(Path(tmp), "works everywhere cache"))
        bad += ["spoke with no claims file"] * bool(failed_claim(Path(tmp) / "none", "warm prefix cache hit rate"))
    for line in bad:
        print("  " + line)
    print("READ LEDGER FAILED" if bad else "READ LEDGER OK")
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        sys.exit(selftest())
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        sys.exit(0)
    event = event if isinstance(event, dict) else {}
    if event.get("hook_event_name") == "SessionStart":
        said = ""
        if event.get("source") in ("compact", "clear", "resume"):
            session = event.get("session_id", "")
            said = recall_edits(ROOT, session) if "--edits" in sys.argv[1:] else recall(ROOT, session)
            mark(ROOT, session)
        if said:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": said}}))
    elif event.get("hook_event_name") == "UserPromptSubmit":
        said = failed_claim(ROOT, str(event.get("prompt") or "")) if "--claims" in sys.argv[1:] else ""
        if said:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": said}}))
    else:
        record(ROOT, event)
