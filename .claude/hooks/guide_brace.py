"""guide.brace: a prompt that matches a brace is handed its steps, so any model follows a kept route instead of deriving one.

    UserPromptSubmit hook:  python -S -B .claude/hooks/guide_brace.py --hook
    python .claude/hooks/guide_brace.py "the task in words"     the brace that fits, whole (exit 1 when none does)
    python .claude/hooks/guide_brace.py --list                  every brace: its name and its @when words
    python guide_brace.py --selftest

A brace is a small text file, <repo>/.claude/braces/<name>.brace, that a person writes and owns:

    @when bug error fail broken crash fix traceback wrong      the words that call it
    @do reproduce once > read the failing line > one hypothesis > smallest fix > rerun the same command
    @check fix touches only the cause? test output pasted, not described?
    @stop when the same command passes

At each prompt the hook counts how many of a brace's @when words are in the prompt (whole words, any case). The brace
with the most, and at least 2, is given: its @do, @check and @stop lines, under 900 bytes, with "follow unless the
task says otherwise". A prompt of four words or fewer that says a brace's own name ("fix bug", "review changes") also
calls it. Equal scores: the first name in a-z order. Silent on every other prompt, and where there is no braces
folder. A brace that cannot be read is passed over, and one with no @do, @check or @stop line says nothing. A step
line that would pass 900 bytes is left off whole, with those after it.

The same text goes to whichever model reads the prompt: nothing here names a model. The hook speaks only to the
session whose prompt it is; a subagent or a headless run gets the same route only when it is told to run the command
line form. It is the hook form of brain's
fractal-memory `fz.py brace` and prompt_brace.py (the match rule is theirs), without the packs.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)] + [str(p) for p in HERE.parents if p.name == "kits"][:1]
import hookkit as kit  # noqa: E402

LIMIT = 900          # bytes into context, at most
NEED = 2             # @when words a prompt must hold
GIVEN = ("@do", "@check", "@stop")


def braces(top: Path) -> list[tuple[str, set, str]]:
    """(name, its @when words, its text) for each readable brace of this repo, a-z."""
    out = []
    for f in sorted((Path(top) / ".claude" / "braces").glob("*.brace")):
        try:
            text = f.read_text(encoding="utf-8-sig")          # Notepad's mark before line 1 is not part of @when
        except (OSError, UnicodeDecodeError):
            continue
        m = re.search(r"^@when (.+)$", text, re.M)
        out.append((f.stem, set(m.group(1).lower().split()) if m else set(), text))
    return out


def named(name: str, words: list) -> bool:
    """The brace's own name, as words in a row; a plural s is let through."""
    parts = name.lower().split("-")
    return any(all(words[i + j] in (p, p + "s") for j, p in enumerate(parts))
               for i in range(len(words) - len(parts) + 1))


def best(top: Path, task: str) -> tuple[int, str, str]:
    """(score, name, text) of the brace that fits the task best; score 0 when none shares a word."""
    words = re.findall(r"[a-z]+", task.lower())
    top_score = (0, "", "")
    for name, when, text in braces(top):
        score = len(set(words) & when) + (NEED if len(words) <= 4 and named(name, words) else 0)
        if score > top_score[0]:
            top_score = (score, name, text)
    return top_score


def said(name: str, text: str) -> str:
    """The brace's step lines under a header, whole lines only, LIMIT bytes at most; "" when it has no step line."""
    out = f"[guide.brace {name}] follow unless the task says otherwise:"
    steps = 0
    for line in text.splitlines():
        if not line.startswith(GIVEN):
            continue
        room = LIMIT - len(out.encode("utf-8")) - 1
        if len(line.encode("utf-8")) > room:
            if steps:
                break                                   # the next line does not fit: stop at the last whole one
            line = line.encode("utf-8")[:room].decode("utf-8", "ignore")   # one line longer than the limit: its start
        out += "\n" + line
        steps += 1
    return out if steps else ""


def reply(ev: dict) -> dict | None:
    score, name, text = best(kit.root(ev), kit.asked(ev))
    words = said(name, text) if score >= NEED else ""
    return kit.context("UserPromptSubmit", words) if words else None


