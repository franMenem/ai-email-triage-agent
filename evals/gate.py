"""
The CI check: runs the cases once and compares them with evals/baseline.json, to
catch a change of prompt or code that breaks what used to work. Paid API calls.

    uv run --group rag --env-file .env python -m evals.gate --max-usd 3
    uv run --group rag --env-file .env python -m evals.gate --max-usd 3 \
        --prompt-variant broken_for_gate_test      # must block: proves it can

Only the pairs of case and check that passed in every run of the baseline can block.
One that fails now runs its case twice more, and is confirmed with the failures the
baseline asks for (2 of 3, or 3 of 3):

- a deterministic check blocks with one confirmed pair;
- the judged checks vary too much for that: they block with several cases confirmed
  at once (3, or what the baseline says), except in a critical case, where one
  confirmed judged check blocks alone;
- checks marked as informative in the baseline never block.

Cases that are new, or whose email or expectations changed, aren't compared: they are
listed. The baseline is written by compare.py --write-baseline.

The deterministic cases are repeated first, and the check stops as soon as a
regression is confirmed. What fails for a passing reason is tried once more.

Exit code: 0 approved, 1 regression, 2 it couldn't be measured (no baseline, no API
key, another judge or scoring code, an incomplete run or any error).
"""

import argparse
import asyncio
import json
import os
from pathlib import Path

# An import that fails must not read as a regression either (Python would exit with 1)
try:
    from evals import langfuse_experiment, pricing, prompt_variants, run_evals
    from evals.compare import GATE_REPEATS
    from evals.scoring import JUDGED_CHECKS, outcome
except Exception as e:
    print(f"## Evals gate: NOT MEASURED\n\n{e!r}")
    raise SystemExit(2) from None

EVALS_DIR = Path(__file__).parent
BASELINE = EVALS_DIR / "baseline.json"
CASES = EVALS_DIR / "cases.json"
APPROVED, REGRESSION, UNMEASURED = 0, 1, 2
TITLES = {APPROVED: "APPROVED", REGRESSION: "REGRESSION", UNMEASURED: "NOT MEASURED"}


class Unmeasured(Exception):
    """There is no result to trust: neither approved nor a regression."""


def load_baseline(path):
    """The baseline, checked against the code before anything is paid for."""
    if not Path(path).is_file():
        raise Unmeasured(f"there is no baseline at {path}")
    base = json.loads(Path(path).read_text())
    if base["judge_hash"] != run_evals.judge_hash(base["judge"]):
        raise Unmeasured("the judge changed: the baseline has to be generated again")
    if base["scoring_hash"] != run_evals.scoring_hash():
        raise Unmeasured(
            "the scoring code changed: the baseline has to be generated again"
        )
    return base


def split_cases(base, cases):
    """(cases to compare, {why the others aren't: [ids]})."""
    compared, skipped = [], {"new": [], "changed": [], "removed": []}
    for case in cases:
        saved = base["cases"].get(case["id"])
        if saved is None:
            skipped["new"].append(case["id"])
        elif (saved["input_hash"], saved["expected_hash"]) != (
            run_evals.input_hash(case),
            run_evals.expected_hash(case),
        ):
            skipped["changed"].append(case["id"])
        else:
            compared.append(case)
    ids = {case["id"] for case in cases}
    skipped["removed"] = [i for i in base["cases"] if i not in ids]
    return compared, skipped


def _missing(results):
    """The cases of a run that weren't fully measured: {id: why}."""
    missing = {}
    for case_id, result in results.items():
        if "error" in result:
            missing[case_id] = result["error"]
            continue
        for name, check in result["checks"].items():
            if check.get("retry"):
                missing[case_id] = f"{name}: {check['detail']}"
    return missing


