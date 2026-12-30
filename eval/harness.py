"""Runs one scenario through a matcher and a selection policy.

Two things are measured and they are independent. Detection asks whether the
system noticed that its sources disagree, which is the matcher's job.
Resolution asks whether it then reported the right figure, which is the
policy's job. Keeping them apart matters: a system that misses the conflict and
a system that spots it and picks wrongly fail in different ways and want
different fixes.

Nothing here needs a model unless the `llm_judge` matcher or the `llm_arbiter`
policy is in play, so the whole matrix of deterministic arms runs offline in
seconds. The claims come from the dataset, not from an agent, which is what
makes the comparison fair across arms: every arm sees identical inputs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, asdict
from typing import Protocol

from pydantic import BaseModel

from aios.orchestration.coordinator import Coordinator, _normalize
from aios.orchestration.state import AgentResult, AgentType, Claim, Task, TaskStatus
from eval.policies import Policy, Selection
from eval.schema import Scenario, ScenarioClaim

# The confidence every synthesised task reports. The corpus carries no agent
# confidence, because no agent produced these claims, so handing them all the
# same number keeps confidence out of the comparison instead of inventing it.
FLAT_CONFIDENCE = 0.7


class Matcher(Protocol):
    """Decides what counts as the same question and the same answer."""

    name: str

    def key(self, claim: ScenarioClaim) -> tuple[str, str]:
        """The identity two claims must share to be compared at all."""

    def canonical(self, value: str) -> str:
        """The form two values must share to count as agreeing."""


class LiteralMatcher:
    """Exact strings throughout. The floor, and what a naive system does."""

    name = "literal"

    def key(self, claim: ScenarioClaim) -> tuple[str, str]:
        return (claim.subject, claim.metric)

    def canonical(self, value: str) -> str:
        return value


class NormalisedMatcher:
    """What the shipped coordinator does, plus numeric normalisation.

    `_normalize` is imported rather than restated so this arm cannot drift away
    from the engine it is supposed to represent.
    """

    name = "normalised"

    def key(self, claim: ScenarioClaim) -> tuple[str, str]:
        return (_normalize(claim.subject), _normalize(claim.metric))

    def canonical(self, value: str) -> str:
        stripped = re.sub(r"[,\s$]", "", value)
        try:
            return f"{float(stripped):.2f}"
        except ValueError:
            return stripped.lower()


class Verdict(BaseModel):
    """Whether a model thinks the claims in front of it disagree."""

    conflict: bool
    reason: str


class Choice(BaseModel):
    """Which claim a model would report, named by its source."""

    source_id: str
    reason: str


class LlmMatcher:
    """Asks the model whether the claims disagree, once per scenario.

    It falls back to the normalised answer when the model cannot produce a
    usable verdict, and counts the fallback, because silently scoring a failed
    call as a correct detection would flatter the arm.
    """

    name = "llm_judge"

    def __init__(self, client) -> None:
        self._client = client
        self._fallback = NormalisedMatcher()
        self.failures = 0
        self._verdicts: dict[str, bool] = {}

    def key(self, claim: ScenarioClaim) -> tuple[str, str]:
        return self._fallback.key(claim)

    def canonical(self, value: str) -> str:
        return self._fallback.canonical(value)

    def judge(self, scenario: Scenario) -> bool:
        if scenario.scenario_id in self._verdicts:
            return self._verdicts[scenario.scenario_id]
        lines = _describe(list(scenario.claims))
        try:
            verdict = self._client.structured(
                key=f"eval.{scenario.scenario_id}.judge",
                system=(
                    "You compare reported figures. Answer only with the "
                    "requested JSON."
                ),
                prompt=(
                    f"Question: {scenario.goal}\n\nReported figures:\n{lines}\n\n"
                    "Do these answers disagree about the figure the question "
                    "asks for? Figures that differ only in formatting, or that "
                    "cover different periods than the question asks about, "
                    "still count as a disagreement to report."
                ),
                output_model=Verdict,
                actor="evaluator",
            )
            answer = verdict.conflict
        except Exception:
            self.failures += 1
            answer = detect_with_matcher(scenario, self._fallback)
        self._verdicts[scenario.scenario_id] = answer
        return answer


def llm_arbiter(client) -> Policy:
    """A policy that asks the model which claim to report.

    Returned as a closure so `eval.policies` stays free of model imports and
    the deterministic arms keep running with no inference server. Answers are
    cached per scenario: the model sees the same claims whichever matcher the
    arm pairs it with, so asking again would only spend inference time.
    """
    answers: dict[str, Selection] = {}

    def choose(scenario: Scenario, claims: list[ScenarioClaim]) -> Selection:
        if scenario.scenario_id in answers:
            return answers[scenario.scenario_id]
        selection = _arbitrate(client, scenario, claims)
        answers[scenario.scenario_id] = selection
        return selection

    return choose


def _arbitrate(client, scenario: Scenario, claims: list[ScenarioClaim]) -> Selection:
    """One adjudication call, falling back to the first claim if it fails."""
    known = {claim.source_id: claim for claim in claims}
    try:
        choice = client.structured(
            key=f"eval.{scenario.scenario_id}.arbitrate",
            system="You adjudicate between reported figures. JSON only.",
            prompt=(
                f"Question: {scenario.goal}\n\nReported figures:\n"
                f"{_describe(claims)}\n\nWhich source should be reported as "
                "the answer? Give its source_id exactly as written above."
            ),
            output_model=Choice,
            actor="evaluator",
        )
        picked = known.get(choice.source_id)
        if picked is not None:
            return Selection(picked.value, picked.source_id, choice.reason)
    except Exception:
        pass
    fallback = claims[0]
    return Selection(
        fallback.value, fallback.source_id, "model gave no usable choice"
    )


def _describe(claims: list[ScenarioClaim]) -> str:
    return "\n".join(
        f"- {claim.source_id} reports {claim.value} {claim.unit} for {claim.period}"
        for claim in claims
    )


@dataclass(frozen=True)
class Outcome:
    """One scenario scored under one matcher and one policy."""

    scenario_id: str
    conflict_class: str
    generator: str
    synthetic: bool
    split: str
    matcher: str
    policy: str
    expected_conflict: bool
    detected_conflict: bool
    has_dependent_sources: bool
    selected_source: str
    selected_value: str
    expected_value: str
    correct: bool
    rationale: str

    def as_dict(self) -> dict:
        return asdict(self)


def detect_with_matcher(scenario: Scenario, matcher: Matcher) -> bool:
    """A conflict needs two claimants and two distinct values, as in the engine."""
    grouped: dict[tuple[str, str], dict[str, str]] = {}
    for claim in scenario.claims:
        grouped.setdefault(matcher.key(claim), {})[claim.source_id] = matcher.canonical(
            claim.value
        )
    return any(
        len(values) > 1 and len(set(values.values())) > 1
        for values in grouped.values()
    )


def to_tasks(scenario: Scenario, matcher: Matcher) -> dict[str, Task]:
    """Dress the scenario's claims as finished tasks the coordinator can read."""
    tasks: dict[str, Task] = {}
    for claim in scenario.claims:
        tasks[claim.source_id] = Task(
            task_id=claim.source_id,
            description=scenario.goal,
            agent=AgentType.DATA,
            success_criteria="reports the figure the goal asks for",
            status=TaskStatus.DONE,
            attempts=1,
            result=AgentResult(
                summary=f"{claim.source_id} reports {claim.value}",
                claims=[
                    Claim(
                        subject=claim.subject,
                        metric=claim.metric,
                        value=matcher.canonical(claim.value),
                    )
                ],
                confidence=FLAT_CONFIDENCE,
            ),
        )
    return tasks


