"""Selection policies: given claims that disagree, which value do we report?

The draft calls these re-query target policies, because in a live run the
system picks a claimant and asks it again. On a fixed corpus nobody can be
asked again, so the same rules are scored on what they make the system report.
That is the half the ground truth can settle; re-query cost and latency are
measured in the live runs instead.

`independent_majority` is the arm the paper argues for. It differs from
`majority` on exactly one thing: claims from a source that was copied out of
another source do not get a vote of their own. Where no scenario has dependent
sources the two arms are identical by construction, which is the control.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Callable

from eval.schema import Scenario, ScenarioClaim


@dataclass(frozen=True)
class Selection:
    """What a policy decided, and why."""

    value: str
    source_id: str
    rationale: str


Policy = Callable[[Scenario, list[ScenarioClaim]], Selection]

_FAR_PAST = date(1900, 1, 1)


def _as_of(scenario: Scenario, claim: ScenarioClaim) -> date:
    return scenario.source(claim.source_id).as_of or _FAR_PAST


def _tier(scenario: Scenario, claim: ScenarioClaim) -> int:
    return scenario.source(claim.source_id).tier


def _pick(claim: ScenarioClaim, rationale: str) -> Selection:
    return Selection(value=claim.value, source_id=claim.source_id, rationale=rationale)


def first_claim(scenario: Scenario, claims: list[ScenarioClaim]) -> Selection:
    """Baseline B0: whatever answered first stands, and nothing reconciles it."""
    return _pick(claims[0], "first answer kept")


def lexicographic(scenario: Scenario, claims: list[ScenarioClaim]) -> Selection:
    """Deterministic and arbitrary: the floor any real policy must beat."""
    chosen = min(claims, key=lambda claim: claim.source_id)
    return _pick(chosen, "lowest source id")


def highest_tier(scenario: Scenario, claims: list[ScenarioClaim]) -> Selection:
    """Declared source precedence, ties broken by source id."""
    chosen = min(claims, key=lambda claim: (_tier(scenario, claim), claim.source_id))
    return _pick(chosen, "most authoritative declared source")


def newest_as_of(scenario: Scenario, claims: list[ScenarioClaim]) -> Selection:
    """The most recently observed source, ties broken by source id."""
    chosen = min(
        claims,
        key=lambda claim: (-_as_of(scenario, claim).toordinal(), claim.source_id),
    )
    return _pick(chosen, "most recent source")


def majority(scenario: Scenario, claims: list[ScenarioClaim]) -> Selection:
    """Whatever most claims say, counting every claim as one observation."""
    return _vote(scenario, claims, claims, "agreement across claims")


def independent_majority(
    scenario: Scenario, claims: list[ScenarioClaim]
) -> Selection:
    """Whatever most claims say, counting only sources that observed directly.

    A source copied out of another contributes no evidence of its own, so it
    does not vote. When that leaves no majority the tie falls to the most
    recent independent source, which is what settles a stale snapshot without
    asking anyone again.
    """
    independent = [
        claim
        for claim in claims
        if scenario.source(claim.source_id).independent
    ]
    if not independent:
        return _vote(scenario, claims, claims, "no independent source; all claims vote")
    return _vote(scenario, claims, independent, "agreement across independent sources")


def _vote(
    scenario: Scenario,
    claims: list[ScenarioClaim],
    voters: list[ScenarioClaim],
    rationale: str,
) -> Selection:
    counts = Counter(claim.value for claim in voters)
    best = max(counts.values())
    leaders = {value for value, count in counts.items() if count == best}
    contenders = [claim for claim in voters if claim.value in leaders]
    if len(leaders) == 1:
        chosen = min(contenders, key=lambda claim: claim.source_id)
        return _pick(chosen, rationale)
    fallback = newest_as_of(scenario, contenders)
    return Selection(
        value=fallback.value,
        source_id=fallback.source_id,
        rationale=f"{rationale}; tied, broken by most recent source",
    )


POLICIES: dict[str, Policy] = {
    "first_claim": first_claim,
    "lexicographic": lexicographic,
    "highest_tier": highest_tier,
    "newest_as_of": newest_as_of,
    "majority": majority,
    "independent_majority": independent_majority,
}
