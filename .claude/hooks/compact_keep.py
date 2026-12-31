"""PreCompact hook: say what the summary of a long session must keep. Installed by compact.base as
.claude/hooks/compact_keep.py. Standard library only.

When a session's context fills, Claude Code replaces the conversation with a summary. What the summary
drops is gone: a ruling of Max's becomes "the user gave feedback", a file left uncommitted is forgotten,
a question he has not answered gets answered by guess. Whatever this hook prints becomes instructions for
writing that summary (Claude Code hooks reference, PreCompact). It prints two things:

  KEEP    what to carry over word for word, and what to drop.
  facts   what it can read off the workspace itself, which therefore survives exactly: the files changed
          and not committed, the short-term memory notes and the questions waiting on Max (when
          memory.base is installed).

After a compaction Claude Code runs the SessionStart hooks again, so the rules and the map of what exists
come back on their own; this hook does not repeat them.

The owner's own words are the one thing a summary must never reword, so they do not go through it. Before
the summary is written, the newest messages the owner typed (WORDS bytes at most, newest first, a long
one cut) are copied from the transcript to scratch/compact/<session>.txt; with `--after`, as the
SessionStart hook for source "compact", they are put back word for word under the summary. Taken from
OpenAI Codex (core/src/compact.rs keeps 20,000 tokens of user messages and rebuilds history as those
messages plus the summary). Text a hook or the harness put into a turn is not the owner's and is left out.

With `--note`, as the PostCompact hook, every compaction is filed by code at no model cost: the summary Claude
Code wrote (compact_summary), its trigger (auto or manual), the size before and after (from the transcript's
compact_boundary row; seen live on 2.1.332 that row is written after PostCompact runs, so the size before is the
last request's usage, which equalled the boundary's pre_tokens in both runs, and the size after reads "not known";
the stream-json compact_boundary event has it), and which of the owner's typed prompts and
which edited file names since the last compaction the summary does not hold verbatim (its <summary> part, what
the session is given: seen live, compact_summary also holds an <analysis> that is dropped). So each real
compaction is also a recall measurement. The file goes where it is never committed by default: the folder
GHM_COMPACT_DIR names; else `compactions/` in GHM_HANDOFF_DIR when that folder lies outside the repo (beside
the handoffs); else `ghm-compactions/` in the repo's git folder. A prompt is shown by its first 120 characters.

    --after       SessionStart, source compact: give back the words saved before the summary
    --note        PostCompact: file the summary, its trigger and sizes, and what it did not keep verbatim
    --selftest

Carries the size-target line from compact.budget, the keep-list of identifiers from compact.names and the ruling lines of
older prompts from compact.rulings (folded 2026-12-18). The PreCompact print gains a size line (about 150 bytes) and a list of
up to 30 identifiers (about 300 bytes); the words file gains up to 1,500 bytes of the owner's ruling lines (never, always,
only, must, don't) from prompts that fell out of the WORDS window, which compact.base alone loses.
"""

from __future__ import annotations

import json
import re
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = next((p for p in HERE.parents if (p / ".git").exists() or (p / ".claude").is_dir()), HERE.parent)   # copied, or where it lives
_SESSION = os.environ.get("CLAUDE_PROJECT_DIR")   # run from a plugin, this file is in none of the session's folders:
if _SESSION and Path(_SESSION).is_dir() and Path(_SESSION).resolve() not in (ROOT, *HERE.parents):
    ROOT = Path(_SESSION).resolve()               # the session's repo, which Claude Code names to every hook
FILES = 40          # uncommitted files named; past this they are counted
WORDS, ONE = 8000, 2000     # bytes of the owner's newest messages kept through a compaction; bytes of any one
OWNER = os.environ.get("GHM_OWNER") or "the owner"      # what this PC's owner is called: an installer writes it into the settings
KEEP = f"""Keep in the summary, word for word where quoted:
- Every decision or ruling {OWNER} made, in their own words, with what it was about. Never paraphrase one.
- Every question still waiting on {OWNER}. Do not answer it in the summary.
- What was tried and failed, and why, so it is not tried again.
- What is done and proven (the command and its result), apart from what is only claimed.
- The exact next step, and the files it touches.
Drop: tool output already acted on, file contents that can be read again, and the back-and-forth that led to a decision."""


