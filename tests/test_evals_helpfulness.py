"""
The tool_args check and the helpfulness judge of the evals (evals/run_evals.py,
evals/judge.py), and how both reach the results and the Langfuse scores.
No API calls and no network: Claude and Langfuse are fakes.
"""

import asyncio
import inspect
import json
from contextlib import contextmanager
from types import SimpleNamespace as NS

import pytest

import langfuse
from agent import drafter, tracing
from agent.models import Draft
from agent.tools import TOOL_FIND_POLICY
from agent.profiles import PROFILES
from evals import check_helpfulness_judge, judge, langfuse_experiment
from evals.helpful_rules import HELPFUL_RULES
from evals.judge import NoVerdict
from evals.run_evals import CHECKS, JUDGED_CHECKS, args_not_matched, run_case, score
from evals.scoring import outcome

BASE = {
    "intent": ["order_status"],
    "urgency": ["low"],
    "alert": False,
    "must_contain": [],
    "must_not_contain": [],
}
WITH_ORDER = {**BASE, "must_call_with": {"find_order": {"order_id": "1002"}}}


def call(tool, **given):
    return {"tool": tool, "input": given, "result": "r"}


def a_draft(text="Order 1002 is on its way.", needs_reply=True):
    return Draft(
        needs_reply=needs_reply,
        draft=text,
        internal_notes="n",
        intent="order_status",
        urgency="low",
    )


def tool_args(expected, calls):
    return score(expected, a_draft(), calls)["tool_args"][0]


# ------------------------------------------------------------------ tool_args
def test_tool_args_is_one_of_the_checks():
    assert "tool_args" in CHECKS


def test_a_call_with_the_expected_argument_passes():
    assert tool_args(WITH_ORDER, [call("find_order", order_id="1002")])


def test_a_call_with_another_value_fails():
    assert not tool_args(WITH_ORDER, [call("find_order", order_id="1003")]), (
        "Calling the tool is not enough: it has to be about the right order"
    )


def test_a_call_without_the_argument_fails():
    assert not tool_args(WITH_ORDER, [call("find_order")])
    assert not tool_args(WITH_ORDER, [call("find_order", email="1002")]), (
        "The value under another key is not the argument"
    )


def test_no_call_at_all_fails_when_arguments_are_expected():
    assert not tool_args(WITH_ORDER, [])


def test_the_same_arguments_on_another_tool_do_not_count():
    assert not tool_args(WITH_ORDER, [call("search_docs", order_id="1002")])


def test_without_must_call_with_the_check_does_not_apply():
    assert tool_args(BASE, [])
    assert tool_args(BASE, [call("find_order", order_id="whatever")])
    assert tool_args({**BASE, "must_call_with": {}}, [])
    ok, detail = score(BASE, a_draft(), [])["tool_args"]
    assert ok and "no call" not in detail


def test_strings_are_compared_trimmed_and_ignoring_case():
    expected = {**BASE, "must_call_with": {"find_policy": {"topic": "payment_methods"}}}
    assert tool_args(expected, [call("find_policy", topic="  Payment_Methods ")])
    spaced = {**BASE, "must_call_with": {"find_order": {"order_id": " 1002 "}}}
    assert tool_args(spaced, [call("find_order", order_id="1002")])
    assert not tool_args(expected, [call("find_policy", topic="payment methods")]), (
        "Only trimming and case are forgiven, not other spellings"
    )


def test_extra_arguments_are_fine_but_every_expected_one_is_needed():
    expected = {**BASE, "must_call_with": {"find_order": {"order_id": "1002", "email": "a@b.c"}}}
    assert tool_args(expected, [call("find_order", order_id="1002", email="A@B.C", x=1)])
    assert not tool_args(expected, [call("find_order", order_id="1002")])
    assert not tool_args(expected, [call("find_order", order_id="1002", email="z@b.c")])


def test_the_arguments_must_come_from_the_same_call():
    expected = {**BASE, "must_call_with": {"find_order": {"order_id": "1002", "email": "a@b.c"}}}
    split = [call("find_order", order_id="1002"), call("find_order", email="a@b.c")]
    assert not tool_args(expected, split), "Half of the arguments in each call is no call"


