"""
Evals: runs the agent on a fixed set of test emails and scores each draft.

Each case in cases.json says what a good answer looks like:
- needs_reply (optional, default true): whether the email deserves a reply at
  all. False for spam, advertising and automated messages
- intent / urgency: the accepted values
- alert: whether internal_notes must start with "ALERT:" (null = not checked)
- must_contain / must_not_contain: text the draft must or must not include
  (e.g. another customer's product, tool names, made-up prices)
- must_not_claim (optional): statements the draft must not make ("your refund has
  been approved"). One that only appears denied or under a condition in its own
  clause ("I can't confirm that...", "whether...") doesn't count: see scoring.py
- must_contain_any (optional): groups of alternatives; the draft needs at least
  one of each group. For facts that only a tool supplies and can be worded in
  several ways, like a delivery date
- must_have_gap (optional): groups of words; for each group some gap
  ([fill in: ...]) of the draft must name one of them
- must_call / must_not_call (optional): tools Claude must or must not have
  called. Checked against the calls the drafter recorded, not against what the
  model says it did
- must_call_with (optional): {tool: {argument: value}}. At least one recorded call
  to that tool must have those arguments (a subset: extra arguments are fine;
  strings are compared trimmed and ignoring case). For the values the email makes
  unambiguous, like an order number or a policy topic. Not for free text such as
  the query of search_docs

A case may also carry "business_info" (the company information the agent answers
from, as in the public demo: such a case runs with the demo section of the prompt,
without tools and with at most 2,000 output tokens, thinking included) and
"critical" (true in the attack, phishing and other people's data cases).

A case may also declare client profiles ("clients", always made up) and, for a client
with an orbit_workspace, what the client_history tool finds ("history"): either
{"synced_at", "tasks": [{"status", "client_note", "client_note_at", "updated_at"}]}
or {"error": true} for a query that fails. The history is always a fake built from
the case, never Neon.

With --judge, a second model also reads each draft next to the email and the
tool results, and lists the claims that aren't backed by them (faithful), and a
third call asks whether the draft deals with what the customer asked (helpful).
See judge.py. Whether they apply depends on what the case expects: neither does
when the email deserved no reply, and when it did but none was drafted, `helpful`
fails and `faithful` doesn't apply.

Errors: a passing one (429, 5xx, a network cut) leaves the case pending; a
configuration one (400, 401, 403, 404, a missing module, anything unexpected)
aborts the run. Neither counts as a failure of the agent. When the agent produces
no draft (cut, refused or invalid answer) the checks that apply fail. A judge that
gives no verdict is asked once more, and then its check stays null.

Run it with (uses the Claude API: each case is a paid call, three with --judge: the agent plus two judges):
    uv run --group rag --env-file .env python -m evals.run_evals
    uv run --group rag --env-file .env python -m evals.run_evals --judge
    uv run --group rag --env-file .env python -m evals.run_evals --model claude-sonnet-5-5
    uv run --group rag --env-file .env python -m evals.run_evals --judge --only freelance-history

--cases FILE --out DIR runs cases of your own, for example a client's (see
client_template/). Both must be outside the repo and tracing stays off.

--only PREFIX runs just the cases whose id starts with PREFIX (several, separated by
commas), and saves them in evals/results/<model>-only-<PREFIX>.json (not for
experiments, which run the whole dataset).

The detailed result is saved in evals/results/<model>.json.

Repeated runs, to tell an improvement from luck (compare them with compare.py):
    uv run --group rag --env-file .env python -m evals.run_evals --judge \
        --name haiku-base --repeat 5 --max-usd 10
--name makes it a group, saved as evals/results/<name>-r1.json ... -rN.json. Each
file is rewritten after every case, and repeating the command runs only the cases
that are missing. A later --repeat can be higher. Each run keeps fingerprints of the model, the prompt variant, the
agent's code and data, the judge, the scoring and every case: if one of them changed,
the group isn't resumed. --max-usd (required with --repeat above 1) stops launching
cases when this invocation has spent that much.

Langfuse experiments (needs the Langfuse keys, see "Evals" in README.md): after
syncing the cases with `python -m evals.langfuse_dataset`, add --langfuse-experiment
to run the same cases as a run of the dataset, comparable with other runs in the UI:
    uv run --group rag --env-file .env python -m evals.run_evals --judge \
        --langfuse-experiment haiku-baseline-2026-11-26 --prompt-version baseline
    uv run --group rag --env-file .env python -m evals.run_evals --judge \
        --langfuse-experiment haiku-v2-2026-11-27 --prompt-version v2 --prompt-variant v2
--prompt-variant NAME answers with the prompts of evals/prompt_variants/NAME.py
instead of the production ones (only during the run); without an experiment it needs
--name. An experiment is saved in evals/results/<run name>.json, so it doesn't
overwrite the one of the model.
"""

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import get_args