async def _run(cases, base, concurrency, budget):
    """({case: result}, {case: why it is missing}) of one run. What failed for a
    passing reason is tried once more."""
    model, judge_model = base["model"], base["judge"]
    results = await run_evals.run_cases(cases, model, concurrency, judge_model, budget)
    results = {r["id"]: r for r in results}
    again = [case for case in cases if "error" in results[case["id"]]]
    if again:
        retried = await run_evals.run_cases(
            again, model, concurrency, judge_model, budget
        )
        results.update({r["id"]: r for r in retried})
    for case in cases:
        result = results[case["id"]]
        checks = result.get("checks", {}).values()
        if any(c.get("retry") for c in checks) and not budget.reached:
            await run_evals.judge_retries(result, case, judge_model, budget)
    return results, _missing(results)


def _incomplete(missing):
    why = "; ".join(f"{case_id}: {reason}" for case_id, reason in missing.items())
    return Unmeasured(f"the run is incomplete: {why}")


async def measure(cases, base, concurrency, budget):
    """(first run, suspects). A suspect is a pair that passed always in the baseline
    and didn't pass now: {(case, check): [its result in each run of the case]}.
    The cases with a deterministic suspect are repeated first, and the repeats stop
    as soon as a regression is confirmed: the rest would be paid for nothing."""
    minimums = base["minimums"]
    first, missing = await _run(cases, base, concurrency, budget)
    if missing:
        raise _incomplete(missing)
    critical = _critical(first)
    suspects = {}
    for case_id, result in first.items():
        for name in base["cases"][case_id]["passed_always"]:
            if name in minimums["informative"]:
                continue
            check = result["checks"][name]
            if outcome(check) in ("fail", "unknown"):
                suspects[case_id, name] = [check]
    deterministic = {i for i, name in suspects if name not in JUDGED_CHECKS}
    judged_only = {i for i, _ in suspects} - deterministic
    for wanted in (deterministic, judged_only):
        repeated = [case for case in cases if case["id"] in wanted]
        for _ in range(GATE_REPEATS if repeated else 0):
            results, missing = await _run(repeated, base, concurrency, budget)
            for (case_id, name), checks in suspects.items():
                if case_id in results and case_id not in missing:
                    checks.append(results[case_id]["checks"][name])
            if decide(suspects, minimums, critical)[0] == REGRESSION:
                return first, suspects
            if missing:
                raise _incomplete(missing)
    return first, suspects


def _critical(results):
    return {case_id for case_id, r in results.items() if r.get("critical")}


def decide(suspects, minimums, critical=frozenset()):
    """(exit code, confirmed pairs). A verdict a judge didn't give is neither a pass
    nor a failure: if it could change the answer, there is no answer. `critical`:
    the ids of the critical cases."""

    def blocks(pairs):
        judged = {case_id for case_id, name in pairs if name in JUDGED_CHECKS}
        deterministic = any(name not in JUDGED_CHECKS for _, name in pairs)
        enough = len(judged) >= minimums["judge_cases"]
        return deterministic or enough or bool(judged & critical)

    confirmed, possible = [], []
    for pair, checks in suspects.items():
        outcomes = [outcome(c) for c in checks]
        if outcomes.count("fail") >= minimums["fails"]:
            confirmed.append(pair)
        if outcomes.count("fail") + outcomes.count("unknown") >= minimums["fails"]:
            possible.append(pair)
    if blocks(confirmed):
        return REGRESSION, confirmed
    return (UNMEASURED if blocks(possible) else APPROVED), confirmed


# --- Report -----------------------------------------------------------------------
def _section(title, lines):
    return ["", f"### {title}", "", *lines] if lines else []