def selftest() -> int:
    top = kit.sandbox()
    folder = top / ".claude" / "braces"
    ev = lambda prompt: {"hook_event_name": "UserPromptSubmit", "cwd": str(top), "prompt": prompt}  # noqa: E731
    text = lambda prompt: ((reply(ev(prompt)) or {}).get("hookSpecificOutput") or {}).get("additionalContext", "")  # noqa: E731
    bad = ["spoke with no braces folder"] * (reply(ev("fix the bug, it fails")) is not None)
    folder.mkdir(parents=True)
    (folder / "fix-bug.brace").write_text("#BRACE 1\n@when bug error fail broken fix\n@do reproduce once > smallest fix\n"
                                          "@check only the cause?\n@stop when it passes\nnotes: not given\n", encoding="utf-8")
    (folder / "review-change.brace").write_text("@when review diff pr\n@do read the diff\n", encoding="utf-8")
    (folder / "long.brace").write_text("@when zebra quagga\n@do " + "é" * 2000 + "\n", encoding="utf-8")
    (folder / "bad.brace").write_bytes(b"@when bug fix error\n@do \xff\xfe\n")
    (folder / "empty.brace").write_text("no when line\n", encoding="utf-8")
    got = text("Fix the BUG in the parser")
    bad += [f"two @when words did not call it: {got!r}"] * (not got.startswith("[guide.brace fix-bug]"))
    bad += ["@do, @check and @stop were not all given"] * any(k not in got for k in GIVEN)
    bad += ["a line that is no step was given"] * ("notes:" in got or "@when" in got or "#BRACE" in got)
    bad += ["the most words did not win"] * (not text("review the diff of the bug").startswith("[guide.brace review-change]"))
    bad += ["its name in a short prompt did not call it"] * (not text("review changes").startswith("[guide.brace review-change]"))
    bad += ["its name in a long prompt called it"] * bool(text("we may review change requests on some later day"))
    for quiet in ("fix it", "a debugger is a tool", "", "WHere do I paste this????",
                  "consider all the possibilities for githubmaster then execute your favorite",
                  "okay focus a little more on harnessing bracing and enhancing the LLM known as claude, all models"):
        bad += [f"spoke on {quiet!r}"] * bool(text(quiet))
    long = text("a zebra and a quagga")
    bad += [f"over {LIMIT} bytes: {len(long.encode('utf-8'))}"] * (not long or len(long.encode("utf-8")) > LIMIT)
    bad += ["a brace that cannot be read was not passed over"] * (not text("bug fix error").startswith("[guide.brace fix-bug]"))
    bad += ["a brace with no step line spoke"] * bool(text("empty"))
    (folder / "bom.brace").write_bytes("\ufeff@when walrus narwhal\n@do swim\n".encode("utf-8"))
    bad += ["a brace saved with a byte order mark was not read"] * (not text("a walrus and a narwhal").startswith("[guide.brace bom]"))
    (folder / "cut.brace").write_text("@when okapi tapir\n@do " + "a" * 500 + "\n@check " + "b" * 500 + "\n@stop end\n", encoding="utf-8")
    cut = text("an okapi and a tapir")
    bad += [f"a line was cut in half: {cut[-40:]!r}"] * (not cut.endswith("a" * 500) or len(cut.encode("utf-8")) > LIMIT)
    bad += ["best() gave a brace for words no brace holds"] * (best(top, "paint the fence")[0] != 0)
    import subprocess
    two = kit.sandbox()
    (two / ".claude" / "braces").mkdir(parents=True)
    for name in ("zzz", "aaa"):
        (two / ".claude" / "braces" / f"{name}.brace").write_text("@when apple pear\n@do eat\n", encoding="utf-8")
    bad += ["equal scores did not go to the first name a-z"] * (best(two, "apple pear")[1] != "aaa")
    head = len("[guide.brace fit] follow unless the task says otherwise:".encode()) + 1 + len("@do x".encode())
    tight = "@check " + "b" * (LIMIT - head - 1 - len("@check "))
    exact = said("fit", f"@do x\n{tight}\n@stop y")
    bad += [f"a line that fills the limit to the byte was dropped or the next one let in: {len(exact.encode())}"] * (
        len(exact.encode()) != LIMIT or not exact.endswith("b") or "@stop" in exact)
    (two / ".claude" / "braces" / "aaa.brace").write_text("@when apple pear\n@do eat\n", encoding="utf-8")
    me = [sys.executable, "-S", "-B", str(Path(__file__).resolve())]
    run = lambda *w: subprocess.run([*me, *w], cwd=two, capture_output=True, text=True, timeout=60)  # noqa: E731
    listed, found, none = run("--list"), run("apple", "pear", "tree"), run("paint", "the", "fence")
    bad += [f"--list: {listed.returncode} {listed.stdout!r}"] * (listed.returncode != 0 or listed.stdout.splitlines() != ["aaa: apple pear", "zzz: apple pear"])
    bad += [f"a fitting task: {found.returncode} {found.stdout!r}"] * (found.returncode != 0 or not found.stdout.startswith("# aaa.brace (score 2)\n@when apple pear"))
    bad += [f"no fitting brace: {none.returncode} {none.stdout!r}"] * (none.returncode != 1 or not none.stdout.startswith("NO BRACE: think it through"))
    (two / ".claude" / "braces" / "foo-bar.brace").write_text("@when zzz yyy\n@do go\n", encoding="utf-8")
    bad += [f"a brace's name in a 4-word prompt gave {best(two, 'do foo bars now')[:2]}"] * (best(two, "do foo bars now")[:2] != (NEED, "foo-bar"))
    bad += ["a brace's name in a 5-word prompt was taken"] * (best(two, "please do foo bar now")[0] != 0)
    bad += ["a brace name with its words apart was taken"] * (best(two, "bar foo")[0] != 0)
    long = said("fit", "@do " + "é" * 600 + "\n@check next")
    bad += [f"a line longer than the limit was not cut whole-character and alone: {len(long.encode())}"] * (
        len(long.encode()) > LIMIT or "@check" in long or "\ufffd" in long or not long.splitlines()[1].startswith("@do é"))
    bad += ["a brace with no step line spoke"] * (said("fit", "@when a b\nnothing else") != "")
    return kit.report("guide.brace", bad)


def main(args: list) -> int:
    if args[:1] == ["--selftest"]:
        return selftest()
    top = kit.root({})
    if args[:1] == ["--list"]:
        for name, when, _ in braces(top):
            print(f"{name}: {' '.join(sorted(when))}")
        return 0
    score, name, text = best(top, " ".join(args))
    if score < NEED:
        print("NO BRACE: think it through, then write one in .claude/braces/ if the task comes back.")
        return 1
    print(f"# {name}.brace (score {score})\n{text.rstrip()}")
    return 0


if __name__ == "__main__":
    if not sys.argv[1:] and sys.stdin.isatty():         # run by hand with nothing: say how, do not wait on stdin
        sys.exit(__doc__)
    if sys.argv[1:2] == ["--hook"] or not sys.argv[1:]:
        kit.run(reply)
    else:
        sys.exit(main(sys.argv[1:]))