def run(*args: str) -> list[str]:
    try:
        done = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [line for line in done.stdout.splitlines() if line.strip()]


def facts() -> str:
    out = []
    changed = run("git", "status", "--porcelain")
    if changed:
        out.append(f"Files changed and not committed right now ({len(changed)}); keep this list exactly:")
        out += ["  " + line for line in changed[:FILES]]
        if len(changed) > FILES:
            out.append(f"  (+{len(changed) - FILES} more: `git status`)")
    memory = ROOT / ".claude" / "hooks" / "memory.py"
    notes = run(sys.executable, "-S", "-B", str(memory), "list", "working") if memory.is_file() else []
    if notes:
        out.append("Short-term memory notes (keep each path; the note holds the detail, so do not restate it):")
        out += ["  " + line for line in notes[:12]]
    return "\n".join(out)


INJECTED = re.compile(r"<(system-reminder|command-[a-z]+|local-command-[a-z]+|task-notification|user-prompt-submit-hook)"
                      r"\b[^>]*>.*?</\1>", re.S)             # what the harness wraps into a turn; pasted HTML is the owner's
NOT_SAID = ("[Request interrupted by user", "The conversation before this point was summarized.")


def typed(entry: dict, strict: bool = False) -> str:
    """What the owner typed in one transcript line, without what a hook or the harness added; "" if none.
    `strict`: the transcript marks typed turns (origin.kind "human"), so a line without the mark is not one."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("isSidechain"):
        return ""
    origin = entry.get("origin")
    if (origin.get("kind") if isinstance(origin, dict) else None) != "human" and (strict or isinstance(origin, dict)):
        return ""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content if isinstance(content, list) else []
    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
        return ""
    texts = [INJECTED.sub("", b.get("text") or "").strip() for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(t for t in texts if t and not t.startswith(NOT_SAID)).strip()


def keep_entries(transcript: Path) -> list[dict]:
    """Every JSON object line of a transcript; [] when it cannot be read."""
    entries = []
    try:
        with open(transcript, encoding="utf-8", errors="replace", newline="") as lines:
            for line in lines:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                entries += [entry] * isinstance(entry, dict)
    except OSError:
        return []
    return entries


def marked(entries: list[dict]) -> bool:
    return any(isinstance(e.get("origin"), dict) for e in entries if e.get("type") == "user")


def words(transcript: Path) -> list[str]:
    """The owner's newest messages, oldest first, within WORDS bytes; one over ONE bytes is cut."""
    entries = keep_entries(transcript)
    strict = marked(entries)
    said = [text for text in (typed(e, strict) for e in entries) if text]
    kept, used = [], 0
    for text in reversed(said):
        raw = text.encode("utf-8")
        if len(raw) > ONE:
            text = raw[:ONE].decode("utf-8", "ignore") + f" …(+{len(raw) - ONE} bytes cut)"
        used += len(text.encode("utf-8"))
        if used > WORDS and kept:
            break
        kept.append(text)
    return kept[::-1]


RULE = re.compile(r"(?i)\b(never|always|only|must|don'?t|do not|not allowed)\b")
RULES = 1500        # bytes of ruling lines from prompts older than the word window


def older_rules(transcript: Path) -> list[str]:
    """Lines that rule (never, always, only, must, don't, do not, not allowed), as typed, from the owner's prompts that fell
    out of the WORDS window, newest first, without repeats, within RULES bytes. From compact.rulings."""
    entries = keep_entries(transcript)
    strict = marked(entries)
    said = [text for text in (typed(e, strict) for e in entries) if text]
    older = said[:max(0, len(said) - len(words(transcript)))]
    out, seen, used = [], set(), 0
    for text in reversed(older):
        for line in text.splitlines():
            line = line.strip()
            if RULE.search(line) and line not in seen:
                seen.add(line)
                used += len(line.encode("utf-8")) + 1
                if used > RULES:
                    return out[::-1]
                out.append(line)
    return out[::-1]


