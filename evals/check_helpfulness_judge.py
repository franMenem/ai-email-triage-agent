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
"""

import argparse
import asyncio
import json
from pathlib import Path

from evals.check_judge import ask_twice
from evals.helpful_rules import HELPFUL_RULES
from evals.judge import JUDGE_MODEL, judge_helpfulness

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


async def main(model, split, profile=None, history_only=False):
    cases = json.loads((EVALS_DIR / "helpfulness_judge_cases.json").read_text())
    if split != "all":
        cases = [c for c in cases if c["split"] == split]
    if profile:
        cases = [c for c in cases if c["profile"] == profile]
    if history_only:
        cases = [c for c in cases if any(t["tool"] == "client_history" for t in c["tool_calls"])]
    answers = await asyncio.gather(
        *(
            ask_twice(
                lambda c=c: judge_helpfulness(
                    c["email"],
                    c["tool_calls"],
                    c["draft"],
                    c["profile"],
                    model,
                    **judge_context(c),
                )
            )
            for c in cases
        )
    )

    print(
        f"Judge: {model} | Split: {split} | Profile: {profile or 'all'} | Cases: {len(cases)}\n"
    )
    results, judged, verdicts, silent = [], [], [], []
    for case, (verdict, problem) in zip(cases, answers):
        if verdict is None:
            # Neither right nor wrong: reported apart
            silent.append(case["id"])
            print(f"?  {case['id']:46} {case['profile']:10} no verdict: {problem}")
            results.append(
                {
                    "id": case["id"],
                    "profile": case["profile"],
                    "expected_helpful": case["helpful"],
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
                **verdict,
            }
        )

    summary = {**summarize(judged, verdicts), "no_verdict": silent}
    print(f"\nSummary: {summary}")
    suffix = f"_{profile}" if profile else ""
    if history_only:
        suffix += "_history"
    out = EVALS_DIR / "results" / f"helpfulness_judge_check_{split}{suffix}.json"
    out.write_text(
        json.dumps(
            {
                "judge": model,
                "split": split,
                "profile": profile,
                "summary": summary,
                "results": results,
            },
            indent=1,
            ensure_ascii=False,
        )
    )
    print(f"Saved: {out.relative_to(EVALS_DIR.parent)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=JUDGE_MODEL)
    parser.add_argument("--split", choices=["dev", "holdout", "all"], required=True)
    parser.add_argument("--profile", choices=sorted(HELPFUL_RULES))
    parser.add_argument("--history-only", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.model, args.split, args.profile, args.history_only))
