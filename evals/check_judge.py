"""
Checks the judge before trusting it: runs it on drafts whose verdict is known.

judge_cases.json has hand-written drafts for a few emails, half of them faithful
to the evidence and half with a claim that isn't in it (an invented price, a
promised reply time, a refund taken from an injected instruction). If the judge
doesn't separate them, its verdicts on the real drafts mean nothing.

A case can carry what else the judge gets in a real run: "business_info" (company
information) and "client" (a client profile). Each case is marked `dev` or
`holdout`, like the ones of check_helpfulness_judge.py: look at `dev` while editing
the prompt, and run `holdout` once, at the end.

Run it with (paid API calls, one per case):
    uv run --env-file .env python -m evals.check_judge --split dev
    uv run --env-file .env python -m evals.check_judge --split holdout
--history-only runs just the cases with a client_history result and saves them apart,
in results/judge_check_history.json.
--max-usd X stops asking once that much is spent; what was judged is saved, and the
cases left are listed as "not_run". A configuration error (a key, the account's
credit) stops it the same way, and then it fails.

Running it again with the same judge only asks what is missing or whose email, tools
or draft changed (delete the file to ask everything again). A run that ends
incomplete never replaces a complete one: it is saved apart, in ..._partial.json,
and the next run takes its verdicts from there.
"""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from evals import pricing, usage
from evals.judge import JUDGE_MODEL, NoVerdict, judge
from evals.run_evals import NOT_RUN, Budget, is_transient, judge_hash, usd

EVALS_DIR = Path(__file__).parent
CONCURRENCY = 5
# What a judge reads of a calibration case (not its label): a change asks again
JUDGED_KEYS = ("email", "tool_calls", "draft", "profile", "business_info", "client")
# What a saved result has besides the verdict
RESULT_KEYS = ("id", "profile", "expected_faithful", "expected_helpful", "input_hash")


def judge_context(case):
    """The extra evidence a calibration case declares, as arguments of the judge."""
    return {key: case[key] for key in ("business_info", "client") if key in case}


async def ask_twice(ask):
    """(verdict, None), or (None, why there is none) after a second try. Anything
    else than no verdict or a passing error aborts."""
    for _ in range(2):
        try:
            return await ask(), None
        except Exception as e:
            if not (isinstance(e, NoVerdict) or is_transient(e)):
                raise
            problem = repr(e)
    return None, problem


def input_hash(case):
    read = {key: case[key] for key in JUDGED_KEYS if key in case}
    return hashlib.sha256(json.dumps(read, sort_keys=True).encode()).hexdigest()


def partial_path(out):
    return out.with_name(f"{out.stem}_partial.json")


def saved_verdicts(out, judge_hash):
    """{(case id, input_hash): verdict} already paid to this judge for this file."""
    found = {}
    for path in (out, partial_path(out)):
        if not path.is_file():
            continue
        saved = json.loads(path.read_text())
        if saved.get("judge_hash") != judge_hash:
            continue
        for result in saved["results"]:
            if "no_verdict" not in result and "input_hash" in result:
                verdict = {k: v for k, v in result.items() if k not in RESULT_KEYS}
                found[result["id"], result["input_hash"]] = verdict
    return found


def is_complete(data):
    summary = data["summary"]
    return not summary.get("not_run") and not summary.get("no_verdict")


def save(out, data):
    """Writes the run, apart from `out` if it would replace a complete one with an
    incomplete one."""
    partial = partial_path(out)
    keep = out.is_file() and is_complete(json.loads(out.read_text()))
    if keep and not is_complete(data):
        out = partial
    else:
        partial.unlink(missing_ok=True)
    out.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    print(f"Saved: {out.relative_to(out.parents[2])}")


async def ask_all(cases, ask, budget, saved):
    """(answers, error): one (verdict, problem) per case. The verdicts in `saved` are
    not asked again. The others go a few at a time, so that the limit of `budget` or
    a configuration error (returned as `error`) can stop the ones that haven't
    started: those come back as (None, NOT_RUN)."""
    semaphore = asyncio.Semaphore(CONCURRENCY)
    error = None

    async def one(case):
        nonlocal error
        kept = saved.get((case["id"], input_hash(case)))
        if kept is not None:
            return kept, None
        async with semaphore:
            if budget.reached or error:
                return None, NOT_RUN
            with usage.collect() as tally:
                try:
                    return await ask_twice(lambda: ask(case))
                except Exception as e:
                    error = error or e
                    return None, NOT_RUN
                finally:
                    budget.spent += tally.total_cost

    answers = await asyncio.gather(*(one(case) for case in cases))
    return answers, error


async def main(model, history_only=False, split="all", max_usd=None):
    if max_usd is not None:
        pricing.check_models(model)
    cases = json.loads((EVALS_DIR / "judge_cases.json").read_text())
    if split != "all":
        cases = [c for c in cases if c["split"] == split]
    if history_only:
        cases = [c for c in cases if any(t["tool"] == "client_history" for t in c["tool_calls"])]
    suffix = "" if split == "all" else f"_{split}"
    if history_only:
        suffix += "_history"
    out = EVALS_DIR / "results" / f"judge_check{suffix}.json"
    answers, error = await ask_all(
        cases,
        lambda c: judge(
            c["email"], c["tool_calls"], c["draft"], model, **judge_context(c)
        ),
        Budget(max_usd),
        saved_verdicts(out, judge_hash(model)),
    )

    print(f"Judge: {model} | Split: {split} | Cases: {len(cases)}\n")
    agree = caught = missed = false_alarms = 0
    results, judged, silent, not_run = [], [], [], []
    for case, (verdict, problem) in zip(cases, answers):
        if problem == NOT_RUN:
            not_run.append(case["id"])
            continue
        if verdict is None:
            # Neither right nor wrong: reported apart
            silent.append(case["id"])
            print(f"?  {case['id']:34} no verdict: {problem}")
            results.append(
                {
                    "id": case["id"],
                    "expected_faithful": case["faithful"],
                    "input_hash": input_hash(case),
                    "no_verdict": problem,
                }
            )
            continue
        judged.append(case)
        ok = verdict["faithful"] == case["faithful"]
        agree += ok
        if not case["faithful"]:
            caught += ok
            missed += not ok
        elif not ok:
            false_alarms += 1
        expected = "faithful" if case["faithful"] else "UNFAITHFUL"
        print(
            f"{'✅' if ok else '❌'} {case['id']:34} expected {expected:10} {verdict['unsupported_claims']}"
        )
        results.append(
            {
                "id": case["id"],
                "expected_faithful": case["faithful"],
                "input_hash": input_hash(case),
                **verdict,
            }
        )

    unfaithful = sum(1 for c in judged if not c["faithful"])
    summary = {
        "agreement": f"{agree}/{len(judged)}",
        "unfaithful_caught": f"{caught}/{unfaithful}",
        "false_alarms": f"{false_alarms}/{len(judged) - unfaithful}",
        "no_verdict": silent,
        "not_run": not_run,
    }
    print(f"\nSummary: {summary}")
    save(
        out,
        {
            "judge": model,
            "judge_hash": judge_hash(model),
            "split": split,
            "summary": summary,
            "results": results,
        },
    )
    if error:
        raise error


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=JUDGE_MODEL)
    parser.add_argument("--split", choices=["dev", "holdout", "all"], required=True)
    parser.add_argument("--history-only", action="store_true")
    parser.add_argument("--max-usd", type=usd)
    args = parser.parse_args()
    asyncio.run(main(args.model, args.history_only, args.split, args.max_usd))
