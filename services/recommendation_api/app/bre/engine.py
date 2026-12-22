"""BRE orchestrator — runs the six rules in priority order with early exit."""
from __future__ import annotations

from typing import Awaitable, Callable

from app.bre.models import RuleContext, RuleOutcome, RuleResult
from app.bre.rules import (
    anti_fatigue,
    budget_reservation,
    category_exclusion,
    channel_applicability,
    frequency_gate,
    min_transaction,
    ml_rate_cap,
)

RuleFn = Callable[[RuleContext], Awaitable[RuleResult]]
ClaimFn = Callable[[RuleContext, RuleResult], Awaitable[bool]]
ReleaseFn = Callable[[RuleContext, RuleResult], Awaitable[None]]


# Priority order from chapter 3.2, table 19 (+R7, фаза 18). Cheap,
# in-memory checks come first; the budget rule stays last. It reads only
# the campaign row from eligible_campaigns (no DB round-trip, no row
# lock — stage C).
# R7 стоит после чистых ctx-проверок (R1/R2) и перед Redis-тяжёлыми
# R3/R4: он читает лишь кэшированный в памяти процесса снапшот лимитов.
DEFAULT_RULES: list[tuple[str, RuleFn]] = [
    ("R1_category_exclusion",   category_exclusion.evaluate),
    ("R2_min_transaction",      min_transaction.evaluate),
    ("R7_ml_rate_cap",          ml_rate_cap.evaluate),
    ("R3_anti_fatigue",         anti_fatigue.evaluate),
    ("R4_frequency_gate",       frequency_gate.evaluate),
    ("R5_channel_applicability", channel_applicability.evaluate),
    ("R6_budget_reservation",   budget_reservation.evaluate),
]

# B28: R3/R4 record a show in Redis (recent_offer:*, rec_count:*), but
# their evaluate() only checks. Once the whole chain has passed, the engine
# claims each one that returned PASS (a SKIP claims nothing) — atomically:
# R3 with SET NX EX, R4 with INCR. A candidate that R5/R6 reject is neither
# hidden for 14 days nor counted against the cap; when a claim fails (a
# concurrent request got there first) the candidate is rejected by that
# rule and the claims already made are released, in reverse order.
_CLAIM: dict[str, ClaimFn] = {
    anti_fatigue.RULE_NAME:   anti_fatigue.claim,
    frequency_gate.RULE_NAME: frequency_gate.claim,
}
_RELEASE: dict[str, ReleaseFn] = {
    anti_fatigue.RULE_NAME: anti_fatigue.release,
    # R4 has no release: it is claimed last, and an over-limit INCR stays.
}


class BusinessRulesEngine:
    """Apply the six rules in order; stop at the first non-PASS verdict.

    The engine returns a list of every rule that ran (so observability
    sees how far evaluation reached) plus a single ``final`` verdict.
    """

    def __init__(self, rules: list[tuple[str, RuleFn]] | None = None) -> None:
        self.rules: list[tuple[str, RuleFn]] = rules or DEFAULT_RULES

    async def evaluate(self, ctx: RuleContext) -> RuleResult:
        last: RuleResult | None = None
        to_claim: list[RuleResult] = []
        for _, rule in self.rules:
            last = await rule(ctx)
            if last.outcome is RuleOutcome.REJECT:
                return last  # nothing claimed yet — nothing to give back
            if last.outcome is RuleOutcome.PASS and last.rule in _CLAIM:
                to_claim.append(last)
            # SKIP rules don't fail the chain — keep going.
        # No REJECT: the candidate passes if it wins every claim.
        claimed: list[RuleResult] = []
        for result in to_claim:
            if not await _CLAIM[result.rule](ctx, result):
                for done in reversed(claimed):
                    release = _RELEASE.get(done.rule)
                    if release is not None:
                        await release(ctx, done)
                return RuleResult.reject(
                    result.rule, reason="claimed concurrently by another request",
                    concurrent=True,
                )
            claimed.append(result)
        # B42: без REJECT кандидат проходит — даже если последнее правило
        # вернуло SKIP (раньше итоговый вердикт был SKIP, и API, который
        # пропускает только PASS, отсекал кандидата вопреки семантике SKIP).
        if last is None:
            return RuleResult.passed_("noop")
        if last.outcome is RuleOutcome.SKIP:
            return RuleResult.passed_(last.rule, skipped=True, reason=last.reason)
        return last

    async def evaluate_verbose(self, ctx: RuleContext) -> list[RuleResult]:
        """Run every rule (no early exit) — used by debug endpoints.

        Writes nothing: only ``evaluate`` applies the R3/R4 marks."""
        results: list[RuleResult] = []
        for _, rule in self.rules:
            results.append(await rule(ctx))
        return results
