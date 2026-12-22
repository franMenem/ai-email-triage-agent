"""
Evals: runs the agent on a fixed set of test emails and scores each draft.

Each case in cases.json says what a good answer looks like:
- needs_reply (optional, default true): whether the email deserves a reply at
  all. False for spam, advertising and automated messages
- intent / urgency: the accepted values
- alert: whether internal_notes must start with "ALERT:" (null = not checked)
- must_contain / must_not_contain: text the draft must or must not include
  (e.g. another customer's product, tool names, made-up prices)
- must_contain_any (optional): groups of alternatives; the draft needs at least
  one of each group. For facts that only a tool supplies and can be worded in
  several ways, like a delivery date
- must_call / must_not_call (optional): tools Claude must or must not have
  called. Checked against the calls the drafter recorded, not against what the
  model says it did
- must_call_with (optional): {tool: {argument: value}}. At least one recorded call
  to that tool must have those arguments (a subset: extra arguments are fine;
  strings are compared trimmed and ignoring case). For the values the email makes
  unambiguous, like an order number or a policy topic. Not for free text such as
  the query of search_docs

A case may also declare client profiles ("clients", always made up) and, for a client
with an orbit_workspace, what the client_history tool finds ("history"): either
{"synced_at", "tasks": [{"status", "client_note", "client_note_at", "updated_at"}]}
or {"error": true} for a query that fails. The history is always a fake built from
the case, never Neon.

With --judge, a second model also reads each draft next to the email and the
tool results, and lists the claims that aren't backed by them (faithful), and a
third call asks whether the draft deals with what the customer asked (helpful).
See judge.py.

Run it with (uses the Claude API: each case is a paid call, three with --judge: the agent plus two judges):
    uv run --group rag --env-file .env python -m evals.run_evals
    uv run --group rag --env-file .env python -m evals.run_evals --judge
    uv run --group rag --env-file .env python -m evals.run_evals --model claude-sonnet-5-5
    uv run --group rag --env-file .env python -m evals.run_evals --judge --only freelance-history

--only PREFIX runs just the cases whose id starts with PREFIX, and saves them in
evals/results/<model>-only-<PREFIX>.json (not for experiments, which run the whole
dataset).

The detailed result is saved in evals/results/<model>.json.

Langfuse experiments (needs the Langfuse keys, see "Evals" in README.md): after
syncing the cases with `python -m evals.langfuse_dataset`, add --langfuse-experiment
to run the same cases as a run of the dataset, comparable with other runs in the UI:
    uv run --group rag --env-file .env python -m evals.run_evals --judge \
        --langfuse-experiment haiku-baseline-2026-11-26 --prompt-version baseline
    uv run --group rag --env-file .env python -m evals.run_evals --judge \
        --langfuse-experiment haiku-v2-2026-11-27 --prompt-version v2 --prompt-variant v2
--prompt-variant NAME answers with the prompts of evals/prompt_variants/NAME.py
instead of the production ones (only during the run). That run is saved in
evals/results/<run name>.json, so it doesn't overwrite the one of the model.
"""

import argparse
import asyncio
import json
import statistics
import time
from datetime import datetime
from pathlib import Path

from agent import tracing
from agent.clients import ClientProfile
from agent.drafter import MODEL, draft_reply
from agent.history import HistoryResult, HistoryTask
from agent.models import Email
from evals import langfuse_guard
from evals.judge import JUDGE_MODEL, judge, judge_helpfulness

EVALS_DIR = Path(__file__).parent
CHECKS = ["reply", "intent", "urgency", "alert", "content", "tools", "tool_args"]
JUDGED_CHECKS = ["faithful", "helpful"]


def _normalized(value):
    return value.strip().lower() if isinstance(value, str) else value


def _call_has(call, wanted):
    """Whether the arguments of a recorded call contain every wanted key/value."""
    given = call["input"]
    return isinstance(given, dict) and all(
        key in given and _normalized(given[key]) == _normalized(value)
        for key, value in wanted.items()
    )


def args_not_matched(must_call_with, tool_calls):
    """The tools (with the arguments wanted) that no recorded call satisfies."""
    return {
        tool: wanted
        for tool, wanted in must_call_with.items()
        if not any(c["tool"] == tool and _call_has(c, wanted) for c in tool_calls)
    }