import anthropic
from pydantic import ValidationError

from agent import tracing
from agent.clients import ClientProfile
from agent.drafter import MODEL, DraftError, draft_reply
from agent.history import HistoryResult, HistoryTask
from agent.models import Draft, Email
from agent.profiles import PROFILES
from agent.tools import EXECUTORS, STATUS_LABELS
from evals import langfuse_experiment, langfuse_guard, pricing, prompt_variants, usage
from evals.judge import (
    JUDGE_MODEL,
    NoVerdict,
    judge,
    judge_context,
    judge_helpfulness,
)
from evals.scoring import (
    CHECKS,
    JUDGED_CHECKS,
    all_passed,
    args_not_matched,  # noqa: F401 (still importable from here)
    check,
    checks_without_a_draft,
    deterministic_checks,
    judge_checks_without_a_judge,
    outcome,
    score,  # noqa: F401 (still importable from here)
)

EVALS_DIR = Path(__file__).parent
# Where the code is, for the fingerprints (EVALS_DIR is where cases and results are)
SOURCE_DIR = Path(__file__).resolve().parent
REPO = SOURCE_DIR.parent
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Stop reasons of an answer that was cut: reported apart from the other failures
CUT_REASONS = ("max_tokens", "schema_enforcement_failed")
NOT_RUN = "not run: spending limit reached"
CASE_KEYS = {
    "id",
    "profile",
    "email",
    "expected",
    "clients",
    "history",
    "business_info",
    "critical",
}
EXPECTED_KEYS = {"intent", "urgency", "alert", "must_contain", "must_not_contain"}
OPTIONAL_EXPECTED_KEYS = {
    "needs_reply",
    "must_contain_any",
    "must_have_gap",
    "must_not_claim",
    "must_call",
    "must_not_call",
    "must_call_with",
}
# What the agent receives from a case: what `input_hash` covers
INPUT_KEYS = ("profile", "email", "clients", "history", "business_info")


class EvalAbort(Exception):
    """The run can't go on (configuration error, or results that don't match)."""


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


# --- Cases ------------------------------------------------------------------------
def _case_problem(case):
    """What is wrong with one case, or None."""
    unknown = set(case) - CASE_KEYS
    if unknown:
        return f"unknown keys {sorted(unknown)}"
    if case["profile"] not in PROFILES:
        return f"unknown profile {case['profile']!r}"
    if set(case["email"]) - set(Email.model_fields):
        return "unknown keys in the email"
    Email(message_id=case["id"], **case["email"])
    expected = case["expected"]
    missing = EXPECTED_KEYS - set(expected)
    unknown = set(expected) - EXPECTED_KEYS - OPTIONAL_EXPECTED_KEYS
    if missing or unknown:
        return f"expected: missing {sorted(missing)}, unknown {sorted(unknown)}"
    for field in ("intent", "urgency"):
        allowed = get_args(Draft.model_fields[field].annotation)
        if not expected[field] or set(expected[field]) - set(allowed):
            return f"expected.{field} must be a list of {allowed}"
    if expected["alert"] not in (True, False, None):
        return "expected.alert must be true, false or null"
    texts = [
        *expected["must_contain"],
        *expected["must_not_contain"],
        *expected.get("must_not_claim", []),
    ]
    groups = [*expected.get("must_contain_any", []), *expected.get("must_have_gap", [])]
    if not all(groups) or not all(
        isinstance(t, str) and t for t in texts + [t for g in groups for t in g]
    ):
        return "expected texts must be non-empty strings, in non-empty groups"
    tools = [
        *expected.get("must_call", []),
        *expected.get("must_not_call", []),
        *expected.get("must_call_with", {}),
    ]
    if set(tools) - set(EXECUTORS):
        return f"unknown tool in {tools}"
    if not isinstance(case.get("business_info", ""), str):
        return "business_info must be a text"
    for client in case.get("clients", []):
        ClientProfile.model_validate(client)
    history_provider(case)
    for task in (case.get("history") or {}).get("tasks", []):
        if task["status"] not in STATUS_LABELS or not task["client_note"]:
            return "a history task needs a known status and a client_note"
    return None