def size_line(event: dict) -> str:
    """How big the summary may be: the files the last 20 assistant turns read or edited, their bytes on disk, plus 25 percent.
    "" when they name no file that exists. From compact.budget."""
    rows = [e for e in keep_entries(Path(str(event.get("transcript_path") or ""))) if e.get("type") == "assistant"][-20:]
    files = set()
    for row in rows:
        for part in (row.get("message") or {}).get("content") or []:
            ask = part.get("input") if isinstance(part, dict) and part.get("type") == "tool_use" else None
            raw = isinstance(ask, dict) and (ask.get("file_path") or ask.get("notebook_path"))
            if raw and part.get("name") in EDITS + ("Read",):
                path = Path(str(raw)) if Path(str(raw)).is_absolute() else ROOT / str(raw)
                if path.is_file():
                    files.add(path.resolve())
    if not files:
        return ""
    total = sum(f.stat().st_size for f in files)
    return (f"Keep the summary to about {int(total * 1.25)} bytes: the next task is likely to read {len(files)} file(s), "
            f"{total} bytes, named in the last 20 turns, plus a 25 percent margin.")


IDENT = re.compile(r"(?<![\w/.])(?:[A-Za-z_]\w*_\w+|[a-z]+[A-Z]\w*|[\w/.-]+\.(?:py|md|json|txt|sh|ts|js))(?!\w)")


def kept_names_line(event: dict) -> str:
    """The 30 identifiers (snake_case, camelCase, code file names) used at least twice in the session's text; "" if none.
    From compact.names."""
    from collections import Counter
    counts = Counter()
    for e in keep_entries(Path(str(event.get("transcript_path") or ""))):
        counts.update(n for n in IDENT.findall(keep_entry_text(e)) if len(n) >= 4)
    names = [n for n, c in counts.most_common(30) if c >= 2]
    return "The summary must keep these identifiers: " + ", ".join(names) if names else ""


def saved(session: str) -> Path:
    name = "".join(c for c in session if c.isalnum() or c in "-_")[:64] or "session"
    return ROOT / "scratch" / "compact" / f"{name}.txt"


def keep_words(event: dict) -> None:
    said = words(Path(str(event.get("transcript_path") or "")))
    rules = older_rules(Path(str(event.get("transcript_path") or "")))
    where = saved(str(event.get("session_id") or ""))
    if said:
        said = said + (["Rulings from older prompts, as typed:\n" + "\n".join(rules)] if rules else [])
        where.parent.mkdir(parents=True, exist_ok=True)
        mark = where.parent / ".gitignore"                   # the owner's words may hold a pasted secret: never committed
        if not mark.exists():
            mark.write_text("*\n", encoding="utf-8")
        where.write_text("\n\n---\n\n".join(said), encoding="utf-8", newline="")
    else:
        where.unlink(missing_ok=True)                       # never give back an older compaction's words


def give_back(event: dict) -> str:
    where = saved(str(event.get("session_id") or ""))
    if event.get("source") not in (None, "compact") or not where.is_file():
        return ""
    return (f"The conversation before this point was summarized. These are the last messages {OWNER} typed, word "
            f"for word, oldest first (copied from the transcript before the summary was written: "
            f"{where.relative_to(ROOT).as_posix()}). Where the summary differs from them, they are right. "
            f"Do not redo work the summary says is done.\n\n" + where.read_bytes().decode("utf-8", "replace"))


EDITS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
SHOWN = 120         # characters of a prompt named in a note


def boundary(entry: dict) -> bool:
    return entry.get("type") == "system" and entry.get("subtype") == "compact_boundary"