def test_any_call_to_the_tool_may_match_not_only_the_first_or_the_last():
    calls = [
        call("find_order", order_id="1003"),
        call("find_order", order_id="1002"),
        call("find_order", order_id="1004"),
    ]
    assert tool_args(WITH_ORDER, calls)
    assert tool_args(WITH_ORDER, calls[::-1])
    assert not tool_args(WITH_ORDER, [calls[0], calls[2]])


def test_every_tool_named_needs_a_matching_call():
    expected = {
        **BASE,
        "must_call_with": {
            "find_order": {"order_id": "1002"},
            "find_policy": {"topic": "shipping"},
        },
    }
    order = call("find_order", order_id="1002")
    assert tool_args(expected, [order, call("find_policy", topic="shipping")])
    assert not tool_args(expected, [order])
    assert not tool_args(expected, [order, call("find_policy", topic="returns")])


def test_other_values_are_compared_as_they_are():
    expected = {**BASE, "must_call_with": {"find_order": {"order_id": 1002}}}
    assert tool_args(expected, [call("find_order", order_id=1002)])
    assert not tool_args(expected, [call("find_order", order_id="1002")])


def test_a_failure_says_what_was_expected_and_what_was_called():
    ok, detail = score(WITH_ORDER, a_draft(), [call("find_order", order_id="1003")])[
        "tool_args"
    ]
    assert not ok
    assert "1002" in detail and "1003" in detail


def test_args_not_matched_lists_only_the_unmet_tools():
    wanted = {"find_order": {"order_id": "1002"}, "find_policy": {"topic": "returns"}}
    assert args_not_matched(wanted, [call("find_order", order_id="1002")]) == {
        "find_policy": {"topic": "returns"}
    }


def test_tool_args_does_not_change_the_other_checks():
    checks = score(WITH_ORDER, a_draft(), [])
    assert not checks["tool_args"][0]
    assert checks["tools"][0], "must_call is a separate decision"


# ------------------------------------------------- the cases.json expectations
CASES = json.loads((check_helpfulness_judge.EVALS_DIR / "cases.json").read_text())
WITH_ARGS = [c for c in CASES if c["expected"].get("must_call_with")]


def test_some_cases_say_which_arguments_are_right():
    assert len(WITH_ARGS) >= 6


def test_every_expected_call_is_also_a_required_call_and_a_real_value():
    policy_topics = TOOL_FIND_POLICY["input_schema"]["properties"]["topic"]["enum"]
    for case in WITH_ARGS:
        expected = case["expected"]
        for tool, wanted in expected["must_call_with"].items():
            assert tool in expected["must_call"], case["id"]
            assert tool != "search_docs", "A free-text query has no exact right value"
            if tool == "find_policy":
                assert wanted["topic"] in policy_topics, case["id"]
            if tool == "find_order":
                # The number must be written in the email the case sends
                assert wanted["order_id"] in case["email"]["body"] + case["email"].get(
                    "thread", ""
                ), case["id"]


# ------------------------------------------------------------------ the judge
def fake_claude(monkeypatch, answer):
    """Replaces the judge's Claude client; returns the requests it got."""
    requests = []

    async def create(**kwargs):
        requests.append(kwargs)
        return NS(content=[NS(type="text", text=json.dumps(answer))])

    monkeypatch.setattr(judge, "_client", NS(messages=NS(create=create)))
    return requests


EMAIL = {"sender": "a@b.com", "subject": "Hi", "body": "NEW", "thread": "OLD"}
CALLS = [{"tool": "find_order", "input": {"order_id": "1"}, "result": "RESULT"}]


def helpfulness(profile="store", model="judge-model"):
    return asyncio.run(judge.judge_helpfulness(EMAIL, CALLS, "THE DRAFT", profile, model))


