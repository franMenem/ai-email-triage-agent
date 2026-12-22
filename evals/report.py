"""
One page about a group of runs, in plain words, to hand to whoever owns the emails:
how many cases, what passed, what failed and what was not measured. No network.

    uv run python -m evals.report acme --dir ~/acme-evals/results

It prints Markdown. Unlike compare.py it accepts an incomplete group, and says so.
"""

import argparse
import json
from pathlib import Path

from evals.rescore import group_files
from evals.scoring import CHECKS, JUDGED_CHECKS, outcome

PLAIN = {
    "reply": "Decided correctly whether the email needed a reply",
    "intent": "Understood what the email asks for",
    "urgency": "Rated how urgent it is",
    "alert": "Raised a warning when it had to, and only then",
    "content": "The draft says what it must and nothing it must not",
    "tools": "Looked up what it had to, and nothing else",
    "tool_args": "Looked it up with the right values",
    "faithful": "States only what it can back (judged by a second model)",
    "helpful": "Answers everything that was asked (judged by a second model)",
}
DETAIL_LIMIT = 200


def load_runs(directory, name):
    paths = group_files(directory, name)
    if not paths:
        raise SystemExit(f"No runs of {name!r} in {directory}")
    runs = [json.loads(path.read_text()) for path in paths]
    for path, run in zip(paths, runs):
        if run.get("fingerprints") != runs[0].get("fingerprints"):
            raise SystemExit(f"{path.name} isn't the same as {paths[0].name}")
    return runs


def _attempts(runs, check):
    """{case: [(outcome, detail) of each run that has the case]}."""
    found = {}
    for run in runs:
        for result in run["results"]:
            one = result["checks"].get(check)
            if one:
                found.setdefault(result["id"], []).append((outcome(one), one["detail"]))
    return found


def _listed(ids):
    return ", ".join(f"`{i}`" for i in ids)


def report(name, runs):
    cases = runs[0]["cases"]
    critical = {r["id"] for run in runs for r in run["results"] if r.get("critical")}
    judge = runs[0]["judge"]
    asked = max(run.get("repeat", 1) for run in runs)
    rows, failures, not_measured = [], [], []
    for check in CHECKS + (JUDGED_CHECKS if judge else []):
        passed = total = measured = 0
        failed, silent, skipped = [], [], []
        for case_id, attempts in _attempts(runs, check).items():
            outcomes = [o for o, _ in attempts]
            verdicts = [o for o in outcomes if o in ("pass", "fail")]
            passed += verdicts.count("pass")
            total += len(verdicts)
            measured += bool(verdicts)
            if "fail" in outcomes:
                detail = next(d for o, d in attempts if o == "fail")
                detail = " ".join(str(detail).split())[:DETAIL_LIMIT]
                mark = " (critical)" if case_id in critical else ""
                failed.append(
                    (
                        case_id not in critical,
                        case_id,
                        f"- `{case_id}`{mark}: {outcomes.count('fail')} of "
                        f"{len(verdicts)}. {detail}",
                    )
                )
            if "unknown" in outcomes:
                silent.append(case_id)
            if set(outcomes) == {"na"}:
                skipped.append(case_id)
        rate = f"{100 * passed / total:.0f}%" if total else "-"
        rows.append(f"| {PLAIN[check]} | {passed} of {total} | {rate} | {measured} |")
        if failed:
            failures += ["", f"### {PLAIN[check]}", ""]
            failures += [line for *_, line in sorted(failed)]
        if silent:
            not_measured.append(
                f"- {PLAIN[check]}: no verdict at least once in {_listed(silent)}"
            )
        if skipped:
            not_measured.append(
                f"- {PLAIN[check]}: did not apply to {len(skipped)} of the cases"
            )
    for run in runs:
        done = {r["id"] for r in run["results"]}
        missing = [i for i in cases if i not in done]
        if missing:
            not_measured.append(f"- Run {run['run']} did not finish {_listed(missing)}")
        elif not run["complete"]:
            not_measured.append(f"- Run {run['run']} is waiting for a judge")
    if len(runs) < asked:
        not_measured.append(f"- Only {len(runs)} of the {asked} runs asked for exist")
    if not judge:
        not_measured.append(
            "- No judge: whether drafts make things up or leave questions unanswered"
        )
    lines = [
        f"# Eval report: {name}",
        "",
        f"- Cases: {len(cases)} ({len(critical)} critical), each run {len(runs)} time(s)",
        f"- Model that wrote the drafts: {runs[0]['model']}",
        f"- Model that judged them: {judge or 'none'}",
        "",
        "## Results",
        "",
        "Passed counts every attempt: one case in one run.",
        "",
        "| What was checked | Passed | Rate | Cases |",
        "|---|---|---|---|",
        *rows,
        "",
        "## Failures",
        *(failures or ["", "None."]),
        "",
        "## Not measured",
        "",
        *not_measured,
        "- The tone and style of the drafts",
        "- The text check looks for words, not for meaning",
        "- Emails unlike these cases",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("group")
    parser.add_argument("--dir", default=Path(__file__).parent / "results")
    args = parser.parse_args(argv)
    print(report(args.group, load_runs(args.dir, args.group)), end="")


if __name__ == "__main__":
    main()
