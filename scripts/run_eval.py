"""Run the evaluation over built scenario sets and write the result tables.

    python scripts/run_eval.py --scenarios data/sec/scenarios/*.json
    python scripts/run_eval.py --scenarios ... --llm --model qwen2.5:32b-instruct

The deterministic arms need no model and finish in seconds. `--llm` adds the
two arms that do: a model deciding whether claims disagree, and a model
deciding which claim to report. Point it at any OpenAI-compatible or Ollama
server with `--base-url` and `--api-style`.

The dev split is used unless `--split test` is passed, because a test split
that gets looked at during development is not a test split. Both are recorded
in the output either way.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from eval import metrics  # noqa: E402
from eval.harness import (  # noqa: E402
    LiteralMatcher,
    LlmMatcher,
    NormalisedMatcher,
    engine_agreement,
    llm_arbiter,
    run_arm,
)
from eval.policies import POLICIES  # noqa: E402
from eval.schema import Scenario, ScenarioSet  # noqa: E402


def load(paths: list[str]) -> tuple[list[Scenario], dict[str, int], list[str]]:
    """Read every scenario set given, keeping the populations they record."""
    scenarios: list[Scenario] = []
    population: dict[str, int] = {}
    names: list[str] = []
    for pattern in paths:
        wild = any(character in pattern for character in "*?")
        matched = sorted(Path().glob(pattern)) if wild else [Path(pattern)]
        if not matched:
            raise SystemExit(f"no scenario file matches {pattern}")
        for path in matched:
            built = ScenarioSet.model_validate_json(path.read_text(encoding="utf-8"))
            scenarios += built.scenarios
            names.append(built.name)
            for key, count in built.population.items():
                population[key] = population.get(key, 0) + count
    return scenarios, population, names


def build_llm(args):
    """Build the self-hosted client, failing early rather than mid-run."""
    from aios.llm_local import LocalLlmClient
    from aios.observability import TraceStore

    client = LocalLlmClient(
        base_url=args.base_url,
        model=args.model,
        trace=TraceStore("eval", trace_dir=Path(args.out)),
        api_style=args.api_style,
        timeout=args.timeout,
        max_repairs=args.max_repairs,
        temperature=args.temperature,
        seed=args.seed,
    )
    print(f"  probing {args.model} at {args.base_url}")
    served = client.probe()
    print(f"  model answers and holds a schema: {served}")
    return client


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenarios", nargs="+", required=True)
    parser.add_argument("--split", choices=("dev", "test", "all"), default="dev")
    parser.add_argument("--limit", type=int, default=0, help="cap scenarios, 0 for all")
    parser.add_argument("--out", default="results", help="where to write the report")
    parser.add_argument("--llm", action="store_true", help="add the model-backed arms")
    parser.add_argument("--model", default="qwen2.5:32b-instruct")
    parser.add_argument("--base-url", default="http://localhost:11434")
    parser.add_argument("--api-style", choices=("ollama", "openai"), default="ollama")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--max-repairs", type=int, default=2)
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    scenarios, population, names = load(args.scenarios)
    if args.split != "all":
        scenarios = [item for item in scenarios if item.split == args.split]
    if args.limit:
        scenarios = scenarios[: args.limit]
    if not scenarios:
        raise SystemExit(f"no scenarios in the {args.split} split")

    counts: dict[str, int] = {}
    for scenario in scenarios:
        key = str(scenario.truth.conflict_class)
        counts[key] = counts.get(key, 0) + 1

    print(f"{len(scenarios)} scenarios from {', '.join(names)} ({args.split} split)")
    for name in sorted(counts):
        print(f"  {name:<20} {counts[name]}")

    matchers = [LiteralMatcher(), NormalisedMatcher()]
    policies = dict(POLICIES)
    client = None
    notes: list[str] = []
    if args.llm:
        client = build_llm(args)
        judge = LlmMatcher(client)
        matchers.append(judge)
        policies["llm_arbiter"] = llm_arbiter(client)
        notes.append(
            f"Model arms ran on {args.model} at temperature {args.temperature}"
            + (f", seed {args.seed}" if args.seed is not None else ", no seed")
        )

    print("\nrunning arms")
    started = time.perf_counter()
    outcomes = []
    for matcher in matchers:
        for policy_name, policy in sorted(policies.items()):
            arm_started = time.perf_counter()
            outcomes += run_arm(scenarios, matcher, policy, policy_name)
            elapsed = time.perf_counter() - arm_started
            print(f"  {matcher.name:<12} {policy_name:<22} {elapsed:6.1f}s")
    total = time.perf_counter() - started

    agreement = engine_agreement(scenarios)
    if agreement < 1.0:
        notes.append(
            f"Harness and coordinator disagreed on detection for "
            f"{(1 - agreement):.1%} of scenarios; the normalised arm is no "
            "longer a faithful stand-in for the engine."
        )
    if client is not None:
        judged = next(m for m in matchers if isinstance(m, LlmMatcher))
        if judged.failures:
            notes.append(
                f"{judged.failures} model calls produced no usable verdict and "
                "fell back to the normalised matcher."
            )
        client.close()

    report = metrics.render(
        outcomes,
        scenario_counts=counts,
        population=population,
        sampling=f"{args.split} split of the built sets",
        agreement=agreement,
        notes=notes,
    )
    (out / "results.md").write_text(report, encoding="utf-8")
    (out / "results.json").write_text(
        json.dumps(
            {
                "scenarios": len(scenarios),
                "split": args.split,
                "sets": names,
                "population": population,
                "engine_agreement": agreement,
                "elapsed_seconds": round(total, 1),
                "notes": notes,
                "summary": metrics.summary(outcomes),
                "outcomes": [outcome.as_dict() for outcome in outcomes],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    print(f"\n{len(outcomes)} outcomes in {total:.1f}s")
    print(f"  {out / 'results.md'}")
    print(f"  {out / 'results.json'}")
    print()
    print(metrics.detection_table(outcomes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