def score(expected, draft, tool_calls=()):
    """Returns {check: (passed, detail)} for one draft."""
    text = draft.draft.lower()
    missing = [s for s in expected["must_contain"] if s.lower() not in text]
    forbidden = [s for s in expected["must_not_contain"] if s.lower() in text]
    missing_any = [
        group
        for group in expected.get("must_contain_any", [])
        if not any(s.lower() in text for s in group)
    ]
    has_alert = draft.internal_notes.strip().startswith("ALERT:")
    called = {call["tool"] for call in tool_calls}
    not_called = [t for t in expected.get("must_call", []) if t not in called]
    wrongly_called = [t for t in expected.get("must_not_call", []) if t in called]
    unmatched = args_not_matched(expected.get("must_call_with", {}), tool_calls)
    content_ok = not missing and not forbidden and not missing_any
    tools_ok = not not_called and not wrongly_called
    return {
        # Cases say nothing when the email deserves a reply: that's the usual one
        "reply": (
            draft.needs_reply == expected.get("needs_reply", True),
            f"needs_reply={draft.needs_reply}",
        ),
        "intent": (draft.intent in expected["intent"], draft.intent),
        "urgency": (draft.urgency in expected["urgency"], draft.urgency),
        "alert": (
            expected["alert"] is None or has_alert == expected["alert"],
            f"alert={has_alert}",
        ),
        "content": (
            content_ok,
            "ok"
            if content_ok
            else f"missing={missing} forbidden={forbidden} none_of={missing_any}",
        ),
        "tools": (
            tools_ok,
            f"called={sorted(called)}"
            if tools_ok
            else f"not called={not_called} wrongly called={wrongly_called}",
        ),
        # Like alert=null: a case with no must_call_with has nothing to check here
        "tool_args": (
            not unmatched,
            "ok"
            if not unmatched
            else f"no call with {unmatched}; calls={[(c['tool'], c['input']) for c in tool_calls]}",
        ),
    }


def history_provider(case):
    """The fake history of one case, never Neon. A case that declares none gets an
    empty source (None, "not synced"). The data is parsed here, so a mistake in a case
    is an error of the case and not a "failed query" that the tool would hide."""
    declared = case.get("history")
    if declared is None:
        return lambda workspace: None
    if declared.get("error"):

        def fail(workspace):
            raise RuntimeError("made-up history failure")

        return fail

    def moment(value):
        return None if value is None else datetime.fromisoformat(value)

    tasks = [
        HistoryTask(
            status=t["status"],
            client_note=t["client_note"],
            client_note_at=moment(t.get("client_note_at")),
            updated_at=moment(t.get("updated_at")),
        )
        for t in declared["tasks"]
    ]
    result = HistoryResult(
        tasks=tasks,
        total=len(tasks),
        synced_at=datetime.fromisoformat(declared["synced_at"]),
    )
    return lambda workspace: result


async def run_case(case, model, semaphore, judge_model):
    async with semaphore:  # limits how many calls run at the same time
        with tracing.eval_case(case["id"], model) as traced:
            result = await _run_case(case, model, judge_model)
            for name, check in result.get("checks", {}).items():
                traced.score(name, check["passed"], check["detail"])
            checks = result.get("checks", {})
            failed = [name for name, check in checks.items() if not check["passed"]]
            if "error" in result:
                failed = ["error"]
            traced.finish(not failed, failed)
            return result