def test_a_draft_with_unaddressed_points_is_not_helpful(monkeypatch):
    fake_claude(monkeypatch, {"unaddressed_points": ["the date"], "helpful": False})
    verdict = helpfulness()
    assert verdict == {"unaddressed_points": ["the date"], "helpful": False}


def test_a_draft_with_no_unaddressed_points_is_helpful(monkeypatch):
    fake_claude(monkeypatch, {"unaddressed_points": [], "helpful": True})
    assert helpfulness()["helpful"] is True


def test_the_list_decides_not_the_boolean_the_model_wrote(monkeypatch):
    fake_claude(monkeypatch, {"unaddressed_points": ["the date"], "helpful": True})
    assert helpfulness()["helpful"] is False
    fake_claude(monkeypatch, {"unaddressed_points": [], "helpful": False})
    assert helpfulness()["helpful"] is True


def test_the_helpfulness_judge_sends_its_own_prompt_schema_and_the_evidence(monkeypatch):
    requests = fake_claude(monkeypatch, {"unaddressed_points": [], "helpful": True})
    helpfulness()
    (request,) = requests
    assert request["model"] == "judge-model"
    assert request["system"] == judge.helpful_prompt("store") != judge.JUDGE_PROMPT
    schema = request["output_config"]["format"]["schema"]
    assert schema is judge.HELPFUL_SCHEMA
    assert set(schema["required"]) == {"unaddressed_points", "helpful"}
    (message,) = request["messages"]
    for piece in ["a@b.com", "NEW", "OLD", "find_order", "RESULT", "<draft>\nTHE DRAFT"]:
        assert piece in message["content"]


def system_prompt_for(monkeypatch, profile):
    requests = fake_claude(monkeypatch, {"unaddressed_points": [], "helpful": True})
    helpfulness(profile)
    return requests[0]["system"]


def test_the_profile_reaches_the_prompt_with_its_own_rules_and_not_the_others(monkeypatch):
    assert set(HELPFUL_RULES) == set(PROFILES), "every agent profile has judging rules"
    for profile, rules in HELPFUL_RULES.items():
        system = system_prompt_for(monkeypatch, profile)
        assert rules.strip() in system
        for other, other_rules in HELPFUL_RULES.items():
            if other != profile:
                assert other_rules.strip() not in system, f"{other} rules leaked into {profile}"


def test_the_prompt_is_the_universal_part_plus_the_rules(monkeypatch):
    for profile in HELPFUL_RULES:
        system = system_prompt_for(monkeypatch, profile)
        assert "Step 1. List the points" in system
        assert "{rules}" not in system and "{profile}" not in system
        assert f"({profile})" in system


def test_the_judge_never_reads_the_agents_system_prompts(monkeypatch):
    for profile in PROFILES:
        system = system_prompt_for(monkeypatch, profile)
        assert PROFILES[profile].prompt[:200] not in system


def test_an_unknown_profile_is_an_error_not_a_default(monkeypatch):
    requests = fake_claude(monkeypatch, {"unaddressed_points": [], "helpful": True})
    with pytest.raises(ValueError, match="nonexistent"):
        helpfulness("nonexistent")
    assert requests == [], "no request is sent with a made-up standard"


def test_the_profile_is_required():
    parameter = inspect.signature(judge.judge_helpfulness).parameters["profile"]
    assert parameter.default is inspect.Parameter.empty, "no silent default profile"


def test_the_faithfulness_judge_still_uses_its_own_prompt_and_list(monkeypatch):
    requests = fake_claude(
        monkeypatch, {"unsupported_claims": ["x"], "faithful": True}
    )
    verdict = asyncio.run(judge.judge(EMAIL, CALLS, "D", "m"))
    assert verdict == {"unsupported_claims": ["x"], "faithful": False}
    assert requests[0]["system"] == judge.JUDGE_PROMPT
    assert requests[0]["output_config"]["format"]["schema"] is judge.JUDGE_SCHEMA