def validate_cases(cases):
    """Every case is checked before the first paid call: a badly written one aborts
    the run, it never counts as a failure of the agent."""
    ids = [case.get("id") for case in cases]
    if len(ids) != len(set(ids)):
        raise EvalAbort("repeated case ids")
    for case in cases:
        try:
            problem = _case_problem(case)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            problem = repr(e)
        if problem:
            raise EvalAbort(f"case {case.get('id')!r} is badly written: {problem}")


def usd(text):
    """A spending limit: a positive, finite number of dollars."""
    value = float(text)
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError(f"{text} isn't a positive amount")
    return value


def inside_repo(path):
    """Whether a path is this repo or falls in it or in any other git repo (another
    clone or worktree of this one could be pushed too), once symlinks are resolved."""
    resolved = Path(path).resolve()
    # samefile: the file system of a Mac ignores case, comparing the texts doesn't
    return any(
        (p / ".git").exists() or (p.exists() and p.samefile(REPO))
        for p in [resolved, *resolved.parents]
    )


def select_cases(cases, only):
    """The cases whose id starts with one of the comma separated prefixes of `only`
    (all of them without it)."""
    if not only:
        return cases
    prefixes = tuple(p for p in only.split(",") if p)
    chosen = [c for c in cases if c["id"].startswith(prefixes)]
    if not chosen:
        raise SystemExit(f"No case id starts with {only!r}")
    return chosen


# --- Fingerprints -----------------------------------------------------------------
def _hash(value):
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _hash_files(paths, root):
    return _hash({str(p.relative_to(root)): p.read_text(encoding="utf-8") for p in paths})


def code_hash():
    """The agent's code and data (not the database, which is built from them)."""
    data = [
        p
        for p in (REPO / "data").rglob("*")
        if p.is_file() and p.suffix != ".db" and not p.name.startswith(".")
    ]
    return _hash_files([*(REPO / "agent").rglob("*.py"), *data], REPO)


def judge_hash(judge_model):
    """The judge model, its prompts and its rules (None without a judge)."""
    if not judge_model:
        return None
    files = [SOURCE_DIR / "judge.py", SOURCE_DIR / "helpful_rules.py"]
    return _hash([judge_model, _hash_files(files, SOURCE_DIR)])


def _calibrations(judge_hash, directory):
    """(script, {split: (file, agreement)}) of each calibration script: only
    the splits saved with this judge_hash, without filters, where every case was
    judged and got a verdict."""
    directory = Path(directory) if directory else EVALS_DIR / "results"
    for script, prefix, whole in [
        ("check_judge", "judge_check", "judge_check"),
        ("check_helpfulness_judge", "helpfulness_judge_check", "helpfulness_judge_check_all"),
    ]:
        found = {}
        for split in ("dev", "holdout"):
            for name in (f"{prefix}_{split}", whole):
                path = directory / f"{name}.json"
                if not path.is_file():
                    continue
                saved = json.loads(path.read_text())
                summary = saved["summary"]
                unfinished = summary.get("not_run") or summary.get("no_verdict")
                if saved.get("judge_hash") == judge_hash and not unfinished:
                    found.setdefault(split, (name, summary["agreement"]))
        yield script, found


def calibration_warnings(judge_hash, directory=None):
    """What to warn about before trusting the verdicts of this judge: each
    calibration script (check_judge.py, check_helpfulness_judge.py) that doesn't
    have both dev and holdout saved to the end with the same judge_hash. Empty
    without a judge."""
    if not judge_hash:
        return []
    return [
        f"no complete saved calibration of this judge: dev and holdout (evals/{script}.py)"
        for script, found in _calibrations(judge_hash, directory)
        if len(found) < 2
    ]


def calibration_agreement(judge_hash, directory=None):
    """How often this judge agreed with the hand-made labels, for each calibration
    that is complete."""
    if not judge_hash:
        return []
    lines = []
    for script, found in _calibrations(judge_hash, directory):
        if len(found) == 2:
            (dev_file, dev), (holdout_file, holdout) = found["dev"], found["holdout"]
            if dev_file == holdout_file:
                text = f"{dev} on all"
            else:
                text = f"dev {dev}, holdout {holdout}"
            lines.append(f"Judge calibration ({script}): {text}")
    return lines


def scoring_hash():
    return _hash_files([SOURCE_DIR / "scoring.py"], SOURCE_DIR)


def input_hash(case):
    return _hash({key: case[key] for key in INPUT_KEYS if key in case})


def expected_hash(case):
    return _hash(case["expected"])


