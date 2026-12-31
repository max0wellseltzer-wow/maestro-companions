"""budget.tide+hold: the first message after a long break is held once when sending it would pay for a big, expired
conversation again, and the owner is told what a fresh start costs instead.

    UserPromptSubmit hook:  python -S -B .claude/hooks/tide_hold.py --hook
    python tide_hold.py --selftest

The prompt cache lives an hour (five minutes on some set-ups). The first message after that writes the whole
conversation again, before any work is done, at up to 40 times what reading it back would have cost. budget.tide says so
in the context, which is after the money is spent. This speaks before: the message does not leave, no model is asked,
and the owner reads three lines: how long, how much, and the two ways on. The same message sent again goes through.

It holds only when all of this is true: a person typed the message, in a session a person sits at (`claude -p` and
other SDK runs pass); the last reply is older than the cache's life; the conversation holds GHM_TIDE_HOLD tokens or more
(150,000 unset; 0 switches it off); a fresh start costs under half. Once per break. It reads the end of the transcript,
so it needs no other piece. Whatever it cannot read, it lets through.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
if not (HERE / "hookkit.py").is_file() and HERE.parent.name != ".claude":
    sys.path += [str(p) for p in HERE.parents if p.name == "kits"][:1]
import hookkit as kit  # noqa: E402

HOLD, START, TAIL = 150_000, 40_000, 3_000_000       # tokens held; tokens a fresh start is taken to write; bytes read from the end
STATE = "tide-hold.json"
IN = (("fable-5-2", 8), ("mythos-5-2", 8), ("fable", 10), ("mythos", 10), ("opus-5-5", 4), ("opus-5-6", 4), ("opus", 5),
      ("sonnet-4", 3), ("sonnet", 2))                 # list $ per million input tokens (budget.bill's prices.json, 2026-12-24)


def last_paid_turn(path: str) -> dict | None:
    """The newest request of the conversation itself: {at, tokens, life, model, id, door}, or None."""
    try:
        with Path(path).open("rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - TAIL))
            lines = f.read().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if b'"compact_boundary"' in line or b'"isCompactSummary":true' in line:
            return None                                        # shrunk since: what is left is small
        if b'"usage"' not in line or b'"assistant"' not in line:
            continue
        try:
            row = json.loads(line)
            use = row["message"]["usage"]
            size = sum(int(use.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if row.get("type") != "assistant" or row.get("isSidechain") or not size:
                continue
            at = datetime.datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00")).timestamp()
            return {"at": at, "tokens": size, "model": str(row["message"].get("model") or ""), "door": str(row.get("entrypoint") or ""),
                    "id": str(row["message"].get("id") or at), "wrote": use.get("cache_creation") or {}}
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def ago(seconds: float) -> str:
    return f"{seconds / 60:.0f} minutes" if seconds < 5400 else f"{seconds / 3600:.0f} hours" if seconds < 172800 else f"{seconds / 86400:.0f} days"


def reply(ev: dict, now: float | None = None, env: dict | None = None) -> dict | None:
    now, env = time.time() if now is None else now, os.environ if env is None else env
    said = kit.prompt(ev).strip()
    floor = int(env.get("GHM_TIDE_HOLD") or HOLD)
    if ev.get("hook_event_name") != "UserPromptSubmit" or not said or said.startswith("/") or floor <= 0:
        return None
    was = last_paid_turn(str(ev.get("transcript_path") or ""))
    if not was or was["tokens"] < max(floor, 2 * START) or was["door"].startswith("sdk"):
        return None
    five = int(was["wrote"].get("ephemeral_5m_input_tokens") or 0) > int(was["wrote"].get("ephemeral_1h_input_tokens") or 0)
    away = now - was["at"]
    if away <= (300 if five else 3600):
        return None
    top = kit.root(ev)
    held = kit.load(top, STATE)
    if held.get(str(ev.get("session_id"))) == was["id"]:
        return None                                            # told once about this break: they chose to go on
    held.pop(str(ev.get("session_id")), None)
    held[str(ev.get("session_id"))] = was["id"]
    kit.save(top, STATE, dict(list(held.items())[-40:]))
    rate = next((usd for name, usd in IN if name in was["model"]), None)
    cost = lambda n: f"about ${n * rate * (1.25 if five else 2) / 1e6:.2f}" if rate else f"{n:,} tokens"           # noqa: E731
    return kit.block(f"Held once, nothing was sent. You were away {ago(away)}, so Claude's saved copy of this conversation "
                     f"({was['tokens']:,} tokens) has expired.\n"
                     f"- Go on here: send the message again. That costs {cost(was['tokens'])} before any work starts.\n"
                     f"- Start fresh: type /clear, then send it. That costs {cost(START)}. Claude will not remember this conversation, "
                     f"so say what it needs to know.\nYour message, to copy:\n{said}")


def selftest() -> int:
    bad, top = [], kit.sandbox()
    talk = top / "t.jsonl"
    def spoke(tokens=300_000, away=7200.0, prompt="go on with the parser", door="cli", session="s", n=1, extra="", env=None, model="claude-opus-5-6", tier="1h"):
        row = {"type": "assistant", "entrypoint": door, "timestamp": datetime.datetime.fromtimestamp(1.7e9, datetime.timezone.utc).isoformat(),
               "message": {"id": f"m{n}", "model": model, "usage": {"input_tokens": 3, "cache_read_input_tokens": tokens - 3,
                           "cache_creation_input_tokens": 0, "cache_creation": {f"ephemeral_{tier}_input_tokens": 9}}}}
        talk.write_text(json.dumps(row) + "\n" + extra, encoding="utf-8")
        got = reply({"hook_event_name": "UserPromptSubmit", "session_id": session, "cwd": str(top), "transcript_path": str(talk),
                     "prompt": prompt}, 1.7e9 + away, env or {})
        return got["reason"] if got else ""
    first = spoke()
    bad += [f"a big expired conversation was not held: {first}"] * (not re.search(r"2 hours.*300,000 tokens.*\$2\.40.*\$0\.32.*go on with the parser", first, re.S))
    bad += ["the same message was held twice"] * bool(spoke())
    bad += ["the next break was not held"] * (not spoke(n=2))
    for why, more in {"inside the hour": {"away": 3000}, "a small conversation": {"tokens": 90_000}, "a run nobody sits at": {"door": "sdk-cli"},
                      "a command": {"prompt": "/clear"}, "a machine's notice": {"prompt": "<task-notification>done</task-notification>"},
                      "switched off": {"env": {"GHM_TIDE_HOLD": "-1"}},
                      "shrunk since": {"extra": '{"type":"system","subtype":"compact_boundary"}\n'}}.items():
        bad += [f"held though {why}"] * bool(spoke(session=why, **more))
    bad += ["a five-minute cache was not held after ten"] * (not spoke(session="five", away=600, tier="5m"))
    bad += ["an unknown model was given dollars"] * ("$" in spoke(session="new", model="claude-next-9"))
    bad += ["spoke with no transcript"] * bool(reply({"hook_event_name": "UserPromptSubmit", "prompt": "x", "cwd": str(top)}))
    return kit.report("budget.tide+hold", bad)


if __name__ == "__main__":
    sys.exit(selftest()) if sys.argv[1:2] == ["--selftest"] else kit.run(reply)
