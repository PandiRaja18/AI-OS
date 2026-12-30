"""Scenarios built from SEC Financial Statement Data Sets.

The point of this dataset is that nobody authored the disagreements. Every
conflict here is a side effect of how filers report, not of how we wrote the
benchmark, so the ground truth cannot be accused of favouring the system under
test.

A scenario is not "a company filed an amendment". It is *one question, and two
or more reported figures that each claim to answer it*. That framing is what
makes the corpus yield more than a single conflict class, and it matches the
problem the orchestrator actually faces: several agents read the same corpus
and come back with different numbers because they chose different scopes, or
different names for the same concept.

Six generators, five of them natural:

    restatement     an original filing against its amendment
    stale           a figure still in circulation after a later filing moved it
    scope           one quarter against four, inside a single filing
    paraphrase      two XBRL tags for the same concept, inside a single filing
    dependent       a figure echoed twice in one filing, against one other
                    filing that disagrees
    synthetic       unit and formatting differences, which this source cannot
                    supply because it stores parsed numerics

`dependent` is the one that earns its place in the paper. Two tags in the same
filing are not two observations, so their agreement is one observation counted
twice. A system that votes on agreement is wrong on exactly these cases, and a
system that discounts dependent sources is not.

Source: https://www.sec.gov/data-research/sec-markets-data/financial-statement-data-sets
Quarterly archives, 2009Q1 onward. US government work, public domain.
"""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from eval.schema import (
    ConflictClass,
    GroundTruth,
    Scenario,
    ScenarioClaim,
    ScenarioSet,
    SourceKind,
    SourceRef,
    stable_split,
)

DOMAIN = "sec_filings"
AMENDMENT_FORMS = ("10-K/A", "10-Q/A", "20-F/A", "40-F/A")
BASE_OF = {"10-K/A": "10-K", "10-Q/A": "10-Q", "20-F/A": "20-F", "40-F/A": "40-F"}
MEMBERS = ("sub.txt", "num.txt")

# Concepts a reviewer recognises, so a scenario reads as a question about the
# business rather than about a taxonomy.
CONCEPTS: dict[str, str] = {
    "Revenues": "revenue",
    "NetIncomeLoss": "net_income",
    "Assets": "total_assets",
    "Liabilities": "total_liabilities",
    "StockholdersEquity": "stockholders_equity",
    "CashAndCashEquivalentsAtCarryingValue": "cash_and_equivalents",
    "OperatingIncomeLoss": "operating_income",
    "EarningsPerShareBasic": "earnings_per_share_basic",
}

# Tags that answer the same question in different words. The first entry is the
# canonical concept; the rest are what filers use instead.
PARAPHRASE_GROUPS: tuple[tuple[str, ...], ...] = (
    (
        "Revenues",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
        "SalesRevenueServicesNet",
    ),
    (
        "OperatingIncomeLoss",
        "IncomeLossFromContinuingOperations",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
    ),
    (
        "NetIncomeLoss",
        "ProfitLoss",
        "NetIncomeLossAvailableToCommonStockholdersBasic",
    ),
    (
        "CashAndCashEquivalentsAtCarryingValue",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    ),
    (
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ),
)

SYNONYMS: dict[str, str] = {
    tag: group[0] for group in PARAPHRASE_GROUPS for tag in group[1:]
}
ALL_TAGS: set[str] = set(CONCEPTS) | set(SYNONYMS)