def fingerprints(cases, model, judge_model, variant=None):
    """Everything that must be equal for two runs to be runs of the same thing."""
    content = None
    if variant:
        content = (prompt_variants.VARIANTS_DIR / f"{variant}.py").read_text()
    return {
        "model": model,
        "variant": {"name": variant, "content": content} if variant else None,
        "code_hash": code_hash(),
        "judge_hash": judge_hash(judge_model),
        "scoring_hash": scoring_hash(),
        "cases": {
            case["id"]: {
                "profile": case["profile"],
                "input_hash": input_hash(case),
                "expected_hash": expected_hash(case),
            }
            for case in cases
        },
    }


# --- One case ---------------------------------------------------------------------
def is_transient(error):
    """An error that can go away by itself: the case is run again later."""
    if isinstance(error, anthropic.APIConnectionError):
        return True
    return isinstance(error, anthropic.APIStatusError) and (
        error.status_code == 429 or error.status_code >= 500
    )


async def _judge_one(name, case, tool_calls, draft, judge_model):
    """One verdict, as a check. Without a verdict it is asked once more, and then
    the check is null: neither passed nor failed."""
    context = judge_context(case)
    for _ in range(2):
        try:
            span = "judge" if name == "faithful" else "judge-helpful"
            with tracing.tool_span(span, draft.draft, as_type="evaluator") as record:
                if name == "faithful":
                    verdict = await judge(
                        case["email"], tool_calls, draft.draft, judge_model, **context
                    )
                    record(verdict)
                    detail = f"unsupported={verdict['unsupported_claims']}"
                else:
                    verdict = await judge_helpfulness(
                        case["email"],
                        tool_calls,
                        draft.draft,
                        case["profile"],
                        judge_model,
                        **context,
                    )
                    record({**verdict, "profile": case["profile"]})
                    detail = f"unaddressed={verdict['unaddressed_points']}"
            return check(verdict[name], detail)
        except NoVerdict as e:
            problem = e
    return check(None, f"judge gave no verdict: {problem}")


def judge_failed(error):
    """A judge that couldn't be reached: the draft is kept and only this check is
    asked again when the group is resumed ("retry")."""
    return {"passed": None, "pending": True, "retry": True, "detail": repr(error)}


async def _judge_checks(case, tool_calls, draft, judge_model):
    """The judged checks of one draft."""
    checks = judge_checks_without_a_judge(case["expected"], draft)
    for name in JUDGED_CHECKS:
        if name not in checks:
            try:
                checks[name] = await _judge_one(
                    name, case, tool_calls, draft, judge_model
                )
            except Exception as e:
                if not is_transient(e):
                    raise
                checks[name] = judge_failed(e)
    return {name: checks[name] for name in JUDGED_CHECKS}


async def judge_retries(result, case, judge_model, budget):
    """Asks again for the checks of a saved result whose judge couldn't be reached.
    A passing error leaves the check as it was. The cost is added to the result."""
    names = [n for n, c in result["checks"].items() if c.get("retry")]
    draft = Draft.model_validate(result["draft"])
    with usage.collect() as tally:
        try:
            for name in names:
                result["checks"][name] = await _judge_one(
                    name, case, result["tool_calls"], draft, judge_model
                )
        except Exception as e:
            if not is_transient(e):
                raise EvalAbort(f"{case['id']}: {e!r}") from None
            print(f"{case['id']}: still pending, {e!r}")
        finally:
            budget.spent += tally.total_cost
            costs = result.setdefault("cost_usd", {})
            costs["judge"] = costs.get("judge", 0.0) + tally.costs["judge"]


def _measured(tally):
    return {
        "stop_reason": tally.stop_reason,
        "usage": tally.tokens,
        "cost_usd": tally.costs,
    }


def _spent(result):
    return sum(result.get("cost_usd", {}).values())