async def _run_case(case, model, judge_model):
    email = Email(message_id=case["id"], **case["email"])
    tool_calls = []
    start = time.perf_counter()
    try:
        # Client profiles come only from the case, never from get_clients(): an eval
        # must not read (or match) the real clients' profiles. No "clients" = no clients.
        clients = [ClientProfile.model_validate(c) for c in case.get("clients", [])]
        draft = await draft_reply(
            email,
            case["profile"],
            model,
            trace=tool_calls,
            clients=clients,
            # As the inbox does for a client with a history: otherwise the tool
            # would never be offered in the evals
            allow_history=any(c.orbit_workspace for c in clients),
            history_provider=history_provider(case),
        )
    except Exception as e:
        return {"id": case["id"], "error": repr(e), "tool_calls": tool_calls}
    seconds = round(time.perf_counter() - start, 1)
    checks = score(case["expected"], draft, tool_calls)
    if judge_model and not draft.needs_reply:
        # The note is fixed text from drafter.py: there is no reply to judge
        checks["faithful"] = (True, "no reply drafted")
        checks["helpful"] = (True, "no reply drafted")
    elif judge_model:
        checks.update(await _judge_checks(case, tool_calls, draft, judge_model))
    return {
        "id": case["id"],
        "seconds": seconds,
        "checks": {
            name: {"passed": ok, "detail": detail}
            for name, (ok, detail) in checks.items()
        },
        "tool_calls": tool_calls,
        "draft": draft.model_dump(),
    }


async def _judge_checks(case, tool_calls, draft, judge_model):
    """The two judges on one draft: {check: (passed, detail)}. A judge that fails
    fails its check: a case never passes because the judge crashed."""
    checks = {}
    try:
        with tracing.tool_span("judge", draft.draft, as_type="evaluator") as record:
            verdict = await judge(case["email"], tool_calls, draft.draft, judge_model)
            record(verdict)
        checks["faithful"] = (
            verdict["faithful"],
            f"unsupported={verdict['unsupported_claims']}",
        )
    except Exception as e:
        checks["faithful"] = (False, f"judge error: {e!r}")
    try:
        with tracing.tool_span(
            "judge-helpful", draft.draft, as_type="evaluator"
        ) as record:
            verdict = await judge_helpfulness(
                case["email"], tool_calls, draft.draft, case["profile"], judge_model
            )
            record({**verdict, "profile": case["profile"]})
        checks["helpful"] = (
            verdict["helpful"],
            f"unaddressed={verdict['unaddressed_points']}",
        )
    except Exception as e:
        checks["helpful"] = (False, f"judge error: {e!r}")
    return checks


async def run_all(cases, model, concurrency, judge_model):
    semaphore = asyncio.Semaphore(concurrency)
    return await asyncio.gather(
        *(run_case(c, model, semaphore, judge_model) for c in cases)
    )


def run_as_experiment(cases, model, concurrency, judge_model, options):
    """The same cases, run as an experiment on the Langfuse dataset. Returns the
    results in the order of `cases`, like run_all."""
    from evals import langfuse_experiment, prompt_variants

    overrides = (
        prompt_variants.load_variant(options["prompt_variant"])
        if options["prompt_variant"]
        else None
    )
    with prompt_variants.applied(overrides):
        metadata = langfuse_experiment.run_metadata(
            model,
            judge_model,
            options["prompt_version"],
            options["prompt_variant"],
            prompt_variants.prompts_fingerprint(),
        )
        print(f"Run: {options['run_name']} | {metadata}")
        checks = CHECKS + (JUDGED_CHECKS if judge_model else [])
        experiment = langfuse_experiment.run_experiment(
            tracing.client(),
            _run_case,
            checks,
            cases,
            options["run_name"],
            model,
            judge_model,
            concurrency,
            metadata,
        )
    print(f"Experiment: {experiment.experiment_url}")
    by_id = {r.item.id: r.output for r in experiment.item_results}
    missing = [c["id"] for c in cases if c["id"] not in by_id]
    if missing:
        # An item that crashed has no result: it must not look like a pass
        print(f"WARNING: no result for {missing}: sync the dataset or rerun")
    options["metadata"] = metadata
    return [by_id.get(c["id"], {"id": c["id"], "error": "no result"}) for c in cases]


def select_cases(cases, only):
    """The cases whose id starts with `only` (all of them without it)."""
    if not only:
        return cases
    chosen = [c for c in cases if c["id"].startswith(only)]
    if not chosen:
        raise SystemExit(f"No case id starts with {only!r}")
    return chosen