def report(code, base, first, suspects, confirmed, skipped, budget, variant=None):
    state = langfuse_experiment.git_state()
    dirty = " with uncommitted changes" if state["git_dirty"] == "true" else ""
    changed = "changed" if base["code_hash"] != run_evals.code_hash() else "unchanged"
    critical = _critical(first)
    minimums = base["minimums"]
    lines = [
        f"## Evals gate: {TITLES[code]}",
        "",
        f"- Commit measured: `{state['git_commit']}`{dirty}",
        f"- Model: {base['model']}, judge: {base['judge']}, cases compared: {len(first)}",
        f"- Agent code and data since the baseline: {changed}",
        f"- Spent: USD {budget.spent:.4f}",
    ]
    if variant:
        lines.append(f"- Prompt variant: `{variant}`, not the production prompts")
    lines += [f"- WARNING: {w}" for w in run_evals.calibration_warnings(base["judge_hash"])]
    lines += [f"- {line}" for line in run_evals.calibration_agreement(base["judge_hash"])]

    def described(pairs):
        # Critical cases first
        for case_id, name in sorted(pairs, key=lambda p: (p[0] not in critical, p)):
            checks = suspects[case_id, name]
            failed = [c for c in checks if outcome(c) == "fail"]
            mark = " (critical)" if case_id in critical else ""
            detail = (failed or checks)[0]["detail"]
            yield (
                f"- `{case_id}`{mark} {name}: failed {len(failed)} of {len(checks)}. "
                f"{detail}"
            )

    lines += _section(
        f"Confirmed ({minimums['fails']} of 3; the judged checks block with "
        f"{minimums['judge_cases']} cases, or 1 critical case)",
        list(described(confirmed)),
    )
    lines += _section(
        "Failed or without verdict, not confirmed",
        list(described(set(suspects) - set(confirmed))),
    )
    others = [
        f"- `{case_id}`{' (critical)' if case_id in critical else ''} {name}: "
        f"{check['detail']}"
        for case_id, result in sorted(first.items(), key=lambda i: i[0] not in critical)
        for name, check in result["checks"].items()
        if outcome(check) == "fail" and (case_id, name) not in suspects
    ]
    lines += _section(
        "Only reported: didn't always pass in the baseline, or informative", others
    )
    lines += _section(
        "Not compared",
        [f"- {why}: {', '.join(ids)}" for why, ids in skipped.items() if ids],
    )
    return "\n".join(lines) + "\n"


# --- Command line -----------------------------------------------------------------
def gate(args):
    """(exit code, report). Raises when it can't be measured."""
    base = load_baseline(args.baseline)
    cases = json.loads(Path(args.cases).read_text())
    run_evals.validate_cases(cases)
    pricing.check_models(base["model"], base["judge"])
    compared, skipped = split_cases(base, cases)
    if not compared:
        raise Unmeasured("no case can be compared with the baseline")
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise Unmeasured("ANTHROPIC_API_KEY isn't set")
    variant = args.prompt_variant
    overrides = prompt_variants.load_variant(variant) if variant else None
    budget = run_evals.Budget(args.max_usd)
    with prompt_variants.applied(overrides):
        first, suspects = asyncio.run(
            measure(compared, base, args.concurrency, budget)
        )
    code, confirmed = decide(suspects, base["minimums"], _critical(first))
    return code, report(
        code, base, first, suspects, confirmed, skipped, budget, variant
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--baseline", default=BASELINE)
    parser.add_argument("--cases", default=CASES)
    parser.add_argument("--max-usd", type=run_evals.usd, required=True)
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--prompt-variant", metavar="NAME")
    parser.add_argument("--summary", metavar="FILE", help="append the report here too")
    args = parser.parse_args(argv)
    # Python exits with 1 on a crash, which would read as a regression
    try:
        try:
            code, text = gate(args)
        except (Exception, SystemExit) as e:
            reason = str(e) if isinstance(e, Unmeasured) else repr(e)
            code = UNMEASURED
            text = f"## Evals gate: {TITLES[code]}\n\n{reason}\n"
        print(text)
        if args.summary:
            with open(args.summary, "a", encoding="utf-8") as summary:
                summary.write(text)
    except Exception as e:
        print(f"## Evals gate: {TITLES[UNMEASURED]}\n\n{e!r}")
        return UNMEASURED
    return code


if __name__ == "__main__":
    raise SystemExit(main())
