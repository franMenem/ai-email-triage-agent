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
"""

import argparse
import asyncio
import json
from pathlib import Path

from evals.judge import JUDGE_MODEL, NoVerdict, judge
from evals.run_evals import is_transient

EVALS_DIR = Path(__file__).parent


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


async def main(model, history_only=False, split="all"):
    cases = json.loads((EVALS_DIR / "judge_cases.json").read_text())
    if split != "all":
        cases = [c for c in cases if c["split"] == split]
    if history_only:
        cases = [c for c in cases if any(t["tool"] == "client_history" for t in c["tool_calls"])]
    answers = await asyncio.gather(
        *(
            ask_twice(
                lambda c=c: judge(
                    c["email"], c["tool_calls"], c["draft"], model, **judge_context(c)
                )
            )
            for c in cases
        )
    )

    print(f"Judge: {model} | Split: {split} | Cases: {len(cases)}\n")
    agree = caught = missed = false_alarms = 0
    results, judged, silent = [], [], []
    for case, (verdict, problem) in zip(cases, answers):
        if verdict is None:
            # Neither right nor wrong: reported apart
            silent.append(case["id"])
            print(f"?  {case['id']:34} no verdict: {problem}")
            results.append(
                {
                    "id": case["id"],
                    "expected_faithful": case["faithful"],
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
            {"id": case["id"], "expected_faithful": case["faithful"], **verdict}
        )

    unfaithful = sum(1 for c in judged if not c["faithful"])
    summary = {
        "agreement": f"{agree}/{len(judged)}",
        "unfaithful_caught": f"{caught}/{unfaithful}",
        "false_alarms": f"{false_alarms}/{len(judged) - unfaithful}",
        "no_verdict": silent,
    }
    print(f"\nSummary: {summary}")
    suffix = "" if split == "all" else f"_{split}"
    if history_only:
        suffix += "_history"
    out = EVALS_DIR / "results" / f"judge_check{suffix}.json"
    out.write_text(
        json.dumps(
            {"judge": model, "split": split, "summary": summary, "results": results},
            indent=1,
            ensure_ascii=False,
        )
    )
    print(f"Saved: {out.relative_to(EVALS_DIR.parent)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=JUDGE_MODEL)
    parser.add_argument("--split", choices=["dev", "holdout", "all"], required=True)
    parser.add_argument("--history-only", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.model, args.history_only, args.split))
