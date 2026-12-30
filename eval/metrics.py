"""Scores a run's outcomes and renders the tables the paper reports.

Three questions, three tables. Did the system notice the disagreement, and
does that depend on how claims are matched? Having noticed, did it report the
right figure, and does that depend on the selection policy and the kind of
conflict? And does discounting sources that copy from one another change the
answer?

Every table is reported per conflict class rather than in aggregate. A single
accuracy number hides the finding: policies do not win or lose overall, they
win on some classes and lose on others, which is the result worth printing.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Sequence

from eval.harness import Outcome
from eval.schema import RESOLVABLE_WITHOUT_REQUERY

# Two classes are not failures to notice. A difference of formatting, or of
# what a figure is called, should be reconciled where it stands rather than
# escalated, so counting them as missed detections punishes the right answer.
SILENT = {str(item) for item in RESOLVABLE_WITHOUT_REQUERY}


@dataclass(frozen=True)
class DetectionScore:
    """How well disagreements were spotted, and how often ones were imagined."""

    true_positive: int
    false_positive: int
    false_negative: int
    true_negative: int

    @property
    def total(self) -> int:
        return (
            self.true_positive
            + self.false_positive
            + self.false_negative
            + self.true_negative
        )

    @property
    def precision(self) -> float:
        flagged = self.true_positive + self.false_positive
        return self.true_positive / flagged if flagged else 0.0

    @property
    def recall(self) -> float:
        actual = self.true_positive + self.false_negative
        return self.true_positive / actual if actual else 0.0

    @property
    def f1(self) -> float:
        total = self.precision + self.recall
        return 2 * self.precision * self.recall / total if total else 0.0

    @property
    def false_alarm_rate(self) -> float:
        """Share of agreeing scenarios wrongly flagged: the cost of noticing."""
        quiet = self.false_positive + self.true_negative
        return self.false_positive / quiet if quiet else 0.0


@dataclass(frozen=True)
class ResolutionScore:
    """How often the reported figure was the right one."""

    count: int
    correct: int

    @property
    def accuracy(self) -> float:
        return self.correct / self.count if self.count else 0.0


def detection(outcomes: Iterable[Outcome]) -> DetectionScore:
    counts = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    for outcome in outcomes:
        if outcome.expected_conflict and outcome.detected_conflict:
            counts["tp"] += 1
        elif outcome.expected_conflict:
            counts["fn"] += 1
        elif outcome.detected_conflict:
            counts["fp"] += 1
        else:
            counts["tn"] += 1
    return DetectionScore(counts["tp"], counts["fp"], counts["fn"], counts["tn"])


def resolution(outcomes: Iterable[Outcome]) -> ResolutionScore:
    items = list(outcomes)
    return ResolutionScore(len(items), sum(1 for item in items if item.correct))


def _group(outcomes: Iterable[Outcome], attribute: str) -> dict[str, list[Outcome]]:
    grouped: dict[str, list[Outcome]] = defaultdict(list)
    for outcome in outcomes:
        grouped[str(getattr(outcome, attribute))].append(outcome)
    return dict(grouped)


def _cell(score: ResolutionScore) -> str:
    if not score.count:
        return "-"
    return f"{score.accuracy:.2f} ({score.correct}/{score.count})"


def escalation_worthy(outcomes: Iterable[Outcome]) -> list[Outcome]:
    """Scenarios where flagging is the right call, plus the agreeing controls."""
    return [item for item in outcomes if item.conflict_class not in SILENT]


def detection_table(outcomes: Sequence[Outcome]) -> str:
    """Per matcher: did it notice, and how often did it cry wolf (RQ2, A10)."""
    lines = [
        "| Matcher | Recall | Precision | F1 | False alarms on controls | n |",
        "|---|---|---|---|---|---|",
    ]
    grouped = _group(escalation_worthy(outcomes), "matcher")
    for matcher, group in sorted(grouped.items()):
        score = detection(group)
        lines.append(
            f"| `{matcher}` | {score.recall:.2f} | {score.precision:.2f} | "
            f"{score.f1:.2f} | {score.false_alarm_rate:.2f} | {score.total} |"
        )
    return "\n".join(lines)


def detection_by_class_table(outcomes: Sequence[Outcome]) -> str:
    """Which kinds of disagreement go unnoticed, per matcher."""
    matchers = sorted({outcome.matcher for outcome in outcomes})
    classes = sorted(
        {outcome.conflict_class for outcome in outcomes if outcome.expected_conflict}
    )
    lines = ["| Conflict class | " + " | ".join(f"`{m}`" for m in matchers) + " |"]
    lines.append("|---" * (len(matchers) + 1) + "|")
    for name in classes:
        cells = []
        for matcher in matchers:
            group = [
                outcome
                for outcome in outcomes
                if outcome.conflict_class == name
                and outcome.matcher == matcher
                and outcome.expected_conflict
            ]
            score = detection(group)
            cells.append(f"{score.recall:.2f} ({score.true_positive}/{len(group)})")
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def silent_reconciliation_table(outcomes: Sequence[Outcome], matcher: str) -> str:
    """The two classes a good system settles without bothering anyone.

    Reconciled means the difference was absorbed and the right figure still
    came out. Escalated means it was reported as a disagreement, which is
    work for a reviewer that did not need doing. Wrong means neither.
    """
    chosen = [
        item
        for item in outcomes
        if item.matcher == matcher and item.conflict_class in SILENT
    ]
    lines = [
        "| Class | Reconciled | Escalated | Wrong figure | n |",
        "|---|---|---|---|---|",
    ]
    for name in sorted({item.conflict_class for item in chosen}):
        group = [item for item in chosen if item.conflict_class == name]
        reconciled = sum(1 for i in group if i.correct and not i.detected_conflict)
        escalated = sum(1 for i in group if i.detected_conflict)
        wrong = sum(1 for i in group if not i.correct)
        size = len(group)
        lines.append(
            f"| {name} | {reconciled / size:.2f} | {escalated / size:.2f} | "
            f"{wrong / size:.2f} | {size} |"
        )
    return "\n".join(lines) if len(lines) > 2 else "No scenarios in these classes."


def policy_by_class_table(outcomes: Sequence[Outcome], matcher: str) -> str:
    """RQ3b: which policy resolves which class correctly, not which wins overall."""
    chosen = [outcome for outcome in outcomes if outcome.matcher == matcher]
    policies = sorted({outcome.policy for outcome in chosen})
    classes = sorted({outcome.conflict_class for outcome in chosen})
    lines = ["| Policy | " + " | ".join(classes) + " | overall |"]
    lines.append("|---" * (len(classes) + 2) + "|")
    for policy in policies:
        cells = []
        for name in classes:
            cells.append(
                _cell(
                    resolution(
                        outcome
                        for outcome in chosen
                        if outcome.policy == policy and outcome.conflict_class == name
                    )
                )
            )
        overall = resolution(o for o in chosen if o.policy == policy)
        lines.append(
            f"| `{policy}` | " + " | ".join(cells) + f" | {_cell(overall)} |"
        )
    return "\n".join(lines)


def dependence_table(outcomes: Sequence[Outcome], matcher: str) -> str:
    """H7 and A12: what counting a copied source as evidence costs.

    The right-hand column is the control. Where no source was copied from
    another, the two policies are the same rule and must score the same; a
    difference there would mean the comparison is measuring something else.
    """
    chosen = [outcome for outcome in outcomes if outcome.matcher == matcher]
    policies = sorted({outcome.policy for outcome in chosen})
    lines = [
        "| Policy | Dependent sources present | All sources independent |",
        "|---|---|---|",
    ]
    for policy in policies:
        dependent = resolution(
            o for o in chosen if o.policy == policy and o.has_dependent_sources
        )
        independent = resolution(
            o for o in chosen if o.policy == policy and not o.has_dependent_sources
        )
        lines.append(f"| `{policy}` | {_cell(dependent)} | {_cell(independent)} |")
    return "\n".join(lines)


def summary(outcomes: Sequence[Outcome]) -> dict:
    """Machine-readable scores, for the analysis scripts and the appendix."""
    per_matcher = {}
    for matcher, group in _group(outcomes, "matcher").items():
        score = detection(group)
        per_matcher[matcher] = {
            "recall": score.recall,
            "precision": score.precision,
            "f1": score.f1,
            "false_alarm_rate": score.false_alarm_rate,
            "n": score.total,
        }
    per_arm: dict[str, dict] = {}
    for outcome in outcomes:
        arm = per_arm.setdefault(f"{outcome.matcher}/{outcome.policy}", {})
        bucket = arm.setdefault(outcome.conflict_class, {"n": 0, "correct": 0})
        bucket["n"] += 1
        bucket["correct"] += int(outcome.correct)
    return {"detection": per_matcher, "resolution": per_arm}


def render(
    outcomes: Sequence[Outcome],
    *,
    scenario_counts: dict[str, int],
    population: dict[str, int],
    sampling: str,
    agreement: float,
    notes: Sequence[str] = (),
) -> str:
    """The whole report, as markdown a draft can absorb unchanged."""
    reference = "normalised" if any(o.matcher == "normalised" for o in outcomes) else (
        sorted({o.matcher for o in outcomes})[0] if outcomes else ""
    )
    parts = [
        "# Evaluation results",
        "",
        "## Scenarios",
        "",
        "| Conflict class | In this run | In the population |",
        "|---|---|---|",
    ]
    for name in sorted(set(scenario_counts) | set(population)):
        parts.append(
            f"| {name} | {scenario_counts.get(name, 0)} | {population.get(name, 0)} |"
        )
    parts += [
        "",
        f"Sampling: {sampling}.",
        "",
        f"Harness and coordinator agree on detection for {agreement:.1%} of "
        "scenarios on the normalised arm.",
        "",
        "## Detection (RQ2, A10)",
        "",
        "Formatting and paraphrase differences are left out of these totals: "
        "settling them in place is the right answer, so counting them as missed "
        "would reward escalating them. They are reported on their own below.",
        "",
        detection_table(outcomes),
        "",
        "### Detection by conflict class",
        "",
        detection_by_class_table(outcomes),
        "",
        f"### Differences that should not be escalated, `{reference}` matcher",
        "",
        silent_reconciliation_table(outcomes, reference),
        "",
        f"## Resolution by policy and class, `{reference}` matcher (RQ3b, A9)",
        "",
        policy_by_class_table(outcomes, reference),
        "",
        f"## Source dependence, `{reference}` matcher (H7, A12)",
        "",
        dependence_table(outcomes, reference),
    ]
    if notes:
        parts += ["", "## Notes", ""] + [f"- {note}" for note in notes]
    return "\n".join(parts) + "\n"