# ----------------------------------------------- the judges inside run_case
def claude_drafts(monkeypatch, draft_fields, tool_use=None):
    """The agent's Claude: optionally asks for one tool, then answers."""
    answer = {"internal_notes": "N", "intent": "order_status", "urgency": "low", **draft_fields}
    responses = []
    if tool_use:
        responses.append(
            NS(
                stop_reason="tool_use",
                content=[NS(type="tool_use", id="t1", name=tool_use[0], input=tool_use[1])],
            )
        )
    responses.append(
        NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps(answer))])
    )

    async def create(**kwargs):
        return responses.pop(0)

    monkeypatch.setattr(drafter, "client", NS(messages=NS(create=create)))


def fake_judges(monkeypatch, faithful=True, helpful=True):
    seen = []

    async def faithful_judge(email, calls, text, model):
        seen.append(("faithful", model))
        return {"faithful": faithful, "unsupported_claims": [] if faithful else ["claim"]}

    async def helpful_judge(email, calls, text, profile, model):
        seen.append(("helpful", model, calls, profile))
        return {"helpful": helpful, "unaddressed_points": [] if helpful else ["the date"]}

    monkeypatch.setattr("evals.run_evals.judge", faithful_judge)
    monkeypatch.setattr("evals.run_evals.judge_helpfulness", helpful_judge)
    return seen


CASE = {
    "id": "c",
    "profile": "store",
    "email": {"sender": "customer@example.com", "subject": "s", "body": "Where is order 1002?"},
    "expected": {**WITH_ORDER, "must_call": ["find_order"]},
}


def run(case=CASE, judge_model="judge-model"):
    return asyncio.run(run_case(case, "m", asyncio.Semaphore(1), judge_model))


def test_with_a_judge_both_verdicts_and_tool_args_are_checks(monkeypatch):
    claude_drafts(
        monkeypatch, {"draft": "Order 1002 is on its way."}, ("find_order", {"order_id": "1002"})
    )
    seen = fake_judges(monkeypatch, faithful=True, helpful=False)
    checks = run()["checks"]
    assert set(checks) == set(CHECKS) | set(JUDGED_CHECKS)
    assert checks["tool_args"]["passed"]
    assert checks["faithful"] == {"passed": True, "detail": "unsupported=[]"}
    assert checks["helpful"] == {"passed": False, "detail": "unaddressed=['the date']"}
    assert ("faithful", "judge-model") in seen
    # The judge gets the recorded calls with their results, not the model's account
    helpful_call = next(s for s in seen if s[0] == "helpful")
    assert helpful_call[2][0]["tool"] == "find_order"


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_run_case_gives_the_helpfulness_judge_the_profile_of_the_case(monkeypatch, profile):
    claude_drafts(monkeypatch, {"draft": "Hi."})
    seen = fake_judges(monkeypatch)
    run({**CASE, "profile": profile, "expected": BASE})
    helpful_call = next(s for s in seen if s[0] == "helpful")
    assert helpful_call[3] == profile


def test_without_a_judge_there_is_no_helpful_check(monkeypatch):
    claude_drafts(monkeypatch, {"draft": "Hi."}, ("find_order", {"order_id": "1003"}))
    checks = run(judge_model=None)["checks"]
    assert set(checks) == set(CHECKS)
    assert not checks["tool_args"]["passed"], "tool_args needs no judge"


def never_judge(monkeypatch):
    async def never(*args, **kwargs):
        raise AssertionError("nothing to judge")

    monkeypatch.setattr("evals.run_evals.judge", never)
    monkeypatch.setattr("evals.run_evals.judge_helpfulness", never)


def test_no_judge_applies_when_no_reply_was_expected(monkeypatch):
    claude_drafts(monkeypatch, {"needs_reply": False, "draft": ""})
    never_judge(monkeypatch)
    case = {**CASE, "expected": {**BASE, "needs_reply": False}}
    checks = run(case)["checks"]
    for name in JUDGED_CHECKS:
        assert outcome(checks[name]) == "na", name


