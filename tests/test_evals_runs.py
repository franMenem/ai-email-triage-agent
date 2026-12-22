"""
Repeated eval runs: resuming without paying twice, fingerprints, the spending limit,
errors, null against "not applicable", and rescoring. No API calls: Claude and the
judges are fakes.
"""

import asyncio
import json
from types import SimpleNamespace as NS

import anthropic
import httpx
import pytest

from agent import drafter
from agent.models import Draft
from evals import compare, judge, langfuse_experiment, pricing, rescore, run_evals, usage
from evals.scoring import all_passed, deterministic_checks, outcome

MODEL = "claude-haiku-5-5"
JUDGE = "claude-sonnet-5-5"
OTHER_JUDGE = "claude-sonnet-5-6"
# Input tokens of each fake answer: USD 0.10 with the price of Haiku
TOKENS = 1_000_000


def make_case(case_id, **expected):
    return {
        "id": case_id,
        "profile": "freelance",
        "email": {"sender": "a@client.example", "subject": case_id, "body": "Hi?"},
        "expected": {
            "intent": ["general_inquiry"],
            "urgency": ["low"],
            "alert": False,
            "must_contain": [],
            "must_not_contain": [],
            **expected,
        },
    }


CASES = [make_case("case-a"), make_case("case-b"), make_case("case-c")]


def api_error(kind, status):
    request = httpx.Request("POST", "https://api.invalid")
    return kind("boom", response=httpx.Response(status, request=request), body=None)


RATE_LIMIT = api_error(anthropic.RateLimitError, 429)
BAD_KEY = api_error(anthropic.AuthenticationError, 401)


class FakeClaude:
    """The agent's Claude. `fail` maps a case id to the error it raises."""

    def __init__(self, monkeypatch, draft="Hello.", stop_reason="end_turn"):
        self.asked, self.fail, self.draft = [], {}, draft
        self.stop_reason = stop_reason
        self.before = lambda case_id: None
        monkeypatch.setattr(drafter, "client", NS(messages=NS(create=self.create)))

    async def create(self, **kwargs):
        case_id = kwargs["messages"][0]["content"].split("Subject: ")[1].split("\n")[0]
        self.asked.append(case_id)
        self.before(case_id)
        await asyncio.sleep(0)  # like a real request, lets other cases start
        if case_id in self.fail:
            raise self.fail[case_id]
        answer = {
            "needs_reply": True,
            "draft": self.draft,
            "internal_notes": "n",
            "intent": "general_inquiry",
            "urgency": "low",
        }
        content = [NS(type="text", text=json.dumps(answer))]
        if self.stop_reason != "end_turn":
            content = []
        return NS(
            stop_reason=self.stop_reason,
            content=content,
            usage=NS(input_tokens=TOKENS, output_tokens=0),
        )


def group(tmp_path, cases=CASES, repeat=1, judge_model=None, max_usd=None, **kwargs):
    return asyncio.run(
        run_evals.run_group(
            cases,
            "g",
            repeat,
            kwargs.pop("model", MODEL),
            1,
            judge_model,
            budget=run_evals.Budget(max_usd),
            out_dir=tmp_path,
            **kwargs,
        )
    )


def saved(tmp_path, number=1):
    return json.loads((tmp_path / f"g-r{number}.json").read_text())


def done(data):
    return [r["id"] for r in data["results"]]


