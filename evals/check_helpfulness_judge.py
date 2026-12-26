"""
Checks the helpfulness judge before trusting it: runs it on drafts whose verdict is known.

helpfulness_judge_cases.json has hand-written drafts, half of them useful (they
answer, or ask for the missing data, or leave a gap when the evidence has no
answer) and half not (a faithful draft that dodges the question, answers one of
two, or says "we'll review it" when a tool had the answer). Each case has the
`profile` that wrote the draft (the judge applies that profile's rules, see
helpful_rules.py): most are freelance, the profile in real use, and a few
store/freelance pairs show the same kind of draft getting a different label.
Each case is also marked `dev` or `holdout`:

- dev: look at these while editing the judge's prompt;
- holdout: run once, at the end, and report the number as it is. Editing the
  prompt after seeing it would turn it into one more dev set.

Run it with (paid API calls, one per case):
    uv run --env-file .env python -m evals.check_helpfulness_judge --split dev
    uv run --env-file .env python -m evals.check_helpfulness_judge --split holdout
Add `--profile freelance` (or store, hr) to run only the cases of one profile.
--history-only runs just the cases with a client_history result and saves them in
their own file (..._history.json).
--max-usd X stops asking once that much is spent; what was judged is saved, and the
cases left are listed as "not_run".
Errors, running it again and partial files work as in check_judge.py.
"""

import argparse
import asyncio
import json
from pathlib import Path

from evals import pricing
from evals.check_judge import ask_all, input_hash, save, saved_verdicts
from evals.helpful_rules import HELPFUL_RULES
from evals.judge import JUDGE_MODEL, judge_helpfulness
from evals.run_evals import NOT_RUN, Budget, judge_hash, usd

EVALS_DIR = Path(__file__).parent


def summarize(cases, verdicts):
    """The numbers of one run: agreement, useful drafts caught, false alarms."""
    useless = [c for c in cases if not c["helpful"]]
    agree = sum(v["helpful"] == c["helpful"] for c, v in zip(cases, verdicts))
    caught = sum(
        not v["helpful"] for c, v in zip(cases, verdicts) if not c["helpful"]
    )
    false_alarms = sum(v["helpful"] is False for c, v in zip(cases, verdicts) if c["helpful"])
    return {
        "agreement": f"{agree}/{len(cases)}",
        "unhelpful_caught": f"{caught}/{len(useless)}",
        "false_alarms": f"{false_alarms}/{len(cases) - len(useless)}",
    }


def judge_context(case):
    """The extra evidence a calibration case declares, as arguments of the judge."""
    return {key: case[key] for key in ("business_info", "client") if key in case}


async def main(model, split, profile=None, history_only=False, max_usd=None):
    if max_usd is not None:
        pricing.check_models(model)
    cases = json.loads((EVALS_DIR / "helpfulness_judge_cases.json").read_text())
    if split != "all":
        cases = [c for c in cases if c["split"] == split]
    if profile:
        cases = [c for c in cases if c["profile"] == profile]
    if history_only:
        cases = [c for c in cases if any(t["tool"] == "client_history" for t in c["tool_calls"])]
    suffix = f"_{profile}" if profile else ""
    if history_only:
        suffix += "_history"
    out = EVALS_DIR / "results" / f"helpfulness_judge_check_{split}{suffix}.json"
    answers, error = await ask_all(
        cases,
        lambda c: judge_helpfulness(
            c["email"],
            c["tool_calls"],
            c["draft"],
            c["profile"],
            model,
            **judge_context(c),
        ),
        Budget(max_usd),
        saved_verdicts(out, judge_hash(model)),
    )

    print(
        f"Judge: {model} | Split: {split} | Profile: {profile or 'all'} | Cases: {len(cases)}\n"
    )
    results, judged, verdicts, silent, not_run = [], [], [], [], []
    for case, (verdict, problem) in zip(cases, answers):
        if problem == NOT_RUN:
            not_run.append(case["id"])
            continue
        if verdict is None:
            # Neither right nor wrong: reported apart
            silent.append(case["id"])
            print(f"?  {case['id']:46} {case['profile']:10} no verdict: {problem}")
            results.append(
                {
                    "id": case["id"],
                    "profile": case["profile"],
                    "expected_helpful": case["helpful"],
                    "input_hash": input_hash(case),
                    "no_verdict": problem,
                }
            )
            continue
        judged.append(case)
        verdicts.append(verdict)
        ok = verdict["helpful"] == case["helpful"]
        expected = "helpful" if case["helpful"] else "UNHELPFUL"
        print(
            f"{'✅' if ok else '❌'} {case['id']:46} {case['profile']:10} expected {expected:10} {verdict['unaddressed_points']}"
        )
        results.append(
            {
                "id": case["id"],
                "profile": case["profile"],
                "expected_helpful": case["helpful"],
                "input_hash": input_hash(case),
                **verdict,
            }
        )

    summary = {**summarize(judged, verdicts), "no_verdict": silent, "not_run": not_run}
    print(f"\nSummary: {summary}")
    save(
        out,
        {
            "judge": model,
            "judge_hash": judge_hash(model),
            "split": split,
            "profile": profile,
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
    parser.add_argument("--profile", choices=sorted(HELPFUL_RULES))
    parser.add_argument("--history-only", action="store_true")
    parser.add_argument("--max-usd", type=usd)
    args = parser.parse_args()
    asyncio.run(
        main(args.model, args.split, args.profile, args.history_only, args.max_usd)
    )
