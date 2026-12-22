"""R4 — frequency gate (priority 4).

Caps the number of recommendations shown to a user per 24h window.
Counter lives in Redis under ``rec_count:{user_id}``; the window opens with
the first show (``SET 0 NX EX``) and is not extended by later ones.
``evaluate`` only reads it (a cheap pre-filter); ``claim`` takes a slot
with ``INCR`` once the whole chain has passed (B28) — a candidate that R5/R6
reject does not use up the cap, and concurrent requests cannot both take
the last slot (the old GET → SETEX lost increments).
"""
from __future__ import annotations

from app.bre.models import RuleContext, RuleResult

RULE_NAME = "R4_frequency_gate"
DEFAULT_LIMIT = 5
COUNTER_TTL = 24 * 3600


def _key(user_id: str) -> str:
    return f"rec_count:{user_id}"


async def evaluate(ctx: RuleContext) -> RuleResult:
    if ctx.redis is None:
        return RuleResult.skip(RULE_NAME, reason="redis missing")

    limit = DEFAULT_LIMIT
    if ctx.settings is not None:
        limit = int(getattr(ctx.settings, "frequency_gate_per_24h", DEFAULT_LIMIT))

    key = _key(ctx.user_id)
    raw = await ctx.redis.get(key)
    count = int(raw) if raw is not None else 0
    if count >= limit:
        return RuleResult.reject(
            RULE_NAME,
            reason=f"reached {limit} recommendations in last 24h",
            count=count,
            limit=limit,
        )
    return RuleResult.passed_(RULE_NAME, count=count + 1, limit=limit)


async def claim(ctx: RuleContext, result: RuleResult) -> bool:
    """Take a slot of the window; ``False`` — the cap was reached meanwhile.

    An over-limit ``INCR`` is not undone: the counter is at or above the cap
    either way, and a DECR racing the window's expiry could leave a key with
    no TTL."""
    assert ctx.redis is not None        # PASS в evaluate бывает только с Redis
    key = _key(ctx.user_id)
    await ctx.redis.set(key, "0", ex=COUNTER_TTL, nx=True)
    return int(await ctx.redis.incr(key)) <= int(result.metadata["limit"])