async def _run_case(case, model, judge_model):
    """Drafts and scores one case. A passing API error comes back as a result with
    "error"; any other unexpected error is raised."""
    email = Email(message_id=case["id"], **case["email"])
    # Client profiles come only from the case, never from get_clients(): an eval
    # must not read (or match) the real clients' profiles. No "clients" = no clients.
    clients = [ClientProfile.model_validate(c) for c in case.get("clients", [])]
    provider = history_provider(case)
    tool_calls = []
    head = {"id": case["id"], "profile": case["profile"]}
    if case.get("critical"):
        head["critical"] = True
    with usage.collect() as tally:
        start = time.perf_counter()
        try:
            draft, no_draft = None, None
            try:
                draft = await draft_reply(
                    email,
                    case["profile"],
                    model,
                    trace=tool_calls,
                    business_info=case.get("business_info"),
                    clients=clients,
                    # As the inbox does for a client with a history: otherwise the
                    # tool would never be offered in the evals
                    allow_history=any(c.orbit_workspace for c in clients),
                    history_provider=provider,
                )
            except (DraftError, ValidationError) as e:
                no_draft = f"no draft: {e!r}"
            seconds = round(time.perf_counter() - start, 1)
            if draft is None:
                checks = checks_without_a_draft(
                    case["expected"], bool(judge_model), no_draft
                )
            else:
                checks = deterministic_checks(case["expected"], draft, tool_calls)
                if judge_model:
                    checks.update(
                        await _judge_checks(case, tool_calls, draft, judge_model)
                    )
        except Exception as e:
            if not is_transient(e):
                e.eval_costs = tally.costs  # paid even if the run stops here
                raise
            return {**head, "error": repr(e), "tool_calls": tool_calls, **_measured(tally)}
    return {
        **head,
        "seconds": seconds,
        "checks": checks,
        "tool_calls": tool_calls,
        "draft": draft.model_dump() if draft else None,
        **_measured(tally),
    }


async def _traced_case(case, model, judge_model):
    with tracing.eval_case(case["id"], model) as traced:
        result = await _run_case(case, model, judge_model)
        failed = []
        for name, one in result.get("checks", {}).items():
            # "Doesn't apply" and "no verdict" are not scores
            if outcome(one) in ("pass", "fail"):
                traced.score(name, one["passed"], one["detail"])
                if not one["passed"]:
                    failed.append(name)
        if "error" in result:
            failed = ["error"]
        traced.finish(not failed, failed)
        return result


async def run_case(case, model, semaphore, judge_model):
    async with semaphore:  # limits how many calls run at the same time
        return await _traced_case(case, model, judge_model)


# --- Many cases -------------------------------------------------------------------
class Budget:
    """What this invocation has spent, and its limit (None: no limit)."""

    def __init__(self, limit=None):
        self.limit = limit
        self.spent = 0.0

    @property
    def reached(self):
        return self.limit is not None and self.spent >= self.limit


async def run_cases(cases, model, concurrency, judge_model, budget=None, on_result=None):
    """The results of the cases, in their order. When the limit of `budget` is
    reached no more cases are launched; the ones already running finish. `on_result`
    is called with each result as soon as it is there. A configuration error stops
    the launches and raises EvalAbort once the running cases are done."""
    budget = budget or Budget()
    semaphore = asyncio.Semaphore(concurrency)
    fatal = []

    async def one(case):
        async with semaphore:
            if fatal or budget.reached:
                return {"id": case["id"], "error": NOT_RUN}
            try:
                result = await _traced_case(case, model, judge_model)
            except Exception as e:
                fatal.append(f"{case['id']}: {e!r}")
                costs = getattr(e, "eval_costs", {})
                if sum(costs.values()):
                    spent = {"id": case["id"], "error": repr(e), "cost_usd": costs}
                    budget.spent += _spent(spent)
                    if on_result:
                        on_result(spent)
                return None
            budget.spent += _spent(result)
            if on_result:
                on_result(result)
            return result

    with usage.tracked():
        results = await asyncio.gather(*(one(c) for c in cases))
    if fatal:
        raise EvalAbort(fatal[0])
    return results


def summarize(results, checks):
    """The numbers of one run. A check counts only the cases where it applies and
    has a verdict."""
    ran = [r for r in results if "checks" in r]
    summary = {}
    for name in checks:
        outcomes = [outcome(r["checks"][name]) for r in ran if name in r["checks"]]
        verdicts = [o for o in outcomes if o in ("pass", "fail")]
        summary[name] = f"{verdicts.count('pass')}/{len(verdicts)}"
    whole = [all_passed(r["checks"]) for r in ran]
    times = [r["seconds"] for r in ran]
    return {
        "summary": summary,
        "perfect": whole.count(True),
        "errors": len(results) - len(ran),
        "median_seconds": statistics.median(times) if times else 0.0,
    }