def kept_part(summary: str) -> str:
    """What the continued session is given: the <summary> body. Seen live on 2.1.332, compact_summary also holds
    the model's <analysis>, which is dropped, so a prompt quoted only there is not kept."""
    found = re.search(r"<summary>(.*?)(?:</summary>|$)", summary, re.S)
    return found.group(1).strip() if found else re.sub(r"<analysis>.*?</analysis>", "", summary, flags=re.S).strip()


def keep_entry_text(entry: dict) -> str:
    content = (entry.get("message") or {}).get("content") if isinstance(entry.get("message"), dict) else None
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return content if isinstance(content, str) else ""


def since_boundary(entries: list[dict], summary: str = "") -> tuple[list[dict], dict]:
    """The rows this compaction summarized, and its boundary row ({} when not written yet). The last boundary is
    this compaction's own when the summary row after it holds this summary; with no summary to compare, when no
    conversation row follows it. Else this one's is still to come (seen live: it is written after PostCompact),
    and an earlier compaction's boundary must not lend this one its rows or sizes (two /compact in a row)."""
    cuts = [i for i, e in enumerate(entries) if boundary(e)]
    strict = marked(entries)                                # the /compact command rows after a boundary are not talk
    talk = lambda e: e.get("type") == "assistant" or bool(typed(e, strict))   # noqa: E731
    body = squash(kept_part(summary))[:200]
    told = next((e for e in entries[cuts[-1] + 1:] if e.get("isCompactSummary")), None) if cuts else None
    own = body in squash(keep_entry_text(told)) if body and told is not None else \
        not any(talk(e) for e in entries[cuts[-1] + 1:]) if cuts else False
    if cuts and own:
        start = cuts[-2] + 1 if len(cuts) > 1 else 0
        return entries[start:cuts[-1]], entries[cuts[-1]]
    return entries[cuts[-1] + 1:] if cuts else entries, {}


def boundary_sizes(rows: list[dict], cut: dict) -> tuple[int | None, int | None]:
    """Tokens before and after the compaction: the boundary's own numbers, else the last request's usage."""
    meta = cut.get("compactMetadata") or cut.get("compact_metadata") or {}
    meta = meta if isinstance(meta, dict) else {}
    pre, post = meta.get("preTokens", meta.get("pre_tokens")), meta.get("postTokens", meta.get("post_tokens"))
    if not isinstance(pre, int):
        pre = None
        for row in reversed(rows):
            usage = (row.get("message") or {}).get("usage") if isinstance(row.get("message"), dict) else None
            if row.get("type") == "assistant" and not row.get("isSidechain") and isinstance(usage, dict):
                pre = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                            "cache_creation_input_tokens", "output_tokens")) or None
                if pre:                                # an API error is logged with a usage of zeros: look further back
                    break
    return pre, post if isinstance(post, int) else None


def files_edited(rows: list[dict]) -> list[str]:
    """File paths the session edited or wrote in these rows, first seen first."""
    seen = []
    for row in rows:
        content = (row.get("message") or {}).get("content") if isinstance(row.get("message"), dict) else None
        for block in content if row.get("type") == "assistant" and isinstance(content, list) else []:
            asked = block.get("input") if isinstance(block, dict) and block.get("type") == "tool_use" \
                and block.get("name") in EDITS else None
            path = (asked.get("file_path") or asked.get("notebook_path")) if isinstance(asked, dict) else None
            if isinstance(path, str) and path and path not in seen:
                seen.append(path)
    return seen


def squash(text: str) -> str:
    return " ".join(text.split())


def not_verbatim(summary: str, prompts: list[str], paths: list[str], cwd: Path) -> tuple[list[str], list[str]]:
    """The prompts and file names the summary does not hold word for word (spacing aside). A file counts as
    kept when its path, its path under cwd, or its bare name is in the summary."""
    flat = squash(summary)
    lost_prompts = [p for p in prompts if squash(p) not in flat]

    def named(path: str) -> bool:
        whole = Path(path)
        try:
            inside = whole.resolve().relative_to(cwd.resolve()).as_posix()
        except (ValueError, OSError):
            inside = path
        return any(form and form in summary for form in (path, whole.as_posix(), inside, whole.name))
    return lost_prompts, [p for p in paths if not named(p)]