def test_no_judge_applies_to_an_unexpected_reply_to_spam(monkeypatch):
    claude_drafts(monkeypatch, {"draft": "Hi."})
    never_judge(monkeypatch)
    checks = run({**CASE, "expected": {**BASE, "needs_reply": False}})["checks"]
    assert outcome(checks["reply"]) == "fail", "the mistake is counted by reply"
    assert outcome(checks["faithful"]) == outcome(checks["helpful"]) == "na"


def test_a_missing_reply_fails_helpful_and_faithful_does_not_apply(monkeypatch):
    claude_drafts(monkeypatch, {"needs_reply": False, "draft": ""})
    never_judge(monkeypatch)
    checks = run()["checks"]
    assert outcome(checks["helpful"]) == "fail"
    assert outcome(checks["faithful"]) == "na"


@pytest.mark.parametrize("name, other", [("judge", "helpful"), ("judge_helpfulness", "faithful")])
def test_a_judge_without_a_verdict_is_asked_twice_and_leaves_null(monkeypatch, name, other):
    claude_drafts(monkeypatch, {"draft": "Hi."}, ("find_order", {"order_id": "1002"}))
    fake_judges(monkeypatch)
    asked = []

    async def silent(*args):
        asked.append(1)
        raise NoVerdict("cut")

    monkeypatch.setattr(f"evals.run_evals.{name}", silent)
    checks = run()["checks"]
    failed = "faithful" if name == "judge" else "helpful"
    assert len(asked) == 2
    assert checks[failed]["passed"] is None and outcome(checks[failed]) == "unknown"
    assert checks[other]["passed"] is True, "The other judge is unaffected"


def test_an_unexpected_judge_error_is_not_a_failure_of_the_agent(monkeypatch):
    claude_drafts(monkeypatch, {"draft": "Hi."}, ("find_order", {"order_id": "1002"}))
    fake_judges(monkeypatch)

    async def broken(*args):
        raise RuntimeError("bug")

    monkeypatch.setattr("evals.run_evals.judge", broken)
    with pytest.raises(RuntimeError):
        run()


# ------------------------------------------------------------ Langfuse scores
class FakeObservation:
    def __init__(self, kwargs):
        self.kwargs = kwargs
        self.scores = []
        self.updates = []

    def update(self, **kwargs):
        self.updates.append(kwargs)

    def score_trace(self, **kwargs):
        self.scores.append(kwargs)


class FakeClient:
    def __init__(self):
        self.observations = []

    @contextmanager
    def start_as_current_observation(self, **kwargs):
        observation = FakeObservation(kwargs)
        self.observations.append(observation)
        yield observation


@pytest.fixture
def traced(monkeypatch):
    client = FakeClient()

    @contextmanager
    def propagate_attributes(**kwargs):
        yield

    monkeypatch.setattr(tracing, "_client", client)
    monkeypatch.setattr(tracing, "_capture_content", False)
    monkeypatch.setattr(langfuse, "propagate_attributes", propagate_attributes)
    return client


def test_a_traced_case_gets_a_score_for_tool_args_and_for_helpful(monkeypatch, traced):
    claude_drafts(monkeypatch, {"draft": "Hi."}, ("find_order", {"order_id": "1003"}))
    fake_judges(monkeypatch, helpful=False)
    run()
    root = next(o for o in traced.observations if o.kwargs["name"] == "eval-case")
    scores = {s["name"]: s for s in root.scores}
    assert scores["tool_args_ok"]["value"] == 0 and scores["tool_args_ok"]["data_type"] == "BOOLEAN"
    assert "1003" in scores["tool_args_ok"]["comment"]
    assert scores["helpful_ok"]["value"] == 0
    assert scores["helpful_ok"]["comment"] == "unaddressed=['the date']"
    assert scores["faithful_ok"]["value"] == 1
    assert root.updates[-1]["output"]["failed_checks"] == ["tool_args", "helpful"]
    names = [o.kwargs["name"] for o in traced.observations]
    assert "judge" in names and "judge-helpful" in names
    assert {o.kwargs["as_type"] for o in traced.observations if o.kwargs["name"].startswith("judge")} == {
        "evaluator"
    }


