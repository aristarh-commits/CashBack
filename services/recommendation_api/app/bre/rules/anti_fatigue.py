"""R3 — anti-fatigue (priority 3).

Suppresses an offer that has already been shown to this user for the
same campaign in the last ``ANTI_FATIGUE_TTL_DAYS`` (default 14).

Implementation: Redis key ``recent_offer:{user_id}:{campaign_id}``
with a TTL.  ``evaluate`` only *checks* the key (a cheap pre-filter);
``claim`` *takes* it with ``SET NX EX`` once the whole chain has passed
(B28): a candidate that R5/R6 reject stays unmarked, and of two concurrent
requests for the same pair only one shows the offer (the other gets
``False`` — no duplicate push). ``release`` gives back a claim this request
made when a later claim (R4) fails.
"""
from __future__ import annotations

from app.bre.models import RuleContext, RuleResult

RULE_NAME = "R3_anti_fatigue"
DEFAULT_TTL_SECONDS = 14 * 24 * 3600


def _key(user_id: str, campaign_id: str) -> str:
    return f"recent_offer:{user_id}:{campaign_id}"


async def evaluate(ctx: RuleContext) -> RuleResult:
    if ctx.redis is None or ctx.campaign_id is None:
        return RuleResult.skip(RULE_NAME, reason="redis or campaign missing")

    ttl = DEFAULT_TTL_SECONDS
    if ctx.settings is not None:
        ttl = int(getattr(ctx.settings, "anti_fatigue_ttl_days", 14)) * 24 * 3600

    key = _key(ctx.user_id, ctx.campaign_id)
    seen = await ctx.redis.get(key)
    if seen:
        return RuleResult.reject(
            RULE_NAME,
            reason=f"already shown within last {ttl // 86400} days",
            key=key,
        )

    return RuleResult.passed_(RULE_NAME, key=key, ttl=ttl)


async def claim(ctx: RuleContext, result: RuleResult) -> bool:
    """Atomically mark the offer as shown; ``False`` — someone else just did."""
    assert ctx.redis is not None        # PASS в evaluate бывает только с Redis
    return bool(await ctx.redis.set(result.metadata["key"], "1",
                                    ex=result.metadata["ttl"], nx=True))


async def release(ctx: RuleContext, result: RuleResult) -> None:
    """Undo this request's own claim (the key was created by its ``SET NX``)."""
    assert ctx.redis is not None
    await ctx.redis.delete(result.metadata["key"])