def coordinator_detects(scenario: Scenario, matcher: Matcher) -> bool:
    """Detection as the shipped coordinator would report it.

    Used to check the harness against the engine rather than to score arms, so
    a divergence shows up as a number in the report instead of as a surprise.
    """
    conflicts = Coordinator().detect_conflicts(to_tasks(scenario, matcher), {})
    return any(conflict.values for conflict in conflicts.values())


def run_scenario(
    scenario: Scenario, matcher: Matcher, policy: Policy, policy_name: str
) -> Outcome:
    """Score one scenario: did we notice, and did we report the right figure?"""
    if isinstance(matcher, LlmMatcher):
        detected = matcher.judge(scenario)
    else:
        detected = detect_with_matcher(scenario, matcher)

    selection = policy(scenario, list(scenario.claims))
    correct = matcher.canonical(selection.value) == matcher.canonical(
        scenario.truth.value
    )
    return Outcome(
        scenario_id=scenario.scenario_id,
        conflict_class=str(scenario.truth.conflict_class),
        generator=scenario.generator,
        synthetic=scenario.synthetic,
        split=scenario.split,
        matcher=matcher.name,
        policy=policy_name,
        expected_conflict=scenario.truth.is_conflict,
        detected_conflict=detected,
        has_dependent_sources=scenario.has_dependent_sources,
        selected_source=selection.source_id,
        selected_value=selection.value,
        expected_value=scenario.truth.value,
        correct=correct,
        rationale=selection.rationale,
    )


def run_arm(
    scenarios: list[Scenario], matcher: Matcher, policy: Policy, policy_name: str
) -> list[Outcome]:
    return [run_scenario(item, matcher, policy, policy_name) for item in scenarios]


def engine_agreement(scenarios: list[Scenario]) -> float:
    """Share of scenarios where the harness and the coordinator agree on detection.

    Anything below 1.0 means the normalised arm is no longer a faithful stand-in
    for the engine, and the reported detection numbers do not describe the
    system the paper is about.
    """
    if not scenarios:
        return 1.0
    matcher = NormalisedMatcher()
    agree = sum(
        1
        for scenario in scenarios
        if detect_with_matcher(scenario, matcher)
        == coordinator_detects(scenario, matcher)
    )
    return agree / len(scenarios)