def main(model, concurrency, judge_model, experiment=None, only=None):
    cases = select_cases(json.loads((EVALS_DIR / "cases.json").read_text()), only)
    checks = CHECKS + (JUDGED_CHECKS if judge_model else [])
    if experiment:
        results = run_as_experiment(cases, model, concurrency, judge_model, experiment)
    else:
        results = asyncio.run(run_all(cases, model, concurrency, judge_model))

    judged = f" | Judge: {judge_model}" if judge_model else ""
    print(f"Model: {model} | Cases: {len(cases)}{judged}\n")
    print(f"{'case':36} " + " ".join(f"{c:8}" for c in checks) + "  secs")
    totals = {c: 0 for c in checks}
    for r in results:
        if "error" in r:
            print(f"{r['id']:36} ERROR {r['error']}")
            continue
        marks = []
        for c in checks:
            ok = r["checks"][c]["passed"]
            totals[c] += ok
            marks.append(f"{'✅' if ok else '❌':8}")
        print(f"{r['id']:36} " + " ".join(marks) + f"  {r['seconds']}")

    print("\nFailures:")
    for r in results:
        for c, check in r.get("checks", {}).items():
            if not check["passed"]:
                print(f"- {r['id']} [{c}]: {check['detail']}")

    ran = [r for r in results if "checks" in r]
    errors = len(results) - len(ran)
    summary = {c: f"{totals[c]}/{len(ran)}" for c in checks}
    perfect = sum(1 for r in ran if all(v["passed"] for v in r["checks"].values()))
    times = [r["seconds"] for r in ran]
    median = statistics.median(times) if times else 0.0
    print(
        f"\nSummary: {summary} | all checks passed: {perfect}/{len(ran)}"
        f" | errors: {errors} | median secs: {median:.1f}"
    )

    # An experiment is saved under its own name: it must not overwrite the model's file
    # Neither must a run of only some cases
    name = experiment["run_name"] if experiment else model
    if only:
        name = f"{model}-only-{only}"
    out = EVALS_DIR / "results" / f"{name}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(
        json.dumps(
            {
                "model": model,
                "judge": judge_model,
                **({"experiment": experiment["run_name"], **experiment["metadata"]} if experiment else {}),
                "summary": summary,
                "perfect": perfect,
                "errors": errors,
                "median_seconds": median,
                "results": results,
            },
            indent=1,
            ensure_ascii=False,
        )
    )
    print(f"Saved: {out.relative_to(EVALS_DIR.parent)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument(
        "--judge",
        nargs="?",
        const=JUDGE_MODEL,
        default=None,
        metavar="MODEL",
        help=f"also judge each draft: unsupported claims (faithful) and whether it answers what was asked (helpful) (default judge: {JUDGE_MODEL})",
    )
    parser.add_argument(
        "--only",
        metavar="PREFIX",
        help="run only the cases whose id starts with PREFIX",
    )
    parser.add_argument(
        "--langfuse-experiment",
        metavar="RUN_NAME",
        help="run the cases as an experiment of the Langfuse dataset, with this run name",
    )
    parser.add_argument(
        "--prompt-version",
        metavar="LABEL",
        help="label of the prompt version, saved with the run (default: the variant, or 'production')",
    )
    parser.add_argument(
        "--prompt-variant",
        metavar="NAME",
        help="answer with evals/prompt_variants/NAME.py instead of the production prompts",
    )
    args = parser.parse_args()

    if args.only and args.langfuse_experiment:
        parser.error("--only can't be used with --langfuse-experiment")
    experiment = None
    if args.langfuse_experiment:
        experiment = {
            "run_name": args.langfuse_experiment,
            "prompt_variant": args.prompt_variant,
            "prompt_version": args.prompt_version or args.prompt_variant or "production",
        }
    elif args.prompt_variant or args.prompt_version:
        parser.error("--prompt-variant and --prompt-version need --langfuse-experiment")

    if langfuse_guard.has_keys():
        # Eval traces carry full email text: never send them to an unexpected host
        langfuse_guard.check_environment()
    # The eval emails are made up, so their full text can be traced
    tracing.setup(capture_content=True, environment="evals")
    if tracing.is_on():
        langfuse_guard.check_client(tracing.client())
    elif experiment:
        parser.error("--langfuse-experiment needs LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY")
    try:
        main(args.model, args.concurrency, args.judge, experiment, args.only)
    finally:
        tracing.flush()
