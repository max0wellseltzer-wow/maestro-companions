"""Ask Max before a model switch that throws away a warm prompt cache.

    PreModelSwitch hook:  python -S -B .claude/hooks/cache_keep.py
    python cache_keep.py --selftest

Switching model in the middle of a session makes the next request re-send the whole conversation
uncached. Claude Code tells this hook how much that is (`context_tokens`, `prompt_cache_warm`,
`estimated_cache_write_usd`). When the cache is warm and the conversation is over FLOOR tokens, the hook
answers "ask" with those numbers, so `/model` shows Max a confirmation that says what the switch costs.
A cold cache or a small conversation passes in silence. It never refuses by itself; but where nobody can
be asked (`-p` runs, /config, a set_model request) Claude Code treats "ask" as a refusal, which is the
intent: an unattended session does not switch model mid-run. Standard library only.
"""
from __future__ import annotations

import json
import sys

FLOOR = 20000


def reply(told: dict) -> dict | None:
    tokens = told.get("context_tokens")
    if told.get("hook_event_name") != "PreModelSwitch" or told.get("prompt_cache_warm") is not True:
        return None
    if not isinstance(tokens, (int, float)) or tokens < FLOOR:
        return None
    cost = told.get("estimated_cache_write_usd")
    price = f", about ${cost:.2f}" if isinstance(cost, (int, float)) else ""
    reason = (f"cache.keep: this conversation is {int(tokens):,} tokens and its prompt cache is warm. Switching "
              f"{told.get('from_model', '?')} -> {told.get('to_model', '?')} re-sends all of it uncached{price}. "
              f"Cheaper: finish the task, /clear, then switch; or hand the other model's part to a subagent.")
    return {"hookSpecificOutput": {"hookEventName": "PreModelSwitch", "permissionDecision": "ask", "permissionDecisionReason": reason}}


def selftest() -> int:
    base = {"hook_event_name": "PreModelSwitch", "from_model": "claude-sonnet-5", "to_model": "claude-opus-5",
            "context_tokens": 182340, "prompt_cache_warm": True, "estimated_cache_write_usd": 1.1396}
    got, bad = reply(base), []
    text = got["hookSpecificOutput"]["permissionDecisionReason"] if got else ""
    bad += ["a warm, large conversation was not asked about"] * (not got or got["hookSpecificOutput"]["permissionDecision"] != "ask")
    bad += ["the numbers are not in the question"] * ("182,340" not in text or "$1.14" not in text or "claude-opus-5" not in text)
    bad += ["a cold cache was asked about"] * (reply({**base, "prompt_cache_warm": False}) is not None)
    bad += ["a small conversation was asked about"] * (reply({**base, "context_tokens": 5000}) is not None)
    bad += ["another event was answered"] * (reply({**base, "hook_event_name": "PreToolUse"}) is not None)
    bad += ["a missing price broke the question"] * (not reply({k: v for k, v in base.items() if k != "estimated_cache_write_usd"}))
    bad += ["garbage was answered"] * (reply({"hook_event_name": "PreModelSwitch", "prompt_cache_warm": True, "context_tokens": "many"}) is not None)
    for item in bad:
        print("  " + item)
    print("CACHE KEEP FAILED" if bad else "CACHE KEEP OK")
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--selftest"]:
        sys.exit(selftest())
    try:
        event = json.loads(sys.stdin.read() or "{}")
        event = event if isinstance(event, dict) else {}
        answer = reply(event)
        if answer:
            print(json.dumps(answer))
    except Exception:
        pass
    sys.exit(0)
