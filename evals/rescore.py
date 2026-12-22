"""
Scores a saved group again with the current expectations, over the drafts and tool
calls it already has: correcting an expectation doesn't mean paying for new drafts.

    uv run python -m evals.rescore GROUP                      # free, no network
    uv run --env-file .env python -m evals.rescore GROUP --judge --max-usd 2   # paid

It updates the expected_hash and scoring_hash of each run. No verdict that was paid
for is lost: each result keeps them by judge, so a correction that is undone, or an
interrupted change of judge, gets them back for free. If a correction makes a judge
apply to a draft it never read, that check is left pending and the run is incomplete
(compare.py rejects it). --judge asks the group's judge for what is missing. Another
judge (--judge MODEL, or a change in the judge's code) needs --rejudge: everything is
asked again and judge_hash changes only when all of it is there.

--cases and --dir are for groups kept outside the repo.
"""

import argparse
import asyncio
import json
from pathlib import Path

from agent.models import Draft
from evals import pricing, run_evals, usage
from evals.judge import JUDGE_MODEL
from evals.scoring import (
    CHECKS,
    JUDGED_CHECKS,
    checks_without_a_draft,
    deterministic_checks,
    judge_checks_without_a_judge,
    outcome,
)

PENDING = {"passed": None, "pending": True, "detail": "not judged: run rescore --judge"}
# --judge without a value: the judge the group was run with
SAME_JUDGE = "same"
VERDICT_KEYS = ("passed", "detail")


def group_files(directory, name):
    """The files of the runs of a group, by run number."""
    found = {}
    for path in Path(directory).glob(f"{name}-r*.json"):
        number = path.stem.removeprefix(f"{name}-r")
        if number.isdigit():
            found[int(number)] = path
    return [found[n] for n in sorted(found)]


def _keep_verdicts(result, judge_hash):
    """Writes down the verdicts a judge gave for this result, and what they cost, so
    that nothing below can lose them. `judge_hash`: the group's judge."""
    if judge_hash is None:
        return
    verdicts = result.setdefault("verdicts", {})
    for name in JUDGED_CHECKS:
        check = result["checks"].get(name)
        # What was decided without asking a judge isn't kept: it is recomputed
        decided = check is None or outcome(check) == "na" or check.get("pending")
        if not decided and name not in verdicts and check["detail"] != "no reply drafted":
            verdicts[name] = {judge_hash: {k: check[k] for k in VERDICT_KEYS}}
    costs = result.setdefault("judge_costs", {})
    if judge_hash not in costs:
        costs[judge_hash] = result.get("cost_usd", {}).get("judge", 0.0)


def _rescored(case, result, judged, judge_hash):
    """The checks of one saved result under the current expectations. `judged`:
    whether the run has judge checks; `judge_hash`: whose verdicts count. A verdict
    that is needed and not there is left pending."""
    expected = case["expected"]
    saved = result["checks"]
    if result["draft"] is None:
        detail = saved["reply"]["detail"]
        return checks_without_a_draft(expected, judged, detail)
    draft = Draft.model_validate(result["draft"])
    checks = deterministic_checks(expected, draft, result["tool_calls"])
    if judged:
        decided = judge_checks_without_a_judge(expected, draft)
        for name in JUDGED_CHECKS:
            kept = result.get("verdicts", {}).get(name, {}).get(judge_hash)
            if name in decided:
                checks[name] = decided[name]
            elif kept:
                checks[name] = dict(kept)
            elif saved.get(name, {}).get("retry"):
                checks[name] = saved[name]
            else:
                checks[name] = dict(PENDING)
    return checks


def _save(path, data, changing_judge=False):
    """`changing_judge`: the run isn't complete until its judge_hash has changed."""
    checks = CHECKS + (JUDGED_CHECKS if data["judge"] else [])
    data["complete"] = run_evals.is_complete(data) and not changing_judge
    data.update(run_evals.summarize(data["results"], checks))
    run_evals.write_json(path, data)


async def _judge_pending(path, data, cases, budget, model, judge_hash, changing):
    """Asks the judges for every pending check of one run, saving after each case.
    A passing API error leaves the check pending; any other aborts."""
    for result in data["results"]:
        pending = [n for n, c in result["checks"].items() if c.get("pending")]
        if not pending or budget.reached:
            continue
        case = cases[result["id"]]
        draft = Draft.model_validate(result["draft"])
        with usage.collect() as tally:
            try:
                for name in pending:
                    check = await run_evals._judge_one(
                        name, case, result["tool_calls"], draft, model
                    )
                    result["checks"][name] = check
                    kept = result.setdefault("verdicts", {}).setdefault(name, {})
                    kept[judge_hash] = {k: check[k] for k in VERDICT_KEYS}
            except Exception as e:
                if not run_evals.is_transient(e):
                    raise run_evals.EvalAbort(f"{result['id']}: {e!r}") from None
                print(f"{result['id']}: still pending, {e!r}")
            finally:
                budget.spent += tally.total_cost
                data["spent_usd"] += tally.total_cost
                costs = result.setdefault("judge_costs", {})
                costs[judge_hash] = costs.get(judge_hash, 0.0) + tally.costs["judge"]
                if not changing:
                    result.setdefault("cost_usd", {})["judge"] = costs[judge_hash]
                _save(path, data, changing)