def note_home() -> Path:
    """Where compaction notes go: never a committed path unless GHM_COMPACT_DIR says so."""
    if os.environ.get("GHM_COMPACT_DIR"):
        return ROOT / os.environ["GHM_COMPACT_DIR"]          # an absolute path stays itself
    hand = os.environ.get("GHM_HANDOFF_DIR")
    if hand:
        folder = Path(os.path.abspath(ROOT / hand))
        if ROOT != folder and ROOT not in folder.parents:
            return folder / "compactions"
    git = run("git", "rev-parse", "--git-dir")
    if git:
        return Path(os.path.abspath(ROOT / git[0])) / "ghm-compactions"
    return ROOT / "scratch" / "compact"


def file_note(event: dict, now: str | None = None) -> tuple[Path, str]:
    """PostCompact: write the compaction's note; give its path and a one-line account."""
    import time
    summary = str(event.get("compact_summary") or "")
    entries = keep_entries(Path(str(event.get("transcript_path") or "")))
    rows, cut = since_boundary(entries, summary)
    strict = marked(entries)
    prompts = [t for t in (typed(e, strict) for e in rows) if t]
    paths = files_edited(rows)
    lost_prompts, lost_files = not_verbatim(kept_part(summary), prompts, paths, Path(str(event.get("cwd") or ROOT)))
    pre, post = boundary_sizes(rows, cut)
    session = str(event.get("session_id") or "session")
    tag = "".join(c for c in session if c.isalnum())[:8] or "session"
    stamp = now or time.strftime("%Y-%m-%d_%H%M%S")
    show = lambda n: "not known" if n is None else f"{n:,}"   # noqa: E731
    kept = (f"{len(prompts) - len(lost_prompts)} of {len(prompts)} typed prompts, "
            f"{len(paths) - len(lost_files)} of {len(paths)} edited files")
    head = [f"compaction {stamp}  session {session}  trigger {event.get('trigger') or 'not known'}",
            f"tokens before {show(pre)}  after {show(post)}  summary {len(kept_part(summary)):,} characters kept of {len(summary):,} written",
            f"kept verbatim: {kept}", "not found verbatim:"]
    head += [f"  prompt: {squash(p)[:SHOWN]}" for p in lost_prompts] + [f"  file: {p}" for p in lost_files]
    head += ["  (nothing)"] * (not lost_prompts and not lost_files)
    home = note_home()
    where = home / f"{stamp}_{tag}_compact.txt"
    for n in range(2, 100):                                 # two compactions in one second keep both
        if not where.exists():
            break
        where = home / f"{stamp}_{tag}_compact-{n}.txt"
    where.parent.mkdir(parents=True, exist_ok=True)
    where.write_text("\n".join(head) + "\n\n--- summary ---\n" + summary + "\n", encoding="utf-8", newline="")
    return where, f"compaction filed: {where} ({kept} kept verbatim)"


