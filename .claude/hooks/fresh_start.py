"""Stop hook: tell the owner, once, when a fresh session (with a handoff) may have become cheaper than going on.

The rule is ski rental (rent or buy): every turn re-reads the whole context ("rent"); a fresh session costs one
cache write of its start ("buy"). Keep going while the extra rent paid since the start, above what a fresh
session's context would pay, is below the price of one fresh start; when it reaches it, say so. Never paying
more than twice the best choice in hindsight (the 2-competitive bound), and no threshold to guess.
Replayed on this repo's real transcripts (workshop/.../22-loadout/split.py, 2026-11-25): a 144-turn lead session
-17% at a 5-minute cache, -7% at the 1-hour cache it really used with its helpers counted (a skeptic's
re-pricing, 2026-11-25); short sessions never told (0 of 6). Replayed again on 7 sessions (2026-12-03, workshop/.../
22-race.md): +0% on the one long session, +12% and +16% on two that ended soon after, so the line promises nothing.

Env (settings): GHM_FRESH_HANDOFF tokens a handoff carries (default 3000), GHM_FRESH_REREAD tokens a fresh session
spends getting going again (default 15000). The line is a systemMessage: shown to the owner, not sent to the model
(no tokens). It never blocks and exits 0 on every path.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

CR = 0.1                                    # list price ratio to input: cache read
CW5, CW1H = 1.25, 2.0                       # cache write, 5-minute and 1-hour tiers (lean-long sets the 1-hour one)


def contexts(transcript: Path, tiers: dict | None = None) -> list:
    """Context size of each billed turn, deduped by message id (a streamed message repeats its usage). `tiers`,
    if given, collects the cache-write tokens of each tier, so the price of a fresh start uses the real one."""
    seen, out = set(), []
    with transcript.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"usage"' not in line:
                continue
            try:
                m = json.loads(line)
            except ValueError:
                continue
            msg = m.get("message") or {}
            u, mid = msg.get("usage"), msg.get("id")
            if m.get("type") != "assistant" or not u or mid in seen:
                continue
            seen.add(mid)
            if tiers is not None:
                cc = u.get("cache_creation") or {}
                tiers["1h"] = tiers.get("1h", 0) + cc.get("ephemeral_1h_input_tokens", 0)
                tiers["5m"] = tiers.get("5m", 0) + cc.get("ephemeral_5m_input_tokens", 0)
            out.append(u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0))
    return out


def verdict(ctx: list, handoff: int = 3000, reread: int = 15000, cw: float = CW5):
    """(speak, line). Rent counts from the last big drop (a /compact or a resume that shrank the context): a
    choice not yet replayed on a real transcript with a /compact (none of this repo's has one, 2026-11-25)."""
    if len(ctx) < 2:
        return False, ""
    start = 0
    for i in range(1, len(ctx)):
        if ctx[i] < 0.7 * ctx[i - 1]:
            start = i
    prefix = ctx[0]
    fresh = prefix + handoff + reread
    buy = (cw - CR) * fresh
    rent = sum(CR * max(c - fresh, 0) for c in ctx[start:])
    if rent < buy:
        return False, ""
    return True, (f"FRESH START MAY PAY: context {ctx[-1]:,} tokens; a fresh session with a handoff would start near "
                  f"{fresh:,}. Only with many turns still to come (replays: -7% to +16% cost): ask for a "
                  f"handoff block and paste it into a new session.")


def main(told: dict, env: dict) -> str | None:
    path = Path(str(told.get("transcript_path") or ""))
    if not path.is_file():
        return None
    tiers = {}
    ctx = contexts(path, tiers)
    cw = CW1H if tiers.get("1h", 0) > tiers.get("5m", 0) else CW5
    speak, line = verdict(ctx, int(env.get("GHM_FRESH_HANDOFF") or 3000), int(env.get("GHM_FRESH_REREAD") or 15000), cw)
    if not speak:
        return None
    home = env.get("CLAUDE_PROJECT_DIR") or told.get("cwd") or "."     # the project, not wherever the shell stood
    mark = Path(str(home)) / ".claude" / "fresh-start.said"
    sid = str(told.get("session_id") or path.stem)
    try:
        said = set(mark.read_text(encoding="utf-8").split()) if mark.is_file() else set()
        if sid in said:
            return None
        mark.parent.mkdir(exist_ok=True)
        with mark.open("a", encoding="utf-8") as f:
            f.write(sid + "\n")
    except OSError:                # cannot remember telling: stay silent rather than repeat it every reply
        return None
    return line


if __name__ == "__main__":
    try:
        told = json.load(sys.stdin) if not sys.stdin.isatty() else {}
        told = told if isinstance(told, dict) else {}
        line = main(told, dict(os.environ))
        if line:
            print(json.dumps({"systemMessage": line}))
    except Exception:              # a hook that cannot judge says nothing; it never stops a reply
        pass
    sys.exit(0)