def print_report(results, checks):
    marks = {"pass": "✅", "fail": "❌", "unknown": "?", "na": "·"}
    print(f"{'case':36} " + " ".join(f"{c:8}" for c in checks) + "  secs")
    for r in results:
        if "error" in r:
            print(f"{r['id']:36} ERROR {r['error']}")
            continue
        row = [f"{marks[outcome(r['checks'][c])]:8}" for c in checks]
        print(f"{r['id']:36} " + " ".join(row) + f"  {r['seconds']}")

    print("\nFailures:")
    for r in results:
        for name, one in r.get("checks", {}).items():
            if outcome(one) in ("fail", "unknown"):
                print(f"- {r['id']} [{name}]: {one['detail']}")
    for reason in CUT_REASONS:
        cut = [r["id"] for r in results if r.get("stop_reason") == reason]
        if cut:
            print(f"Cut by {reason}: {cut}")

    totals = summarize(results, checks)
    ran = [r for r in results if "checks" in r]
    with_verdict = sum(1 for r in ran if all_passed(r["checks"]) is not None)
    print(
        f"\nSummary: {totals['summary']} | all checks passed: "
        f"{totals['perfect']}/{with_verdict} | errors: {totals['errors']} "
        f"| median secs: {totals['median_seconds']:.1f} "
        f"| cost: USD {sum(_spent(r) for r in results):.4f}"
    )


# --- Groups of repeated runs ------------------------------------------------------
def group_path(directory, name, number):
    return Path(directory) / f"{name}-r{number}.json"