class SecQuarter:
    """One quarterly data set, read from the ZIP or from an extracted folder."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.quarter = self.path.stem.lower()
        self._cache: dict[str, list[dict[str, str]]] = {}

    def _rows(self, member: str) -> list[dict[str, str]]:
        if member in self._cache:
            return self._cache[member]
        raw = self._read(member)
        rows = list(csv.DictReader(io.StringIO(raw), delimiter="\t"))
        self._cache[member] = rows
        return rows

    def _read(self, member: str) -> str:
        """Return one member's text, whether or not the archive was unpacked."""
        if self.path.is_dir():
            for candidate in self.path.rglob("*"):
                if candidate.is_file() and candidate.name.lower() == member:
                    return candidate.read_text(encoding="utf-8", errors="replace")
            raise FileNotFoundError(f"{member} missing from {self.path}")
        with zipfile.ZipFile(self.path) as bundle:
            names = {name.lower(): name for name in bundle.namelist()}
            if member not in names:
                raise FileNotFoundError(f"{member} missing from {self.path.name}")
            return bundle.read(names[member]).decode("utf-8", errors="replace")

    def submissions(self) -> dict[str, dict[str, str]]:
        """Filings in this quarter, keyed by accession number."""
        return {row["adsh"]: row for row in self._rows("sub.txt")}

    def numbers(
        self, wanted: set[str] | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Reported figures, keyed by accession number.

        Co-registrant rows repeat the parent's figure under a subsidiary, so
        they are dropped: they are the same observation, not a second source.
        """
        facts: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self._rows("num.txt"):
            if wanted is not None and row["tag"] not in wanted:
                continue
            if row.get("coreg"):
                continue
            value = _number(row.get("value"))
            if value is None:
                continue
            facts[row["adsh"]].append(
                {
                    "tag": row["tag"],
                    "ddate": row["ddate"],
                    "qtrs": row.get("qtrs", ""),
                    "uom": row.get("uom", ""),
                    "value": value,
                }
            )
        return facts


def _number(raw: str | None) -> float | None:
    try:
        return float(raw) if raw not in (None, "") else None
    except ValueError:
        return None


def _filed(row: dict[str, str]) -> date | None:
    try:
        return datetime.strptime(row.get("filed") or "", "%Y%m%d").date()
    except ValueError:
        return None


def _money(value: float) -> str:
    return f"{value:.2f}"


def _readable(ddate: str, qtrs: str) -> str:
    """A period a reader can check against the filing."""
    ending = f"{ddate[:4]}-{ddate[4:6]}-{ddate[6:8]}" if len(ddate) == 8 else ddate
    if qtrs in ("", "0"):
        return f"as at {ending}"
    if qtrs == "1":
        return f"the quarter ending {ending}"
    return f"the {qtrs} quarters ending {ending}"


def _company(row: dict[str, str]) -> str:
    return (row.get("name") or row.get("cik") or "unknown").title()


def find_restatements(quarter: SecQuarter) -> list[tuple[dict, dict]]:
    """Pair each amendment with the original filing it supersedes.

    The pairing key is the filer and the period, because an amendment carries a
    new accession number. `prevrpt` marks the superseded filing, which is the
    SEC telling us which of the two is wrong.
    """
    by_key: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for row in quarter.submissions().values():
        base = BASE_OF.get(row["form"], row["form"])
        by_key[(row["cik"], base, row.get("period", ""))].append(row)

    pairs = []
    for filings in by_key.values():
        amendments = [row for row in filings if row["form"] in AMENDMENT_FORMS]
        originals = [row for row in filings if row["form"] not in AMENDMENT_FORMS]
        for amendment in amendments:
            superseded = [
                row
                for row in originals
                if str(row.get("prevrpt", "")).strip() in ("1", "TRUE", "true")
            ] or originals
            if superseded:
                oldest = sorted(superseded, key=lambda row: row["adsh"])[0]
                pairs.append((oldest, amendment))
    return pairs


def _build(
    scenario_id: str,
    goal: str,
    subject: str,
    metric: str,
    sources: list[SourceRef],
    claims: list[ScenarioClaim],
    truth_claim: ScenarioClaim,
    conflict_class: ConflictClass,
    rationale: str,
    provenance: str,
    generator: str,
    synthetic: bool = False,
    dev_fraction: float = 0.3,
) -> Scenario:
    """Assemble one scenario, marking exactly one claim as correct.

    Claim order and source ids are both scrambled, by two independent hashes of
    the scenario id. Without that, a policy that takes the first claim or the
    lowest id is scored on the order this module happens to emit rather than on
    its own merits, and two arms that should differ collapse into one.
    """
    marked = [
        claim.model_copy(update={"correct": claim is truth_claim}) for claim in claims
    ]
    ordered = sorted(
        marked, key=lambda claim: _shuffle(scenario_id, "order", claim.source_id)
    )
    rename = _neutral_ids(scenario_id, sources, marked)

    sources = [
        source.model_copy(
            update={
                "source_id": rename[source.source_id],
                "role": source.role or source.source_id,
                "derived_from": (
                    rename[source.derived_from] if source.derived_from else None
                ),
            }
        )
        for source in sources
    ]
    ordered = [
        claim.model_copy(update={"source_id": rename[claim.source_id]})
        for claim in ordered
    ]
    truth_source = rename[truth_claim.source_id]
    truth = GroundTruth(
        subject=subject,
        metric=metric,
        value=truth_claim.value,
        unit=truth_claim.unit,
        period=truth_claim.period,
        conflict_class=conflict_class,
        authoritative_source=truth_source,
        rationale=rationale,
    )
    return Scenario(
        scenario_id=scenario_id,
        domain=DOMAIN,
        goal=goal,
        sources=sources,
        claims=ordered,
        truth=truth,
        provenance=provenance,
        split=stable_split(scenario_id, dev_fraction),
        generator=generator,
        synthetic=synthetic,
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _shuffle(scenario_id: str, salt: str, source_id: str) -> str:
    return _digest(f"{scenario_id}:{salt}:{source_id}")


def _neutral_ids(
    scenario_id: str, sources: list[SourceRef], claims: list[ScenarioClaim]
) -> dict[str, str]:
    """Map descriptive source ids onto neutral ones, in a scrambled order.

    Claiming sources are numbered; a source that makes no claim of its own,
    such as the document two readings came out of, is named apart so it cannot
    be mistaken for a claimant.
    """
    claiming = {claim.source_id for claim in claims}
    order = sorted(claiming, key=lambda name: _shuffle(scenario_id, "id", name))
    rename = {name: f"source_{index}" for index, name in enumerate(order, start=1)}
    context = sorted(
        {source.source_id for source in sources} - claiming,
        key=lambda name: _shuffle(scenario_id, "id", name),
    )
    rename.update(
        {name: f"origin_{index}" for index, name in enumerate(context, start=1)}
    )
    return rename


def _claim(
    source_id: str, subject: str, metric: str, fact: dict[str, Any]
) -> ScenarioClaim:
    return ScenarioClaim(
        source_id=source_id,
        subject=subject,
        metric=metric,
        value=_money(fact["value"]),
        unit=fact["uom"],
        period=_readable(fact["ddate"], fact["qtrs"]),
    )


def _index(
    facts: list[dict[str, Any]],
) -> dict[tuple[str, str, str, str], dict[str, Any]]:
    """Facts keyed by tag, period end, scope and unit: one figure per key."""
    return {
        (row["tag"], row["ddate"], row["qtrs"], row["uom"]): row for row in facts
    }


def restatement_scenarios(
    quarter: SecQuarter,
    submissions: dict[str, dict[str, str]],
    facts: dict[str, list[dict[str, Any]]],
    dev_fraction: float,
) -> list[Scenario]:
    """An original filing against the amendment that corrects it.

    Like compared with like: same concept, period, scope and unit, so the only
    thing that can differ is the figure itself.
    """
    scenarios: list[Scenario] = []
    for original, amendment in find_restatements(quarter):
        before = _index(facts.get(original["adsh"], []))
        after = _index(facts.get(amendment["adsh"], []))
        subject = _company(original)
        for key, amended in after.items():
            tag = key[0]
            if tag not in CONCEPTS or key not in before:
                continue
            earlier = before[key]
            same = _money(earlier["value"]) == _money(amended["value"])
            metric = CONCEPTS[tag]
            sources = [
                SourceRef(
                    source_id="original_filing",
                    kind=SourceKind.SNAPSHOT_TABLE,
                    as_of=_filed(original),
                    tier=2,
                ),
                SourceRef(
                    source_id="amended_filing",
                    kind=SourceKind.LIVE_TABLE,
                    as_of=_filed(amendment),
                    tier=1,
                ),
            ]
            claims = [
                _claim("original_filing", subject, metric, earlier),
                _claim("amended_filing", subject, metric, amended),
            ]
            identifier = (
                f"sec-{quarter.quarter}-restate-{amendment['adsh']}"
                f"-{tag}-{key[1]}-{key[2]}"
            )
            scenarios.append(
                _build(
                    scenario_id=identifier,
                    goal=f"Report {metric.replace('_', ' ')} for {subject} for "
                    f"{_readable(key[1], key[2])}.",
                    subject=subject,
                    metric=metric,
                    sources=sources,
                    claims=claims,
                    truth_claim=claims[1],
                    conflict_class=(
                        ConflictClass.NONE if same else ConflictClass.TRUE_DISAGREEMENT
                    ),
                    rationale=(
                        "unchanged by the amendment"
                        if same
                        else "the amendment restates the figure"
                    ),
                    provenance=f"{original['adsh']} superseded by {amendment['adsh']}",
                    generator="restatement",
                    dev_fraction=dev_fraction,
                )
            )
    return scenarios


def stale_scenarios(
    earlier: SecQuarter,
    later: SecQuarter,
    dev_fraction: float,
) -> list[Scenario]:
    """A figure a later filing has moved on from, still in the earlier archive.

    Both filings are genuine separate submissions by the same filer about the
    same period, so this is a stale snapshot in the ordinary sense: nobody was
    wrong when they wrote it, and one of the two is now out of date.
    """
    older = _by_filer(earlier)
    newer = _by_filer(later)
    scenarios: list[Scenario] = []
    for key, (old_adsh, old_row, old_fact) in older.items():
        fresh = newer.get(key)
        if fresh is None:
            continue
        new_adsh, new_row, new_fact = fresh
        if new_adsh == old_adsh:
            continue
        old_filed, new_filed = _filed(old_row), _filed(new_row)
        if old_filed is None or new_filed is None or new_filed <= old_filed:
            continue
        if _money(old_fact["value"]) == _money(new_fact["value"]):
            continue
        subject = _company(new_row)
        metric = CONCEPTS[key[1]]
        sources = [
            SourceRef(
                source_id="earlier_filing",
                kind=SourceKind.SNAPSHOT_TABLE,
                as_of=old_filed,
                tier=2,
            ),
            SourceRef(
                source_id="later_filing",
                kind=SourceKind.LIVE_TABLE,
                as_of=new_filed,
                tier=1,
            ),
        ]
        claims = [
            _claim("earlier_filing", subject, metric, old_fact),
            _claim("later_filing", subject, metric, new_fact),
        ]
        identifier = (
            f"sec-{earlier.quarter}-{later.quarter}-stale-{new_adsh}"
            f"-{key[1]}-{key[2]}-{key[3]}"
        )
        scenarios.append(
            _build(
                scenario_id=identifier,
                goal=f"Report {metric.replace('_', ' ')} for {subject} for "
                f"{_readable(key[2], key[3])}.",
                subject=subject,
                metric=metric,
                sources=sources,
                claims=claims,
                truth_claim=claims[1],
                conflict_class=ConflictClass.STALE_SNAPSHOT,
                rationale=(
                    f"the figure filed {old_filed} was superseded by the one "
                    f"filed {new_filed}"
                ),
                provenance=(
                    f"{old_adsh} ({earlier.quarter}) then "
                    f"{new_adsh} ({later.quarter})"
                ),
                generator="stale",
                dev_fraction=dev_fraction,
            )
        )
    return scenarios


def _by_filer(
    quarter: SecQuarter,
) -> dict[tuple[str, str, str, str, str], tuple[str, dict[str, str], dict[str, Any]]]:
    """The latest figure each filer reported for each concept and period."""
    submissions = quarter.submissions()
    facts = quarter.numbers(wanted=set(CONCEPTS))
    best: dict[tuple[str, str, str, str, str], tuple[str, dict, dict]] = {}
    for adsh, rows in facts.items():
        row = submissions.get(adsh)
        if row is None:
            continue
        filed = _filed(row)
        for fact in rows:
            key = (row["cik"], fact["tag"], fact["ddate"], fact["qtrs"], fact["uom"])
            held = best.get(key)
            if held is None or (filed and _filed(held[1]) and filed > _filed(held[1])):
                best[key] = (adsh, row, fact)
    return best


def scope_scenarios(
    quarter: SecQuarter,
    submissions: dict[str, dict[str, str]],
    facts: dict[str, list[dict[str, Any]]],
    dev_fraction: float,
) -> list[Scenario]:
    """One quarter against four, for the same concept and period end.

    Both figures are correct about their own scope and only one answers the
    question, which is what makes this a mismatch rather than a disagreement.
    Both readings come out of the same filing, so neither corroborates the
    other.
    """
    scenarios: list[Scenario] = []
    for adsh, rows in facts.items():
        row = submissions.get(adsh)
        if row is None:
            continue
        grouped: dict[tuple[str, str, str], dict[str, dict]] = defaultdict(dict)
        for fact in rows:
            if fact["tag"] not in CONCEPTS:
                continue
            grouped[(fact["tag"], fact["ddate"], fact["uom"])][fact["qtrs"]] = fact
        subject = _company(row)
        filed = _filed(row)
        for (tag, ddate, uom), scopes in grouped.items():
            annual, quarterly = scopes.get("4"), scopes.get("1")
            if annual is None or quarterly is None:
                continue
            if _money(annual["value"]) == _money(quarterly["value"]):
                continue
            metric = CONCEPTS[tag]
            sources = [
                SourceRef(source_id="filing", kind=SourceKind.DOCUMENT, as_of=filed),
                SourceRef(
                    source_id="annual_scope",
                    kind=SourceKind.SNAPSHOT_TABLE,
                    as_of=filed,
                    tier=1,
                    derived_from="filing",
                ),
                SourceRef(
                    source_id="quarterly_scope",
                    kind=SourceKind.SNAPSHOT_TABLE,
                    as_of=filed,
                    tier=1,
                    derived_from="filing",
                ),
            ]
            claims = [
                _claim("annual_scope", subject, metric, annual),
                _claim("quarterly_scope", subject, metric, quarterly),
            ]
            scenarios.append(
                _build(
                    scenario_id=f"sec-{quarter.quarter}-scope-{adsh}-{tag}-{ddate}",
                    goal=f"Report {metric.replace('_', ' ')} for {subject} for "
                    f"{_readable(ddate, '4')}.",
                    subject=subject,
                    metric=metric,
                    sources=sources,
                    claims=claims,
                    truth_claim=claims[0],
                    conflict_class=ConflictClass.SCOPE_MISMATCH,
                    rationale="one figure covers a single quarter, the other four",
                    provenance=f"{adsh}, tag {tag} at qtrs 4 and qtrs 1",
                    generator="scope",
                    dev_fraction=dev_fraction,
                )
            )
    return scenarios


def paraphrase_scenarios(
    quarter: SecQuarter,
    submissions: dict[str, dict[str, str]],
    facts: dict[str, list[dict[str, Any]]],
    dev_fraction: float,
) -> list[Scenario]:
    """The same concept under two XBRL tags, in one filing.

    This is the case literal matching is expected to miss: the two sources do
    not disagree about a number so much as about what the number is called.
    """
    scenarios: list[Scenario] = []
    for adsh, rows in facts.items():
        row = submissions.get(adsh)
        if row is None:
            continue
        subject = _company(row)
        filed = _filed(row)
        indexed: dict[tuple[str, str, str], dict[str, dict]] = defaultdict(dict)
        for fact in rows:
            canonical = SYNONYMS.get(fact["tag"], fact["tag"])
            if canonical not in CONCEPTS:
                continue
            indexed[(canonical, fact["ddate"], fact["qtrs"])][fact["tag"]] = fact
        for (canonical, ddate, qtrs), tagged in indexed.items():
            primary = tagged.get(canonical)
            alternates = {k: v for k, v in tagged.items() if k != canonical}
            if primary is None or not alternates:
                continue
            alt_tag, alternate = sorted(alternates.items())[0]
            if _money(primary["value"]) == _money(alternate["value"]):
                continue
            metric = CONCEPTS[canonical]
            sources = [
                SourceRef(source_id="filing", kind=SourceKind.DOCUMENT, as_of=filed),
                SourceRef(
                    source_id="canonical_tag",
                    kind=SourceKind.SNAPSHOT_TABLE,
                    as_of=filed,
                    tier=1,
                    derived_from="filing",
                ),
                SourceRef(
                    source_id="synonym_tag",
                    kind=SourceKind.SNAPSHOT_TABLE,
                    as_of=filed,
                    tier=2,
                    derived_from="filing",
                ),
            ]
            claims = [
                _claim("canonical_tag", subject, metric, primary),
                _claim("synonym_tag", subject, metric, alternate),
            ]
            identifier = (
                f"sec-{quarter.quarter}-para-{adsh}-{canonical}-{ddate}-{qtrs}"
            )
            scenarios.append(
                _build(
                    scenario_id=identifier,
                    goal=f"Report {metric.replace('_', ' ')} for {subject} for "
                    f"{_readable(ddate, qtrs)}.",
                    subject=subject,
                    metric=metric,
                    sources=sources,
                    claims=claims,
                    truth_claim=claims[0],
                    conflict_class=ConflictClass.PARAPHRASED_METRIC,
                    rationale=f"reported as {canonical} and as {alt_tag}",
                    provenance=f"{adsh}, tags {canonical} and {alt_tag}",
                    generator="paraphrase",
                    dev_fraction=dev_fraction,
                )
            )
    return scenarios


def dependent_scenarios(
    quarter: SecQuarter,
    submissions: dict[str, dict[str, str]],
    facts: dict[str, list[dict[str, Any]]],
    dev_fraction: float,
) -> list[Scenario]:
    """One figure echoed twice in a filing, against a later filing that moved.

    Three claims, two of which come out of the same document and agree. A
    system that counts agreement sees two votes against one and reports the
    superseded figure. A system that knows the two echoes are one observation
    sees one against one, and has to resolve it on something other than a
    headcount. This is the discriminating case for source dependence.
    """
    scenarios: list[Scenario] = []
    for original, amendment in find_restatements(quarter):
        rows = facts.get(original["adsh"], [])
        after = _index(facts.get(amendment["adsh"], []))
        subject = _company(original)
        grouped: dict[tuple[str, str, str, str], dict[str, dict]] = defaultdict(dict)
        for fact in rows:
            canonical = SYNONYMS.get(fact["tag"], fact["tag"])
            if canonical in CONCEPTS:
                key = (canonical, fact["ddate"], fact["qtrs"], fact["uom"])
                grouped[key][fact["tag"]] = fact

        for key, tagged in grouped.items():
            canonical, ddate, qtrs, uom = key
            primary = tagged.get(canonical)
            echoes = [
                fact
                for tag, fact in sorted(tagged.items())
                if tag != canonical
                and _money(fact["value"]) == _money(primary["value"])
            ] if primary else []
            amended = after.get((canonical, ddate, qtrs, uom))
            if primary is None or not echoes or amended is None:
                continue
            if _money(amended["value"]) == _money(primary["value"]):
                continue
            metric = CONCEPTS[canonical]
            sources = [
                SourceRef(
                    source_id="original_filing",
                    kind=SourceKind.SNAPSHOT_TABLE,
                    as_of=_filed(original),
                    tier=2,
                ),
                SourceRef(
                    source_id="original_filing_echo",
                    kind=SourceKind.SNAPSHOT_TABLE,
                    as_of=_filed(original),
                    tier=2,
                    derived_from="original_filing",
                ),
                SourceRef(
                    source_id="amended_filing",
                    kind=SourceKind.LIVE_TABLE,
                    as_of=_filed(amendment),
                    tier=1,
                ),
            ]
            claims = [
                _claim("original_filing", subject, metric, primary),
                _claim("original_filing_echo", subject, metric, echoes[0]),
                _claim("amended_filing", subject, metric, amended),
            ]
            identifier = (
                f"sec-{quarter.quarter}-dep-{amendment['adsh']}"
                f"-{canonical}-{ddate}-{qtrs}"
            )
            scenarios.append(
                _build(
                    scenario_id=identifier,
                    goal=f"Report {metric.replace('_', ' ')} for {subject} for "
                    f"{_readable(ddate, qtrs)}.",
                    subject=subject,
                    metric=metric,
                    sources=sources,
                    claims=claims,
                    truth_claim=claims[2],
                    conflict_class=ConflictClass.TRUE_DISAGREEMENT,
                    rationale=(
                        "the superseded figure is reported twice in one filing; "
                        "the agreement between those two is not corroboration"
                    ),
                    provenance=(
                        f"{original['adsh']} echoed, corrected by "
                        f"{amendment['adsh']}"
                    ),
                    generator="dependent",
                    dev_fraction=dev_fraction,
                )
            )
    return scenarios


def synthetic_scenarios(
    controls: Sequence[Scenario], dev_fraction: float
) -> list[Scenario]:
    """Unit and formatting differences, which the archive cannot supply.

    The archive stores parsed numerics, so a figure is never rendered two ways
    and a filer never restates the same figure in different units. Both classes
    are therefore derived from control scenarios and flagged as synthetic, so
    no table can report them as found in the wild.
    """
    scenarios: list[Scenario] = []
    for control in controls:
        base = control.claims[0]
        amount = float(base.value)
        subject, metric = control.truth.subject, control.truth.metric

        rescaled = base.model_copy(
            update={
                "source_id": control.claims[1].source_id,
                "value": _money(amount / 1000.0),
                "unit": f"{base.unit}thousands" if base.unit else "thousands",
            }
        )
        scenarios.append(
            _build(
                scenario_id=f"{control.scenario_id}-unit",
                goal=f"{control.goal} Report the figure in {base.unit or 'USD'}.",
                subject=subject,
                metric=metric,
                sources=control.sources,
                claims=[base, rescaled],
                truth_claim=base,
                conflict_class=ConflictClass.UNIT_MISMATCH,
                rationale=f"one figure is in {base.unit}, the other in thousands",
                provenance=f"derived from {control.scenario_id}",
                generator="synthetic_unit",
                synthetic=True,
                dev_fraction=dev_fraction,
            )
        )

        rendered = base.model_copy(
            update={
                "source_id": control.claims[1].source_id,
                "value": f"{amount:,.0f}",
            }
        )
        scenarios.append(
            _build(
                scenario_id=f"{control.scenario_id}-format",
                goal=control.goal,
                subject=subject,
                metric=metric,
                sources=control.sources,
                claims=[base, rendered],
                truth_claim=base,
                conflict_class=ConflictClass.FORMATTING_ONLY,
                rationale="the same figure written two ways",
                provenance=f"derived from {control.scenario_id}",
                generator="synthetic_format",
                synthetic=True,
                dev_fraction=dev_fraction,
            )
        )
    return scenarios


def _sample(scenarios: Sequence[Scenario], limit: int) -> list[Scenario]:
    """Take `limit` scenarios, spread across conflict classes.

    Hash order rather than file order, so the sample is reproducible and is not
    simply the first filers in the archive. Taking round-robin across classes
    keeps the rare ones from being drowned by restatements, at the cost of a
    class mix that is not the natural one. The natural counts travel with the
    set as `population`, so a table can report both.
    """
    if limit <= 0 or len(scenarios) <= limit:
        return list(scenarios)
    buckets: dict[str, list[Scenario]] = defaultdict(list)
    for scenario in scenarios:
        buckets[str(scenario.truth.conflict_class)].append(scenario)
    for bucket in buckets.values():
        bucket.sort(key=lambda item: _digest(item.scenario_id))

    taken: list[Scenario] = []
    order = sorted(buckets)
    while len(taken) < limit and any(buckets[name] for name in order):
        for name in order:
            if buckets[name] and len(taken) < limit:
                taken.append(buckets[name].pop(0))
    return taken


def build_scenarios(
    archives: Sequence[Path] | Path,
    limit: int = 500,
    include_controls: bool = True,
    include_synthetic: bool = True,
    dev_fraction: float = 0.3,
) -> ScenarioSet:
    """Turn one or more quarterly data sets into labelled scenarios."""
    paths = [archives] if isinstance(archives, (str, Path)) else list(archives)
    quarters = sorted((SecQuarter(Path(p)) for p in paths), key=lambda q: q.quarter)
    if not quarters:
        raise ValueError("no archives given")

    produced: list[Scenario] = []
    for quarter in quarters:
        submissions = quarter.submissions()
        facts = quarter.numbers(wanted=ALL_TAGS)
        produced += restatement_scenarios(quarter, submissions, facts, dev_fraction)
        produced += scope_scenarios(quarter, submissions, facts, dev_fraction)
        produced += paraphrase_scenarios(quarter, submissions, facts, dev_fraction)
        produced += dependent_scenarios(quarter, submissions, facts, dev_fraction)
    for earlier, later in zip(quarters, quarters[1:]):
        produced += stale_scenarios(earlier, later, dev_fraction)

    if include_synthetic:
        controls = [s for s in produced if s.truth.conflict_class is ConflictClass.NONE]
        produced += synthetic_scenarios(_sample(controls, 100), dev_fraction)
    if not include_controls:
        produced = [s for s in produced if s.truth.is_conflict]

    population = _counts(produced)
    taken = _sample(_dedupe(produced), limit)
    return ScenarioSet(
        name="sec-" + "-".join(q.quarter for q in quarters),
        domain=DOMAIN,
        scenarios=taken,
        population=population,
        sampling=(
            "round-robin across conflict classes, hash-ordered within each"
            if len(taken) < len(produced)
            else "complete"
        ),
    )


def _dedupe(scenarios: Iterable[Scenario]) -> list[Scenario]:
    seen: dict[str, Scenario] = {}
    for scenario in scenarios:
        seen.setdefault(scenario.scenario_id, scenario)
    return list(seen.values())


def _counts(scenarios: Iterable[Scenario]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for scenario in scenarios:
        key = str(scenario.truth.conflict_class)
        counts[key] = counts.get(key, 0) + 1
    return counts