def selftest() -> int:
    import tempfile
    global ROOT
    problems = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ROOT = Path(tmp).resolve()
        if facts() != "":
            problems.append("a folder that is not a git repo must give no facts, not fail")
        subprocess.run(["git", "init", "-q"], cwd=ROOT, capture_output=True)
        (ROOT / "half_done.py").write_text("x = 1\n", encoding="utf-8")
        if "half_done.py" not in facts():
            problems.append("an uncommitted file was not named")
        for number in range(FILES + 5):
            (ROOT / f"f{number}.txt").write_text("x", encoding="utf-8")
        if "more: `git status`" not in facts():
            problems.append("a long list was not cut and counted")
        talk = ROOT / "t.jsonl"
        lines = [{"type": "user", "origin": {"kind": "human"}, "message": {"content": [
                     {"type": "text", "text": "<system-reminder>injected</system-reminder>"},
                     {"type": "text", "text": "keep the gate at 8"}]}},
                 {"type": "user", "message": {"content": [{"type": "tool_result", "content": "noise"}]}},
                 {"type": "user", "isMeta": True, "message": {"content": "caveat"}},
                 {"type": "user", "origin": {"kind": "task-notification"}, "message": {"content": "a subagent finished"}},
                 {"type": "assistant", "message": {"content": [{"type": "text", "text": "fine"}]}},
                 {"type": "user", "message": {"content": "unmarked line in a marked transcript"}},
                 {"type": "user", "origin": {"kind": "human"}, "message": {"content": "[Request interrupted by user]"}},
                 {"type": "user", "origin": {"kind": "human"}, "message": "not a dict"},
                 {"type": "user", "origin": {"kind": "human"}, "message": {"content": [{"type": "text", "text": None}]}},
                 {"type": "user", "origin": {"kind": "human"}, "message": {"content": "<div>pasted html</div>\r\nsecond line"}}]
        talk.write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n", encoding="utf-8")
        got = words(talk)
        if got != ["keep the gate at 8", "<div>pasted html</div>\r\nsecond line"]:
            problems.append(f"the owner's words, and only those, were not found: {got}")
        old = ROOT / "old.jsonl"                             # a transcript from before typed turns were marked
        old.write_text(json.dumps({"type": "user", "message": {"content": "old form " + "w" * 5000}}), encoding="utf-8")
        got = words(old)
        if len(got) != 1 or len(got[0].encode()) > ONE + 40:
            problems.append("an unmarked transcript's message was not kept, or not cut")
        event = {"transcript_path": str(talk), "session_id": "abc-1"}
        keep_words(event)
        back = give_back({**event, "source": "compact"})
        if "keep the gate at 8" not in back or "word for word" not in back or "html</div>\r\nsecond" not in back:
            problems.append("the words were not given back exactly after a compaction")
        if give_back({**event, "source": "startup"}) or give_back({"session_id": "other"}):
            problems.append("words were given back to a session that was not compacted")
        ign = subprocess.run(["git", "check-ignore", "scratch/compact/abc-1.txt"], cwd=ROOT, capture_output=True, text=True)
        if not ign.stdout.strip():
            problems.append("the saved words of the owner (a pasted key among them) are not ignored by git")
        keep_words({**event, "transcript_path": str(ROOT / "missing.jsonl")})
        if give_back({**event, "source": "compact"}):
            problems.append("an older compaction's words were given back")
        many = ROOT / "m.jsonl"
        many.write_text("\n".join(json.dumps({"type": "user", "message": {"content": f"msg {i} " + "q" * 900}})
                                  for i in range(40)), encoding="utf-8")
        got = words(many)
        if not got or not got[-1].startswith("msg 39") or sum(len(x.encode()) for x in got) > WORDS + ONE:
            problems.append("the newest messages were not the ones kept, or the budget was blown")
        if words(ROOT / "missing.jsonl") != []:
            problems.append("a missing transcript must give nothing, not fail")
        tool = lambda name, path: {"type": "assistant", "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 900},  # noqa: E731
                                   "content": [{"type": "tool_use", "name": name, "input": {"file_path": path}}]}}
        said = lambda text: {"type": "user", "origin": {"kind": "human"}, "message": {"content": text}}  # noqa: E731
        old_cut = {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": "auto", "preTokens": 5}}
        summary = "The owner said: set the gate to 8. Rule: never push without asking. Edited kept.py."
        rows = [said("before the first compaction"), tool("Edit", str(ROOT / "early.py")), old_cut,
                {"type": "user", "isCompactSummary": True, "message": {"content": "first summary"}},
                said("set the gate to 8"), said("never   push\nwithout asking"), said("a prompt the summary lost"),
                tool("Edit", str(ROOT / "src" / "kept.py")), tool("Write", str(ROOT / "lost.py")), tool("Read", "/x/read.py"),
                {"type": "system", "subtype": "compact_boundary",
                 "compactMetadata": {"trigger": "manual", "preTokens": 34748, "postTokens": 4784}},
                {"type": "user", "isCompactSummary": True, "message": {"content": "Summary:\n" + summary}},
                {"type": "user", "origin": {"kind": "human"}, "message": {"content": "<command-name>/compact</command-name>"}}]
        long_talk = ROOT / "long.jsonl"
        long_talk.write_text("\n".join(json.dumps(x) for x in rows), encoding="utf-8")
        before = {k: os.environ.pop(k, None) for k in ("GHM_COMPACT_DIR", "GHM_HANDOFF_DIR")}
        event = {"session_id": "e0123ca7-aaaa", "transcript_path": str(long_talk), "cwd": str(ROOT),
                 "trigger": "manual", "compact_summary": summary}
        where, line = file_note(event, now="2026-11-27_101500")
        text = where.read_text(encoding="utf-8")
        if where.parent != (ROOT / ".git" / "ghm-compactions") or where.name != "2026-11-27_101500_e0123ca7_compact.txt":
            problems.append(f"the note was not filed in the git folder by default: {where}")
        if "2 of 3 typed prompts, 1 of 2 edited files" not in text or "prompt: a prompt the summary lost" not in text \
                or "file: " + str(ROOT / "lost.py") not in text or "before the first" in text or "early.py" in text:
            problems.append(f"the kept and not-found lists are wrong:\n{text}")
        if "tokens before 34,748  after 4,784" not in text or "trigger manual" not in text or not text.rstrip().endswith(summary):
            problems.append("the sizes, trigger or summary were not filed")
        if file_note(event, now="2026-11-27_101500")[0].name != "2026-11-27_101500_e0123ca7_compact-2.txt":
            problems.append("a second note in the same second overwrote the first")
        long_talk.write_text("\n".join(json.dumps(x) for x in rows[:-3]), encoding="utf-8")   # boundary not written yet
        text = file_note(event, now="2026-11-27_101600")[0].read_text(encoding="utf-8")
        if "tokens before 910  after not known" not in text or "2 of 3 typed prompts" not in text:
            problems.append(f"without its boundary row the compaction's rows or size were not found:\n{text}")
        long_talk.write_text("\n".join(json.dumps(x) for x in rows), encoding="utf-8")   # a second /compact at once
        text = file_note(dict(event, compact_summary="<summary>nothing new</summary>"), now="2026-11-27_101650")[0].read_text(encoding="utf-8")
        if "0 of 0 typed prompts, 0 of 0 edited files" not in text or "tokens before not known  after not known" not in text:
            problems.append(f"a compaction right after another took the earlier one's rows or sizes:\n{text}")
        long_talk.write_text("\n".join(json.dumps(x) for x in rows[:-3]), encoding="utf-8")
        thought = "<analysis>The owner said: a prompt the summary lost</analysis>\n<summary>" + summary + "</summary>"
        text = file_note(dict(event, compact_summary=thought), now="2026-11-27_101660")[0].read_text(encoding="utf-8")
        if "prompt: a prompt the summary lost" not in text or f"summary {len(summary)} characters kept of" not in text:
            problems.append(f"a prompt quoted only in the dropped <analysis> was counted as kept:\n{text}")
        os.environ["GHM_HANDOFF_DIR"] = str(ROOT / "handoffs")      # inside the repo: committed, so not used
        if note_home().name != "ghm-compactions":
            problems.append("a handoff folder inside the repo was used for compaction notes")
        with tempfile.TemporaryDirectory() as vault:
            os.environ["GHM_HANDOFF_DIR"] = vault
            if note_home() != Path(vault).resolve() / "compactions" and note_home() != Path(vault) / "compactions":
                problems.append("a handoff folder outside the repo did not get the notes beside it")
            os.environ["GHM_COMPACT_DIR"] = "notes/c"
            if note_home() != ROOT / "notes" / "c":
                problems.append("GHM_COMPACT_DIR was not obeyed")
        (ROOT / "sized.txt").write_text("z" * 1000, encoding="utf-8")
        sized = ROOT / "sized.jsonl"
        sized.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": str(ROOT / "sized.txt")}}]}}), encoding="utf-8")
        if "about 1250 bytes" not in size_line({"transcript_path": str(sized)}) or size_line({"transcript_path": str(ROOT / "none.jsonl")}):
            problems.append("the size-target line (from compact.budget) is wrong or spoke with no file")
        namey = ROOT / "namey.jsonl"
        namey.write_text("\n".join(json.dumps({"type": "user", "message": {"content": t}}) for t in (
            "rename compact_window in parser.py", "compact_window again, parser.py ok", "once_only_name is unused")), encoding="utf-8")
        listed = kept_names_line({"transcript_path": str(namey)})
        if "compact_window" not in listed or "parser.py" not in listed or "once_only_name" in listed or kept_names_line({}):
            problems.append(f"the keep-list of identifiers (from compact.names) is wrong: {listed!r}")
        old_rule = ROOT / "rule.jsonl"
        old_rule.write_text("\n".join(json.dumps({"type": "user", "message": {"content": t}}) for t in (
            ["we talk\nnever force push to main\nthanks"] + [f"msg {i} " + "q" * 900 for i in range(40)])), encoding="utf-8")
        revent = {"transcript_path": str(old_rule), "session_id": "rule-1"}
        keep_words(revent)
        back = give_back({**revent, "source": "compact"})
        if "never force push to main" not in back or "we talk" in back:
            problems.append("a ruling line from a prompt older than the word window was not given back (from compact.rulings)")
        os.environ.pop("GHM_COMPACT_DIR", None)
        os.environ.pop("GHM_HANDOFF_DIR", None)
        where, _ = file_note({"session_id": "", "compact_summary": ""}, now="2026-11-27_101700")
        if "0 of 0 typed prompts" not in where.read_text(encoding="utf-8"):
            problems.append("an event with no transcript must still file a note, not fail")
        os.environ.update({k: v for k, v in before.items() if v is not None})
    for line in problems:
        print("  " + line, file=sys.stderr)
    print("COMPACT KEEP " + ("FAILED" if problems else "OK"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    try:                                                    # UTF-8 bytes, not the Windows codepage
        event = {} if sys.stdin.isatty() else json.loads(sys.stdin.buffer.read().decode("utf-8", "replace") or "{}")
    except ValueError:
        event = {}
    event = event if isinstance(event, dict) else {}
    try:
        # In a git worktree Claude Code runs the main checkout's hooks and names the worktree only in the event,
        # so the checkout judged is the one that holds the file, or the session's folder: never this file's own.
        # Without this the summary is handed the files another session left unfinished in the main checkout.
        asked = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
        at = Path(os.path.abspath(str(asked.get("file_path") or event.get("cwd") or ROOT)))
        ROOT = next((tree for tree in ((note.parent / note.read_text(encoding="utf-8", errors="replace").strip()).resolve().parent
                                       for note in (ROOT / ".git" / "worktrees").glob("*/gitdir")) if tree == at.resolve() or tree in at.resolve().parents), ROOT)
        if "--after" in sys.argv:
            print(give_back(event))
        elif "--note" in sys.argv:
            print(file_note(event)[1])
        else:
            keep_words(event)
    except Exception:                                       # whatever went wrong, the summary still gets KEEP
        pass
    if "--after" not in sys.argv and "--note" not in sys.argv:
        extra = [line for line in (size_line(event), kept_names_line(event)) if line]
        print(KEEP + ("\n\n" + facts() if facts() else "") + "".join("\n\n" + line for line in extra))