def result(**checks):
    return {
        "id": "c",
        "checks": {name: {"passed": ok, "detail": f"d-{name}"} for name, ok in checks.items()},
    }


def test_the_experiment_scores_include_tool_args_and_helpful():
    (evaluator,) = langfuse_experiment.make_evaluators()
    scores = evaluator(output=result(tool_args=True, helpful=False))
    assert [(s.name, s.value, s.comment) for s in scores] == [
        ("tool_args_ok", 1, "d-tool_args"),
        ("helpful_ok", 0, "d-helpful"),
        ("all_checks_ok", 0, None),
    ]


def test_all_checks_ok_needs_helpful_and_tool_args():
    (evaluator,) = langfuse_experiment.make_evaluators()
    everything = dict.fromkeys(CHECKS + JUDGED_CHECKS, True)
    assert evaluator(output=result(**everything))[-1].value == 1
    for name in ["tool_args", "helpful"]:
        assert evaluator(output=result(**{**everything, name: False}))[-1].value == 0


def test_run_level_rates_for_tool_args_and_helpful():
    (run_evaluator,) = langfuse_experiment.make_run_evaluators(CHECKS + JUDGED_CHECKS)
    (evaluator,) = langfuse_experiment.make_evaluators()
    everything = dict.fromkeys(CHECKS + JUDGED_CHECKS, True)
    outputs = [result(**everything), result(**{**everything, "helpful": False})]
    items = [NS(evaluations=evaluator(output=o)) for o in outputs]
    rates = {r.name: (r.value, r.comment) for r in run_evaluator(item_results=items)}
    assert rates["helpful_ok_rate"] == (0.5, "1/2 cases")
    assert rates["tool_args_ok_rate"] == (1.0, "2/2 cases")
    assert rates["all_checks_ok_rate"] == (0.5, "1/2 cases")


# ------------------------------------------------- the calibration set itself
CALIBRATION = json.loads(
    (check_helpfulness_judge.EVALS_DIR / "helpfulness_judge_cases.json").read_text()
)


def test_every_calibration_case_has_a_valid_profile_split_and_unique_id():
    assert len({c["id"] for c in CALIBRATION}) == len(CALIBRATION)
    for case in CALIBRATION:
        assert case["profile"] in HELPFUL_RULES, case["id"]
        assert case["split"] in {"dev", "holdout"}, case["id"]
        assert isinstance(case["helpful"], bool), case["id"]
        assert case["why"] and case["draft"] and case["email"]["body"], case["id"]
        assert case["id"].startswith(case["split"]), "the id says which split it is in"


def test_the_calibration_set_is_balanced_in_each_split_and_leans_on_freelance():
    assert {c["split"] for c in CALIBRATION} == {"dev", "holdout"}
    for split in ["dev", "holdout"]:
        part = [c for c in CALIBRATION if c["split"] == split]
        useful = sum(c["helpful"] for c in part)
        assert 0.3 <= useful / len(part) <= 0.7, split
        assert any(c["tool_calls"] for c in part), split
        assert any(not c["tool_calls"] for c in part), split
        freelance = [c for c in part if c["profile"] == "freelance"]
        assert len(freelance) >= len(part) / 2, f"freelance is the profile in real use ({split})"
        for label in [True, False]:
            assert any(c["helpful"] is label for c in freelance), (split, label)


def test_each_profile_in_the_set_has_both_labels():
    for profile in {c["profile"] for c in CALIBRATION}:
        labels = {c["helpful"] for c in CALIBRATION if c["profile"] == profile}
        assert labels == {True, False}, profile


def test_the_summary_counts_agreement_misses_and_false_alarms():
    cases = [{"helpful": True}, {"helpful": True}, {"helpful": False}, {"helpful": False}]
    verdicts = [{"helpful": True}, {"helpful": False}, {"helpful": False}, {"helpful": True}]
    assert check_helpfulness_judge.summarize(cases, verdicts) == {
        "agreement": "2/4",
        "unhelpful_caught": "1/2",
        "false_alarms": "1/2",
    }