def rescore(name, directory, cases_file, judge_model=None, max_usd=None, rejudge=False):
    """Rewrites the runs of a group. Returns their data."""
    paths = group_files(directory, name)
    if not paths:
        raise run_evals.EvalAbort(f"no runs of {name!r} in {directory}")
    cases = json.loads(Path(cases_file).read_text())
    run_evals.validate_cases(cases)
    cases = {case["id"]: case for case in cases}

    # Every run is checked before any file is written
    runs = []
    for path in paths:
        data = json.loads(path.read_text())
        if "fingerprints" not in data or "complete" not in data:
            raise run_evals.EvalAbort(f"{path.name} has no fingerprints")
        for case_id, saved in data["fingerprints"]["cases"].items():
            if case_id not in cases:
                raise run_evals.EvalAbort(f"{case_id} is no longer in {cases_file}")
            if saved["input_hash"] != run_evals.input_hash(cases[case_id]):
                raise run_evals.EvalAbort(
                    f"the input of {case_id} changed: its drafts answer another email"
                )
        runs.append((path, data))

    target = None  # the judge_hash that is asked for, None without --judge
    if judge_model:
        if judge_model == SAME_JUDGE:
            judge_model = runs[0][1]["judge"] or JUDGE_MODEL
        pricing.check_models(judge_model)
        target = run_evals.judge_hash(judge_model)
        other = [
            data["fingerprints"]["judge_hash"]
            for _, data in runs
            if data["fingerprints"]["judge_hash"] not in (None, target)
        ]
        if other and not rejudge:
            raise run_evals.EvalAbort(
                "that isn't the judge of the group (another model, or the judge's "
                "code changed): --rejudge asks for every verdict again"
            )

    budget = run_evals.Budget(max_usd)
    changing = []
    for path, data in runs:
        prints = data["fingerprints"]
        current = prints["judge_hash"]
        for result in data["results"]:
            _keep_verdicts(result, current)
            wanted = target or current
            result["checks"] = _rescored(
                cases[result["id"]], result, bool(wanted), wanted
            )
        for case_id, saved in prints["cases"].items():
            saved["expected_hash"] = run_evals.expected_hash(cases[case_id])
        prints["scoring_hash"] = run_evals.scoring_hash()
        changing.append(target is not None and target != current)
        _save(path, data, changing[-1])
    if target:

        async def judge_all():
            for (path, data), change in zip(runs, changing):
                await _judge_pending(
                    path, data, cases, budget, judge_model, target, change
                )

        asyncio.run(judge_all())
        print(f"Spent: USD {budget.spent:.4f}")
        # The group changes of judge only once it has every verdict of the new one
        # (cases that never ran don't count: the group is resumed with the new judge)
        waiting = any(
            check.get("pending")
            for _, data in runs
            for result in data["results"]
            for check in result["checks"].values()
        )
        if not waiting:
            for path, data in runs:
                data["judge"] = judge_model
                data["fingerprints"]["judge_hash"] = target
                for result in data["results"]:
                    costs = result.get("judge_costs", {})
                    result.setdefault("cost_usd", {})["judge"] = costs.get(target, 0.0)
                _save(path, data)
    return [data for _, data in runs]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("group")
    parser.add_argument("--dir", default=run_evals.EVALS_DIR / "results")
    parser.add_argument("--cases", default=run_evals.EVALS_DIR / "cases.json")
    parser.add_argument(
        "--judge",
        nargs="?",
        const=SAME_JUDGE,
        default=None,
        metavar="MODEL",
        help="ask for the verdicts that are missing (paid; default: the group's judge)",
    )
    parser.add_argument(
        "--rejudge", action="store_true", help="change the judge of the group (paid)"
    )
    parser.add_argument("--max-usd", type=run_evals.usd, help="required with --judge")
    args = parser.parse_args()
    if args.judge and args.max_usd is None:
        parser.error("--judge needs --max-usd")
    if args.rejudge and not args.judge:
        parser.error("--rejudge needs --judge")
    try:
        runs = rescore(
            args.group, args.dir, args.cases, args.judge, args.max_usd, args.rejudge
        )
    except run_evals.EvalAbort as e:
        raise SystemExit(f"ABORT: {e}") from None
    for data in runs:
        state = "complete" if data["complete"] else "INCOMPLETE"
        print(f"{args.group}-r{data['run']}: {data['summary']} | {state}")


if __name__ == "__main__":
    main()