# ------------------------------------------------------------------ resuming
def test_a_rate_limit_leaves_the_case_pending_and_only_it_is_run_again(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    claude.fail = {"case-b": RATE_LIMIT}
    group(tmp_path, repeat=2)
    assert done(saved(tmp_path, 1)) == done(saved(tmp_path, 2)) == ["case-a", "case-c"]
    assert not saved(tmp_path)["complete"]

    claude.fail, claude.asked = {}, []
    group(tmp_path, repeat=2)
    assert claude.asked == ["case-b", "case-b"], "no paid case is run twice"
    assert done(saved(tmp_path)) == ["case-a", "case-b", "case-c"]
    assert saved(tmp_path)["complete"]

    claude.asked = []
    before = (tmp_path / "g-r1.json").read_bytes()
    group(tmp_path, repeat=2)
    assert claude.asked == [] and (tmp_path / "g-r1.json").read_bytes() == before


def test_each_case_is_on_disk_before_the_next_one_starts(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    seen = {}

    def look(case_id):
        path = tmp_path / "g-r1.json"
        seen[case_id] = done(json.loads(path.read_text())) if path.exists() else []

    claude.before = look
    group(tmp_path)
    assert seen == {"case-a": [], "case-b": ["case-a"], "case-c": ["case-a", "case-b"]}
    assert not list(tmp_path.glob("*.tmp"))


def test_a_configuration_error_aborts_keeps_what_was_paid_and_launches_no_more(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    claude.fail = {"case-b": BAD_KEY}
    with pytest.raises(run_evals.EvalAbort, match="case-b"):
        group(tmp_path, repeat=2)
    assert claude.asked == ["case-a", "case-b"], "case-c and the second run never start"
    assert done(saved(tmp_path)) == ["case-a"]
    assert not (tmp_path / "g-r2.json").exists()


@pytest.mark.parametrize(
    "error, transient",
    [
        (RATE_LIMIT, True),
        (api_error(anthropic.InternalServerError, 500), True),
        (api_error(anthropic.APIStatusError, 529), True),
        (anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.invalid")), True),
        (BAD_KEY, False),
        (api_error(anthropic.BadRequestError, 400), False),
        (api_error(anthropic.PermissionDeniedError, 403), False),
        (api_error(anthropic.NotFoundError, 404), False),
        (ModuleNotFoundError("sentence_transformers"), False),
        (RuntimeError("anything else"), False),
    ],
)
def test_which_errors_pass_by_themselves(error, transient):
    assert run_evals.is_transient(error) is transient


# -------------------------------------------------------------- fingerprints
def changed_expectation(cases, kwargs, monkeypatch):
    cases[1]["expected"]["urgency"] = ["high"]


def changed_input(cases, kwargs, monkeypatch):
    cases[1]["email"]["body"] = "Another question?"


def changed_case_list(cases, kwargs, monkeypatch):
    cases.pop()


def changed_model(cases, kwargs, monkeypatch):
    kwargs["model"] = "claude-sonnet-5-6"


def changed_judge(cases, kwargs, monkeypatch):
    kwargs["judge_model"] = JUDGE


def changed_variant(cases, kwargs, monkeypatch):
    kwargs["variant"] = "no_unbacked_extras"


def changed_code(cases, kwargs, monkeypatch):
    monkeypatch.setattr(run_evals, "code_hash", lambda: "other")


def changed_scoring(cases, kwargs, monkeypatch):
    monkeypatch.setattr(run_evals, "scoring_hash", lambda: "other")


@pytest.mark.parametrize(
    "change",
    [
        changed_expectation,
        changed_input,
        changed_case_list,
        changed_model,
        changed_judge,
        changed_variant,
        changed_code,
        changed_scoring,
    ],
)
def test_another_fingerprint_aborts_without_touching_the_file(monkeypatch, tmp_path, change):
    claude = FakeClaude(monkeypatch)
    claude.fail = {"case-c": RATE_LIMIT}  # something is left to run
    group(tmp_path)
    before = (tmp_path / "g-r1.json").read_bytes()

    claude.fail, claude.asked = {}, []
    cases, kwargs = json.loads(json.dumps(CASES)), {}
    change(cases, kwargs, monkeypatch)
    with pytest.raises(run_evals.EvalAbort):
        group(tmp_path, cases, repeat=2, **kwargs)
    assert claude.asked == [], "all runs are checked before the first call"
    assert (tmp_path / "g-r1.json").read_bytes() == before
    assert not (tmp_path / "g-r2.json").exists()


def test_critical_is_not_part_of_any_fingerprint(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    group(tmp_path)
    cases = [{**c, "critical": True} for c in CASES]
    assert group(tmp_path, cases)[0]["complete"]


def test_a_file_without_fingerprints_is_never_resumed_or_replaced(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    (tmp_path / "g-r1.json").write_text('{"results": []}')
    with pytest.raises(run_evals.EvalAbort, match="no fingerprints"):
        group(tmp_path)
    assert claude.asked == []
    assert (tmp_path / "g-r1.json").read_text() == '{"results": []}'


def test_the_code_hash_follows_the_agent_and_the_data_but_not_the_database(monkeypatch, tmp_path):
    (tmp_path / "agent").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "agent" / "a.py").write_text("x = 1")
    (tmp_path / "data" / "faq.json").write_text("{}")
    monkeypatch.setattr(run_evals, "REPO", tmp_path)
    first = run_evals.code_hash()
    (tmp_path / "data" / "store.db").write_bytes(b"\x00\xff")
    assert run_evals.code_hash() == first
    (tmp_path / "data" / "faq.json").write_text('{"a": 1}')
    second = run_evals.code_hash()
    assert second != first
    (tmp_path / "agent" / "a.py").write_text("x = 2")
    assert run_evals.code_hash() != second


# ------------------------------------------------------------ spending limit
def test_the_limit_stops_launching_cases_and_a_new_invocation_goes_on(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    runs = group(tmp_path, repeat=3, max_usd=0.15)
    assert claude.asked == ["case-a", "case-b"], "USD 0.20 spent: no more launches"
    assert len(runs) == 3 and not any(r["complete"] for r in runs)
    assert not (tmp_path / "g-r2.json").exists()
    assert saved(tmp_path)["spent_usd"] == pytest.approx(0.2)

    claude.asked = []
    group(tmp_path, max_usd=0.15)
    assert claude.asked == ["case-c"]
    assert saved(tmp_path)["spent_usd"] == pytest.approx(0.3), "the total adds up"


def test_cases_already_running_when_the_limit_is_reached_are_saved(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    results = asyncio.run(
        run_evals.run_cases(CASES, MODEL, 3, None, run_evals.Budget(0.05))
    )
    assert all("checks" in r for r in results)


def test_a_model_without_a_price_stops_before_any_call(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    with pytest.raises(SystemExit, match="No price"):
        run_evals.main("mystery-model", 1, None, max_usd=1, out_dir=tmp_path)
    assert claude.asked == []
    assert pricing.cost("claude-opus-5-6", 1_000_000, 1_000_000) == 24


def test_a_group_cut_before_its_last_run_is_not_compared_until_finished(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    group(tmp_path, repeat=3, max_usd=0.55)  # two whole runs, the third never created
    assert saved(tmp_path, 2)["complete"] and not (tmp_path / "g-r3.json").exists()
    with pytest.raises(SystemExit, match="runs asked for"):
        compare.load_group(tmp_path, "g")
    group(tmp_path, repeat=3)
    assert len(compare.load_group(tmp_path, "g")) == 3


def test_resuming_with_more_runs_raises_the_number_asked_for(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    group(tmp_path, repeat=2)
    claude.asked = []
    group(tmp_path, repeat=3, max_usd=0.0)  # cut before anything new
    assert claude.asked == []
    assert saved(tmp_path, 1)["repeat"] == saved(tmp_path, 2)["repeat"] == 3
    with pytest.raises(SystemExit, match="2 of the 3 runs"):
        compare.load_group(tmp_path, "g")
    group(tmp_path, repeat=3)
    assert claude.asked == ["case-a", "case-b", "case-c"]
    group(tmp_path, repeat=2)  # asking for fewer later doesn't forget
    assert [r["repeat"] for r in compare.load_group(tmp_path, "g")] == [3, 3, 3]


# ----------------------------------------------------------- the common run
def common(tmp_path, cases=CASES, judge_model=None, **kwargs):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(cases))
    run_evals.main(MODEL, 1, judge_model, cases_file=path, out_dir=tmp_path, **kwargs)


def test_a_common_run_reports_a_passing_error_and_replaces_the_file(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    claude.fail = {"case-b": RATE_LIMIT}
    (tmp_path / f"{MODEL}.json").write_text("old")
    common(tmp_path)
    data = json.loads((tmp_path / f"{MODEL}.json").read_text())
    assert data["errors"] == 1 and "RateLimitError" in data["results"][1]["error"]
    assert not data["complete"]


def test_a_common_run_cut_by_the_limit_does_not_replace_the_file(monkeypatch, tmp_path, capsys):
    FakeClaude(monkeypatch)
    (tmp_path / f"{MODEL}.json").write_text("old")
    with pytest.raises(SystemExit, match="nothing was saved"):
        common(tmp_path, max_usd=0.05)
    assert (tmp_path / f"{MODEL}.json").read_text() == "old"
    assert "not run: spending limit" in capsys.readouterr().out


def test_a_limit_reached_by_the_last_case_still_saves(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    common(tmp_path, max_usd=0.25)
    assert json.loads((tmp_path / f"{MODEL}.json").read_text())["complete"]


def test_a_common_run_that_aborts_leaves_the_file_as_it_was(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    claude.fail = {"case-b": BAD_KEY}
    (tmp_path / f"{MODEL}.json").write_text("old")
    with pytest.raises(SystemExit, match="ABORT"):
        common(tmp_path)
    assert (tmp_path / f"{MODEL}.json").read_text() == "old"


def test_a_badly_written_case_aborts_before_the_first_call(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    for broken in [
        make_case("x", must_contian=["a"]),
        make_case("x", intent=["question"]),
        make_case("x", must_call=["find_orders"]),
        {**make_case("x"), "history": {"tasks": [{"status": "done"}]}},
        {**make_case("x"), "clients": [{"name": "only a name"}]},
        {**make_case("x"), "busines_info": "typo"},
    ]:
        with pytest.raises(SystemExit, match="badly written"):
            common(tmp_path, [CASES[0], broken])
    assert claude.asked == []


def test_only_takes_several_prefixes():
    chosen = run_evals.select_cases(CASES, "case-a,case-c")
    assert [c["id"] for c in chosen] == ["case-a", "case-c"]


# ----------------------------------------------- no draft, null, not applicable
def test_a_cut_answer_fails_what_applies_except_faithful(monkeypatch, tmp_path):
    FakeClaude(monkeypatch, stop_reason="max_tokens")

    async def never(*args, **kwargs):
        raise AssertionError("there is no text to judge")

    monkeypatch.setattr(run_evals, "judge", never)
    monkeypatch.setattr(run_evals, "judge_helpfulness", never)
    (data,) = group(tmp_path, CASES[:1], judge_model=JUDGE)
    (result,) = data["results"]
    outcomes = {name: outcome(c) for name, c in result["checks"].items()}
    assert outcomes == {
        "reply": "fail",
        "intent": "fail",
        "urgency": "fail",
        "alert": "fail",
        "content": "na",
        "tools": "na",
        "tool_args": "na",
        "faithful": "na",
        "helpful": "fail",
    }
    assert result["stop_reason"] == "max_tokens" and result["draft"] is None
    assert data["complete"], "a cut draft is a result, not a pending case"


def test_checks_with_nothing_to_check_are_marked_not_applicable(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    (data,) = group(tmp_path, [make_case("case-a", alert=None)])
    checks = data["results"][0]["checks"]
    assert outcome(checks["alert"]) == outcome(checks["tool_args"]) == "na"
    assert data["summary"]["tool_args"] == "0/0", "it doesn't add passes"


def test_null_and_not_applicable_are_different_things():
    passed, failed = {"passed": True}, {"passed": False}
    unknown = {"passed": None}
    na = {"applies": False, "passed": None}
    assert [outcome(c) for c in (passed, failed, unknown, na)] == ["pass", "fail", "unknown", "na"]
    assert all_passed({"a": passed, "b": na}) is True
    assert all_passed({"a": passed, "b": unknown}) is None
    assert all_passed({"a": failed, "b": na}) is False


def test_langfuse_gets_no_score_for_null_or_not_applicable():
    (evaluator,) = langfuse_experiment.make_evaluators()
    checks = {
        "reply": {"passed": True, "detail": "d"},
        "faithful": {"passed": None, "detail": "no verdict"},
        "helpful": {"applies": False, "passed": None, "detail": "n/a"},
    }
    scores = evaluator(output={"checks": checks})
    assert [(s.name, s.value) for s in scores] == [("reply_ok", 1), ("all_checks_ok", 1)]


# ------------------------------------------------------------------- tokens
def judges(monkeypatch, tokens=1000):
    calls = []

    async def create(**kwargs):
        calls.append(kwargs)
        answer = {"unsupported_claims": [], "unaddressed_points": []}
        return NS(
            content=[NS(type="text", text=json.dumps(answer))],
            usage=NS(input_tokens=tokens, output_tokens=100),
        )

    monkeypatch.setattr(judge, "_client", NS(messages=NS(create=create)))
    return calls


def test_tokens_and_cost_are_kept_apart_for_agent_and_judges(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    judges(monkeypatch)
    original = drafter.call_claude
    results = asyncio.run(run_evals.run_cases(CASES, MODEL, 3, JUDGE))
    assert drafter.call_claude is original, "the wrapper is removed"
    for result in results:
        assert result["usage"]["agent"] == {"input_tokens": TOKENS, "output_tokens": 0}
        assert result["usage"]["judge"] == {"input_tokens": 2000, "output_tokens": 200}
        assert result["cost_usd"] == pytest.approx({"agent": 0.1, "judge": 0.006})
        assert result["stop_reason"] == "end_turn"
    with usage.collect() as tally:
        pass
    assert tally.total_cost == 0


@pytest.mark.parametrize("text", [None, "not json", '{"faithful": true}'])
def test_an_answer_without_a_verdict_is_not_one(monkeypatch, text):
    async def create(**kwargs):
        content = [] if text is None else [NS(type="text", text=text)]
        return NS(content=content, stop_reason="max_tokens")

    monkeypatch.setattr(judge, "_client", NS(messages=NS(create=create)))
    email = {"sender": "a@b.example", "subject": "s", "body": "b"}
    with pytest.raises(judge.NoVerdict):
        asyncio.run(judge.judge(email, [], "D"))


# ------------------------------------------------------------------ rescore
def rescored(tmp_path, cases, **kwargs):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(cases))
    return rescore.rescore("g", tmp_path, path, **kwargs)


def test_a_corrected_expectation_is_rescored_without_any_call(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    cases = [make_case("case-a", urgency=["high"])]
    group(tmp_path, cases, repeat=2)
    assert saved(tmp_path, 2)["summary"]["urgency"] == "0/1"

    claude.asked = []
    fixed = [make_case("case-a", urgency=["low"])]
    for data in rescored(tmp_path, fixed):
        assert data["summary"]["urgency"] == "1/1" and data["complete"]
        prints = data["fingerprints"]["cases"]["case-a"]
        assert prints["expected_hash"] == run_evals.expected_hash(fixed[0])
    assert claude.asked == []
    group(tmp_path, fixed, repeat=2)  # the group goes on with the new expectations
    assert claude.asked == []


def test_a_judge_that_now_applies_leaves_the_run_incomplete_until_it_is_asked(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    judges(monkeypatch)
    spam = [make_case("case-a", needs_reply=False), make_case("case-b")]
    group(tmp_path, spam, judge_model=JUDGE)
    fixed = [make_case("case-a"), make_case("case-b")]

    (data,) = rescored(tmp_path, fixed)
    assert not data["complete"]
    assert data["results"][0]["checks"]["faithful"]["pending"]
    # Resuming doesn't draft it again, nor call it complete
    claude.asked = []
    (data,) = group(tmp_path, fixed, judge_model=JUDGE)
    assert claude.asked == [] and not data["complete"]

    (data,) = rescored(tmp_path, fixed, judge_model=JUDGE, max_usd=1)
    assert data["complete"] and claude.asked == []
    assert data["results"][0]["checks"]["faithful"]["passed"] is True
    assert data["results"][0]["cost_usd"]["judge"] == pytest.approx(0.006)


def test_rescore_with_another_judge_asks_everything_again_within_the_limit(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    judges(monkeypatch)
    group(tmp_path, judge_model=JUDGE)
    before = saved(tmp_path)

    with pytest.raises(run_evals.EvalAbort, match="rejudge"):
        rescored(tmp_path, CASES, judge_model=OTHER_JUDGE, max_usd=1)
    assert saved(tmp_path) == before

    again = {"judge_model": OTHER_JUDGE, "rejudge": True}
    (data,) = rescored(tmp_path, CASES, max_usd=0.001, **again)
    asked = [r for r in data["results"] if not r["checks"]["faithful"].get("pending")]
    assert len(asked) == 1 and not data["complete"]
    assert data["judge"] == JUDGE, "the judge changes only when everything is there"
    assert data["fingerprints"]["judge_hash"] == run_evals.judge_hash(JUDGE)

    (data,) = rescored(tmp_path, CASES, max_usd=1, **again)
    assert data["complete"] and data["judge"] == OTHER_JUDGE
    assert data["fingerprints"]["judge_hash"] == run_evals.judge_hash(OTHER_JUDGE)
    for result in data["results"]:
        assert result["cost_usd"]["judge"] == pytest.approx(0.006), "not both judges"
        assert len(result["verdicts"]["faithful"]) == 2, "the old ones are kept"

    # Going back to the first judge costs nothing
    calls = judges(monkeypatch)
    (data,) = rescored(tmp_path, CASES, judge_model=JUDGE, max_usd=1, rejudge=True)
    assert data["complete"] and data["judge"] == JUDGE and calls == []


def judged_group(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    calls = judges(monkeypatch)
    group(tmp_path, judge_model=JUDGE)
    calls.clear()
    return calls


def verdicts_of(data):
    return [
        {n: (r["verdicts"][n]) for n in ("faithful", "helpful")} for r in data["results"]
    ]


@pytest.mark.parametrize("failure, max_usd", [(BAD_KEY, 1), (None, 0.001), (RATE_LIMIT, 1)])
def test_an_interrupted_rejudge_loses_no_paid_verdict(monkeypatch, tmp_path, failure, max_usd):
    judged_group(monkeypatch, tmp_path)
    paid = [r["checks"] for r in saved(tmp_path)["results"]]
    if failure:
        async def fail(**kwargs):
            raise failure

        monkeypatch.setattr(judge, "_client", NS(messages=NS(create=fail)))

    again = {"judge_model": OTHER_JUDGE, "rejudge": True, "max_usd": max_usd}
    if failure is BAD_KEY:
        with pytest.raises(run_evals.EvalAbort, match="case-a"):
            rescored(tmp_path, CASES, **again)
    else:
        rescored(tmp_path, CASES, **again)
    data = saved(tmp_path)
    assert not data["complete"] and data["judge"] == JUDGE
    for result, old in zip(data["results"], paid):
        kept = result["verdicts"]["faithful"][run_evals.judge_hash(JUDGE)]
        assert kept["passed"] == old["faithful"]["passed"]

    # The group as it was, without paying anything
    (data,) = rescored(tmp_path, CASES)
    assert data["complete"] and [r["checks"] for r in data["results"]] == paid


def test_a_verdict_comes_back_for_free_when_a_correction_is_undone(monkeypatch, tmp_path):
    calls = judged_group(monkeypatch, tmp_path)
    paid = saved(tmp_path)["results"][0]["checks"]
    spam = [make_case("case-a", needs_reply=False), *CASES[1:]]
    (data,) = rescored(tmp_path, spam)
    assert outcome(data["results"][0]["checks"]["faithful"]) == "na"
    (data,) = rescored(tmp_path, CASES)
    assert data["complete"] and data["results"][0]["checks"]["faithful"] == paid["faithful"]
    assert calls == []


def test_judge_without_a_value_asks_the_judge_of_the_group(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    calls = judges(monkeypatch)
    spam = [make_case("case-a", needs_reply=False)]
    group(tmp_path, spam, judge_model=OTHER_JUDGE)
    (data,) = rescored(tmp_path, [make_case("case-a")], judge_model=rescore.SAME_JUDGE, max_usd=1)
    assert data["complete"] and {c["model"] for c in calls} == {OTHER_JUDGE}


def test_pending_rescore_verdicts_are_named_in_the_messages(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    judges(monkeypatch)
    group(tmp_path, [make_case("case-a", needs_reply=False)], judge_model=JUDGE)
    rescored(tmp_path, [make_case("case-a")])
    with pytest.raises(SystemExit, match="rescore g --judge"):
        compare.load_group(tmp_path, "g")
    with pytest.raises(SystemExit, match="rescore g --judge"):
        common(tmp_path, [make_case("case-a")], name="g", judge_model=JUDGE)


def test_rescore_refuses_drafts_of_another_email_without_writing(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    group(tmp_path)
    before = (tmp_path / "g-r1.json").read_bytes()
    cases = json.loads(json.dumps(CASES))
    cases[0]["email"]["body"] = "Something else"
    with pytest.raises(run_evals.EvalAbort, match="input"):
        rescored(tmp_path, cases)
    assert (tmp_path / "g-r1.json").read_bytes() == before


# ------------------------------------------------------------- command line
@pytest.mark.parametrize(
    "arguments, message",
    [
        (["--repeat", "3", "--max-usd", "1"], "--repeat needs --name"),
        (["--repeat", "3", "--name", "g"], "--repeat needs --max-usd"),
        (["--name", "../g"], "--name takes"),
        (["--name", "g", "--langfuse-experiment", "x"], "can't be used with"),
    ],
)
def test_the_flags_of_repeated_runs(arguments, message):
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if not k.startswith("LANGFUSE_")}
    result = subprocess.run(
        [sys.executable, "-m", "evals.run_evals", *arguments],
        env={**env, "ANTHROPIC_API_KEY": "not-a-real-key"},
        cwd=run_evals.REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2 and message in result.stderr


# ------------------------------------------------- variants and experiments
def test_a_variant_applies_to_the_whole_group_and_is_saved_with_its_content(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    prompts = []
    original = claude.create

    async def create(**kwargs):
        prompts.append(kwargs["system"])
        return await original(**kwargs)

    monkeypatch.setattr(drafter, "client", NS(messages=NS(create=create)))
    production = drafter.PROFILES["freelance"].prompt
    (data,) = group(tmp_path, variant="no_unbacked_extras")
    assert all("Don't confirm or accept anything" in p for p in prompts) and len(prompts) == 3
    assert drafter.PROFILES["freelance"].prompt == production
    assert "NO_CONFIRMING" in data["fingerprints"]["variant"]["content"]


def test_an_experiment_with_a_configuration_error_exits_with_it(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    claude.fail = {"case-a": BAD_KEY}

    def run_experiment(client, run_case, checks, cases, *args):
        async def every():
            return [await run_case(c, MODEL, None) for c in cases]

        outputs = asyncio.run(every())
        items = [NS(item=NS(id=o["id"]), output=o) for o in outputs]
        return NS(item_results=items, experiment_url="u")

    monkeypatch.setattr(langfuse_experiment, "run_experiment", run_experiment)
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(CASES))
    options = {"run_name": "x", "prompt_variant": None, "prompt_version": "v"}
    with pytest.raises(SystemExit, match="AuthenticationError"):
        run_evals.main(MODEL, 1, None, options, cases_file=path, out_dir=tmp_path)
    assert claude.asked == ["case-a"]
    assert not (tmp_path / "x.json").exists()


def test_an_incomplete_group_exits_with_an_error(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    claude.fail = {"case-b": RATE_LIMIT}
    with pytest.raises(SystemExit, match="INCOMPLETE"):
        common(tmp_path, name="g")
    claude.fail = {}
    common(tmp_path, name="g")
    assert saved(tmp_path)["complete"]


# ------------------------------------------------------- a judge out of reach
def faulty_judges(monkeypatch, times, error=RATE_LIMIT):
    """The helpfulness judge fails `times` times. Returns what each call asked."""
    asked, failed = [], []

    async def create(**kwargs):
        schema = kwargs["output_config"]["format"]["schema"]["properties"]
        kind = "helpful" if "unaddressed_points" in schema else "faithful"
        asked.append(kind)
        if kind == "helpful" and len(failed) < times:
            failed.append(kind)
            raise error
        answer = {"unsupported_claims": [], "unaddressed_points": []}
        return NS(
            content=[NS(type="text", text=json.dumps(answer))],
            usage=NS(input_tokens=1000, output_tokens=100),
        )

    monkeypatch.setattr(judge, "_client", NS(messages=NS(create=create)))
    return asked


def test_a_judge_out_of_reach_keeps_the_draft_and_only_it_is_asked_again(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    asked = faulty_judges(monkeypatch, 1)
    (data,) = group(tmp_path, CASES[:1], judge_model=JUDGE)
    (result,) = data["results"]
    assert result["draft"] and result["checks"]["faithful"]["passed"] is True
    assert result["checks"]["helpful"]["retry"] and not data["complete"]

    claude.asked.clear()
    asked.clear()
    (data,) = group(tmp_path, CASES[:1], judge_model=JUDGE)
    assert claude.asked == [] and asked == ["helpful"]
    assert data["complete"] and data["results"][0]["checks"]["helpful"]["passed"]
    assert data["results"][0]["cost_usd"]["judge"] == pytest.approx(0.006)
    assert data["spent_usd"] == pytest.approx(0.106)


def test_rescore_leaves_a_judge_to_retry_for_the_group_or_asks_it(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    faulty_judges(monkeypatch, 1)
    group(tmp_path, CASES[:1], judge_model=JUDGE)
    (data,) = rescored(tmp_path, CASES[:1])
    assert data["results"][0]["checks"]["helpful"]["retry"]
    (data,) = rescored(tmp_path, CASES[:1], judge_model=JUDGE, max_usd=1)
    assert data["complete"]


def test_a_common_run_with_a_judge_out_of_reach_is_not_complete(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    faulty_judges(monkeypatch, 5)
    common(tmp_path, CASES[:1], judge_model=JUDGE)
    data = json.loads((tmp_path / f"{MODEL}.json").read_text())
    assert data["results"][0]["draft"] and not data["complete"]


def test_the_case_that_aborts_is_counted_as_spent(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    faulty_judges(monkeypatch, 1, BAD_KEY)
    with pytest.raises(run_evals.EvalAbort):
        group(tmp_path, CASES[:1], judge_model=JUDGE)
    assert saved(tmp_path)["spent_usd"] == pytest.approx(0.103)
    assert saved(tmp_path)["results"] == []


def test_the_limit_counts_what_the_judges_cost(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    judges(monkeypatch, tokens=1_000_000)  # USD 2 a call, the draft 0.10
    group(tmp_path, judge_model=JUDGE, max_usd=1)
    assert claude.asked == ["case-a"]


@pytest.mark.parametrize("amount", ["0", "-1", "nan", "inf", "x"])
def test_the_limit_must_be_a_positive_amount(capsys, amount):
    with pytest.raises(SystemExit) as stop:
        run_evals.cli(["--max-usd", amount])
    assert stop.value.code == 2 and "--max-usd" in capsys.readouterr().err


# ------------------------------------------------------- what a change changes
def test_a_401_while_rescoring_aborts(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    group(tmp_path, [make_case("case-a", needs_reply=False)], judge_model=JUDGE)
    faulty_judges(monkeypatch, 1, BAD_KEY)
    with pytest.raises(run_evals.EvalAbort, match="AuthenticationError"):
        rescored(tmp_path, [make_case("case-a")], judge_model=JUDGE, max_usd=1)


def test_rescore_updates_the_scoring_hash(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    group(tmp_path)
    monkeypatch.setattr(run_evals, "scoring_hash", lambda: "newer")
    (data,) = rescored(tmp_path, CASES)
    assert data["fingerprints"]["scoring_hash"] == "newer"


@pytest.mark.parametrize(
    "key, value",
    [
        ("business_info", "Open on Mondays."),
        ("history", {"error": True}),
        ("clients", [{"name": "Acme"}]),
        ("profile", "hr"),
    ],
)
def test_everything_the_agent_receives_is_in_the_input_hash(key, value):
    case = make_case("case-a")
    assert run_evals.input_hash({**case, key: value}) != run_evals.input_hash(case)


@pytest.mark.parametrize("name", ["judge.py", "helpful_rules.py"])
def test_the_judge_hash_follows_its_files(monkeypatch, tmp_path, name):
    for source in ("judge.py", "helpful_rules.py"):
        (tmp_path / source).write_text("x = 1")
    monkeypatch.setattr(run_evals, "SOURCE_DIR", tmp_path)
    first = run_evals.judge_hash(JUDGE)
    (tmp_path / name).write_text("x = 2")
    assert run_evals.judge_hash(JUDGE) != first
    assert run_evals.judge_hash(None) is None


def test_a_single_case_sends_langfuse_no_score_for_null_or_not_applicable(monkeypatch):
    from contextlib import contextmanager

    scored = []

    @contextmanager
    def eval_case(case_id, model):
        yield NS(score=lambda name, *args: scored.append(name), finish=lambda *args: None)

    async def run(case, model, judge_model):
        checks = {
            "reply": {"passed": True, "detail": "d"},
            "faithful": {"passed": None, "detail": "no verdict"},
            "helpful": {"applies": False, "passed": None, "detail": "n/a"},
        }
        return {"checks": checks}

    monkeypatch.setattr(run_evals.tracing, "eval_case", eval_case)
    monkeypatch.setattr(run_evals, "_run_case", run)
    asyncio.run(run_evals._traced_case(CASES[0], MODEL, JUDGE))
    assert scored == ["reply"]


@pytest.mark.parametrize(
    "expected, content, tools",
    [
        ({}, "na", "na"),
        ({"must_contain": ["Hello"]}, "pass", "na"),
        ({"must_not_contain": ["bye"]}, "pass", "na"),
        ({"must_contain_any": [["Hello"]]}, "pass", "na"),
        ({"must_call": ["find_order"]}, "na", "fail"),
        ({"must_not_call": ["find_order"]}, "na", "pass"),
    ],
)
def test_content_and_tools_apply_only_when_something_is_expected(expected, content, tools):
    draft = Draft(
        needs_reply=True, draft="Hello", internal_notes="n",
        intent="general_inquiry", urgency="low",
    )
    checks = deterministic_checks(make_case("x", **expected)["expected"], draft, [])
    assert (outcome(checks["content"]), outcome(checks["tools"])) == (content, tools)


def test_an_experiment_never_overwrites_a_saved_run(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    (tmp_path / "x.json").write_text("paid for")
    options = {"run_name": "x", "prompt_variant": None, "prompt_version": "v"}
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(CASES))
    with pytest.raises(SystemExit, match="another run name"):
        run_evals.main(MODEL, 1, None, options, cases_file=path, out_dir=tmp_path)
    assert claude.asked == [] and (tmp_path / "x.json").read_text() == "paid for"


def test_an_abort_while_retrying_keeps_the_verdict_that_arrived(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)

    def answering(fails):
        async def create(**kwargs):
            schema = kwargs["output_config"]["format"]["schema"]["properties"]
            kind = "helpful" if "unaddressed_points" in schema else "faithful"
            if kind in fails:
                raise fails[kind]
            answer = {"unsupported_claims": [], "unaddressed_points": []}
            return NS(
                content=[NS(type="text", text=json.dumps(answer))],
                usage=NS(input_tokens=1000, output_tokens=100),
            )

        monkeypatch.setattr(judge, "_client", NS(messages=NS(create=create)))

    answering({"faithful": RATE_LIMIT, "helpful": RATE_LIMIT})
    group(tmp_path, CASES[:1], judge_model=JUDGE)
    answering({"helpful": BAD_KEY})
    with pytest.raises(run_evals.EvalAbort):
        group(tmp_path, CASES[:1], judge_model=JUDGE)
    checks = saved(tmp_path)["results"][0]["checks"]
    assert checks["faithful"]["passed"] is True and checks["helpful"]["retry"]
    assert saved(tmp_path)["spent_usd"] == pytest.approx(0.103)


def test_the_judge_of_a_group_with_missing_cases_can_still_change(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    judges(monkeypatch)
    claude.fail = {"case-c": RATE_LIMIT}
    group(tmp_path, judge_model=JUDGE)
    (data,) = rescored(tmp_path, CASES, judge_model=OTHER_JUDGE, max_usd=1, rejudge=True)
    assert data["judge"] == OTHER_JUDGE and not data["complete"]
    claude.fail = {}
    (data,) = group(tmp_path, judge_model=OTHER_JUDGE)
    assert data["complete"]


def test_no_run_is_complete_while_the_judge_of_the_group_is_changing(monkeypatch, tmp_path):
    FakeClaude(monkeypatch)
    judges(monkeypatch)
    group(tmp_path, CASES[:1], repeat=2, judge_model=JUDGE)
    again = {"judge_model": OTHER_JUDGE, "rejudge": True}
    rescored(tmp_path, CASES[:1], max_usd=0.001, **again)  # only the first run fits
    assert not saved(tmp_path, 1)["results"][0]["checks"]["faithful"].get("pending")
    assert saved(tmp_path, 2)["results"][0]["checks"]["faithful"]["pending"]
    assert not saved(tmp_path, 1)["complete"] and saved(tmp_path, 1)["judge"] == JUDGE