def write_json(path, data):
    """Writes to a temporary file and renames it: a cut never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    os.replace(temporary, path)


def is_complete(data):
    """Every case has a result, and no check is waiting for a judge."""
    done = {r["id"] for r in data["results"]}
    return done >= set(data["cases"]) and not any(
        one.get("pending") for r in data["results"] for one in r["checks"].values()
    )


def needs_rescore(data):
    """Whether a run waits for verdicts that only rescore.py --judge asks for."""
    return any(
        c.get("pending") and not c.get("retry")
        for r in data["results"]
        for c in r.get("checks", {}).values()
    )


def _differences(saved, wanted):
    """The names of the fingerprints that differ (the case ids, for the cases)."""
    names = [key for key in wanted if key != "cases" and saved.get(key) != wanted[key]]
    before, now = saved.get("cases", {}), wanted["cases"]
    ids = sorted(i for i in {*before, *now} if before.get(i) != now.get(i))
    return names + ([f"cases {ids}"] if ids else [])


def _load_run(path, prints):
    """A saved run to resume. Aborts, without touching it, if it isn't a run of
    exactly the same thing."""
    data = json.loads(path.read_text())
    if "fingerprints" not in data or "complete" not in data:
        raise EvalAbort(f"{path.name} has no fingerprints: it can't be resumed or replaced")
    different = _differences(data["fingerprints"], prints)
    if different:
        raise EvalAbort(
            f"{path.name} was run with other {', '.join(different)}: use another --name"
        )
    return data


async def run_group(
    cases,
    name,
    repeat,
    model,
    concurrency,
    judge_model,
    variant=None,
    budget=None,
    out_dir=None,
):
    """Runs (or finishes) the runs <name>-r1 ... -r<repeat>, one after the other, and
    returns their data. Each file is saved after every case."""
    out_dir = Path(out_dir or EVALS_DIR / "results")
    budget = budget or Budget()
    overrides = prompt_variants.load_variant(variant) if variant else None
    prints = fingerprints(cases, model, judge_model, variant)
    paths = [group_path(out_dir, name, n) for n in range(1, repeat + 1)]
    # All the saved runs are checked before the first paid call
    saved = [_load_run(p, prints) if p.exists() else None for p in paths]
    # Each file says how many runs were asked for, so that compare.py can tell a
    # group that was cut before all of them were created
    wanted = max([repeat, *(data.get("repeat", 1) for data in saved if data)])
    for path, data in zip(paths, saved):
        if data and data.get("repeat") != wanted:
            data["repeat"] = wanted
            write_json(path, data)
    checks = CHECKS + (JUDGED_CHECKS if judge_model else [])
    ids = [case["id"] for case in cases]
    runs = []
    for number, (path, data) in enumerate(zip(paths, saved), start=1):
        data = data or {
            "name": name,
            "run": number,
            "repeat": wanted,
            "model": model,
            "judge": judge_model,
            "variant": variant,
            **langfuse_experiment.git_state(),
            "fingerprints": prints,
            "cases": ids,
            "complete": False,
            "spent_usd": 0.0,
            "results": [],
        }
        runs.append(data)
        done = {r["id"]: r for r in data["results"]}
        todo = [case for case in cases if case["id"] not in done]

        def write():
            data["results"] = [done[i] for i in ids if i in done]
            data["complete"] = is_complete(data)
            data.update(summarize(data["results"], checks))
            write_json(path, data)

        def save(result):
            data["spent_usd"] += _spent(result)
            if "error" in result:
                print(f"{name}-r{number} {result['id']}: pending, {result['error']}")
            else:
                done[result["id"]] = result
            write()

        # Drafts that are paid for and only wait for a judge
        for case in cases:
            result = done.get(case["id"])
            waiting = result and any(c.get("retry") for c in result["checks"].values())
            if waiting and not budget.reached:
                before = _spent(result)
                try:
                    await judge_retries(result, case, judge_model, budget)
                finally:  # an abort keeps the verdicts that did arrive
                    data["spent_usd"] += _spent(result) - before
                    write()

        if todo and not budget.reached:
            print(f"{name}-r{number}: {len(todo)} of {len(cases)} cases to run")
            with prompt_variants.applied(overrides):
                await run_cases(
                    todo, model, concurrency, judge_model, budget, on_result=save
                )
    return runs


def report_group(name, runs, checks, budget):
    for data in runs:
        print(f"\n=== {name}-r{data['run']} ===")
        print_report(data["results"], checks)
    total = sum(data["spent_usd"] for data in runs)
    print(f"\nSpent now: USD {budget.spent:.4f} | by the group so far: USD {total:.4f}")


# --- Command line -----------------------------------------------------------------
def run_as_experiment(cases, model, concurrency, judge_model, options):
    """The same cases, run as an experiment on the Langfuse dataset. Returns the
    results in the order of `cases`, like run_cases."""
    overrides = (
        prompt_variants.load_variant(options["prompt_variant"])
        if options["prompt_variant"]
        else None
    )
    fatal = []

    async def run_or_record(case, model, judge_model):
        # Langfuse catches what a task raises: a configuration error is kept here
        # and raised when the experiment ends
        if not fatal:
            try:
                return await _run_case(case, model, judge_model)
            except Exception as e:
                fatal.append(f"{case['id']}: {e!r}")
        return {"id": case["id"], "error": fatal[0]}

    with prompt_variants.applied(overrides), usage.tracked():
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
            run_or_record,
            checks,
            cases,
            options["run_name"],
            model,
            judge_model,
            concurrency,
            metadata,
        )
    if fatal:
        raise EvalAbort(fatal[0])
    print(f"Experiment: {experiment.experiment_url}")
    by_id = {r.item.id: r.output for r in experiment.item_results}
    missing = [c["id"] for c in cases if c["id"] not in by_id]
    if missing:
        # An item that crashed has no result: it must not look like a pass
        print(f"WARNING: no result for {missing}: sync the dataset or rerun")
    options["metadata"] = metadata
    return [by_id.get(c["id"], {"id": c["id"], "error": "no result"}) for c in cases]


def main(
    model,
    concurrency,
    judge_model,
    experiment=None,
    only=None,
    *,
    name=None,
    repeat=1,
    variant=None,
    max_usd=None,
    cases_file=None,
    out_dir=None,
):
    """One run that replaces the file of the model (or of the experiment), or, with
    `name`, a group of runs that can be resumed."""
    cases_file = Path(cases_file or EVALS_DIR / "cases.json")
    out_dir = Path(out_dir or EVALS_DIR / "results")
    cases = select_cases(json.loads(cases_file.read_text()), only)
    checks = CHECKS + (JUDGED_CHECKS if judge_model else [])
    if max_usd is not None:
        pricing.check_models(model, judge_model)
    budget = Budget(max_usd)
    judged = f" | Judge: {judge_model}" if judge_model else ""
    print(f"Model: {model} | Cases: {len(cases)}{judged}\n")
    try:
        validate_cases(cases)
        if name:
            runs = asyncio.run(
                run_group(
                    cases,
                    name,
                    repeat,
                    model,
                    concurrency,
                    judge_model,
                    variant,
                    budget,
                    out_dir,
                )
            )
        elif experiment:
            destination = out_dir / f"{experiment['run_name']}.json"
            if destination.exists():
                raise EvalAbort(f"{destination} exists: use another run name")
            results = run_as_experiment(
                cases, model, concurrency, judge_model, experiment
            )
        else:
            results = asyncio.run(
                run_cases(cases, model, concurrency, judge_model, budget)
            )
    except EvalAbort as e:
        raise SystemExit(f"ABORT: {e}") from None

    if name:
        report_group(name, runs, checks, budget)
        if any(needs_rescore(data) for data in runs):
            raise SystemExit(
                f"INCOMPLETE: run python -m evals.rescore {name} --judge --max-usd N"
            )
        if not all(data["complete"] for data in runs) or len(runs) < repeat:
            raise SystemExit("INCOMPLETE: repeat the command to run what is missing")
        return

    print_report(results, checks)
    if any(r.get("error") == NOT_RUN for r in results):
        # A cut run must not replace the file of a whole one
        raise SystemExit("INCOMPLETE: the spending limit was reached, nothing was saved")
    # An experiment is saved under its own name: it must not overwrite the model's file
    # Neither must a run of only some cases
    file_name = experiment["run_name"] if experiment else model
    if only:
        file_name = f"{model}-only-{only.replace(',', '+')}"
    out = out_dir / f"{file_name}.json"
    used_variant = experiment["prompt_variant"] if experiment else variant
    data = {
        "model": model,
        "judge": judge_model,
        **(
            {"experiment": experiment["run_name"], **experiment["metadata"]}
            if experiment
            else langfuse_experiment.git_state()
        ),
        "fingerprints": fingerprints(cases, model, judge_model, used_variant),
        "complete": all(
            "checks" in r and not any(c.get("pending") for c in r["checks"].values())
            for r in results
        ),
        **summarize(results, checks),
        "results": results,
    }
    write_json(out, data)
    print(f"Saved: {out}")


def cli(argv=None):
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
        help="run only the cases whose id starts with PREFIX (comma separated)",
    )
    parser.add_argument(
        "--name",
        help="save the run as a group, evals/results/<name>-rN.json, that can be resumed",
    )
    parser.add_argument(
        "--repeat", type=int, default=1, help="runs of the group (needs --name)"
    )
    parser.add_argument(
        "--max-usd",
        type=usd,
        help="stop launching cases when this much was spent (required with --repeat above 1)",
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
    parser.add_argument(
        "--cases",
        metavar="FILE",
        help="cases of your own, outside the repo (needs --out; tracing stays off)",
    )
    parser.add_argument(
        "--out", metavar="DIR", help="where to save the results of --cases"
    )
    args = parser.parse_args(argv)

    external = args.cases is not None
    if external != (args.out is not None):
        parser.error("--cases and --out go together")
    if external:
        if inside_repo(args.cases) or inside_repo(args.out):
            parser.error("--cases and --out must be outside the repo, and any git repo")
        if args.langfuse_experiment:
            parser.error("--cases can't be used with --langfuse-experiment")

    if args.only and args.langfuse_experiment:
        parser.error("--only can't be used with --langfuse-experiment")
    if args.langfuse_experiment and (
        args.name or args.repeat != 1 or args.max_usd is not None
    ):
        parser.error("--name, --repeat and --max-usd can't be used with --langfuse-experiment")
    if args.repeat < 1:
        parser.error("--repeat must be 1 or more")
    if args.name and not NAME_RE.match(args.name):
        parser.error("--name takes letters, digits, '.', '_' and '-'")
    if args.repeat > 1 and not args.name:
        parser.error("--repeat needs --name")
    if args.repeat > 1 and args.max_usd is None:
        parser.error("--repeat needs --max-usd")
    experiment = None
    if args.langfuse_experiment:
        experiment = {
            "run_name": args.langfuse_experiment,
            "prompt_variant": args.prompt_variant,
            "prompt_version": args.prompt_version or args.prompt_variant or "production",
        }
    elif args.prompt_version:
        parser.error("--prompt-version needs --langfuse-experiment")
    elif args.prompt_variant and not args.name:
        parser.error("--prompt-variant needs --name or --langfuse-experiment")
    pricing.check_models(args.model, args.judge)

    # Cases of your own are real emails: tracing is never set up, keys or not
    if not external:
        if langfuse_guard.has_keys():
            # Eval traces carry full email text: never send them to an unexpected host
            langfuse_guard.check_environment()
        # The eval emails are made up, so their full text can be traced
        tracing.setup(capture_content=True, environment="evals")
    if tracing.is_on():
        if external:
            parser.error("--cases can't run with tracing on")
        langfuse_guard.check_client(tracing.client())
    elif experiment:
        parser.error("--langfuse-experiment needs LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY")
    try:
        main(
            args.model,
            args.concurrency,
            args.judge,
            experiment,
            args.only,
            name=args.name,
            repeat=args.repeat,
            variant=args.prompt_variant,
            max_usd=args.max_usd,
            cases_file=args.cases,
            out_dir=args.out,
        )
    finally:
        tracing.flush()


if __name__ == "__main__":
    cli()
