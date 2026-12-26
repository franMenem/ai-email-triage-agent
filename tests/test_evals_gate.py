"""
gate.py, the CI check: what blocks, what is only reported and what can't be measured.
No API calls: Claude and the judges are fakes.
"""

import json
import re
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest
import yaml

from agent import drafter
from agent.prompts import CLIENT_PROFILE_SECTION, with_client_history
from evals import compare, gate, judge, prompt_variants, run_evals
from tests.test_evals_runs import BAD_KEY, JUDGE, MODEL, RATE_LIMIT, TOKENS, make_case

CASES = [make_case(f"case-{n}") for n in "abcd"]
ALWAYS = ["reply", "intent", "urgency", "alert", "content", "tools", "faithful", "helpful"]


class Fakes:
    """The agent and the judges. `intent` / `invented`: {case: how many of the next
    runs it gets wrong}. `mute`: cases whose faithfulness judge gives no verdict."""

    def __init__(self, monkeypatch):
        self.asked, self.intent, self.invented = [], {}, {}
        self.fail, self.mute, self.systems = {}, set(), []
        self.hiccup = {}  # {case: number of the call that fails, once}
        self.judge_down = {}  # {case: how many judge calls fail}
        monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
        monkeypatch.setattr(drafter, "client", NS(messages=NS(create=self.draft)))
        monkeypatch.setattr(judge, "_client", NS(messages=NS(create=self.judge)))

    async def draft(self, **kwargs):
        case_id = kwargs["messages"][0]["content"].split("Subject: ")[1].split("\n")[0]
        self.asked.append(case_id)
        self.systems.append(kwargs["system"])
        if case_id in self.fail and self.asked.count(case_id) >= self.fail[case_id][0]:
            raise self.fail[case_id][1]
        if self.hiccup.get(case_id) == self.asked.count(case_id):
            raise RATE_LIMIT
        wrong = self.intent.get(case_id, 0) > 0
        self.intent[case_id] = self.intent.get(case_id, 0) - 1
        answer = {
            "needs_reply": True,
            "draft": f"Hello, about {case_id}.",
            "internal_notes": "n",
            "intent": "complaint" if wrong else "general_inquiry",
            "urgency": "low",
        }
        return NS(
            stop_reason="end_turn",
            content=[NS(type="text", text=json.dumps(answer))],
            usage=NS(input_tokens=TOKENS, output_tokens=0),
        )

    async def judge(self, **kwargs):
        text = str(kwargs["messages"])
        case_id = re.search(r"Hello, about ([a-z-]+)\.", text).group(1)
        if self.judge_down.get(case_id, 0) > 0:
            self.judge_down[case_id] -= 1
            raise RATE_LIMIT
        schema = kwargs["output_config"]["format"]["schema"]
        if "unsupported_claims" not in schema["properties"]:
            answer = {"unaddressed_points": []}
        else:
            if case_id in self.mute:
                return NS(content=[], stop_reason="max_tokens")
            bad = self.invented.get(case_id, 0) > 0
            self.invented[case_id] = self.invented.get(case_id, 0) - 1
            answer = {"unsupported_claims": ["made up"] if bad else []}
        return NS(content=[NS(type="text", text=json.dumps(answer))])


def baseline(cases=CASES, **minimums):
    return {
        "model": MODEL,
        "judge": JUDGE,
        "judge_hash": run_evals.judge_hash(JUDGE),
        "scoring_hash": run_evals.scoring_hash(),
        "code_hash": "older",
        "minimums": {"fails": 2, "judge_cases": 3, "informative": [], **minimums},
        "cases": {
            c["id"]: {
                "input_hash": run_evals.input_hash(c),
                "expected_hash": run_evals.expected_hash(c),
                "passed_always": ALWAYS,
            }
            for c in cases
        },
    }


def run_gate(tmp_path, base=None, cases=CASES, *extra):
    (tmp_path / "cases.json").write_text(json.dumps(cases))
    if base is not None:
        (tmp_path / "baseline.json").write_text(json.dumps(base))
    return gate.main(
        ["--baseline", str(tmp_path / "baseline.json"),
         "--cases", str(tmp_path / "cases.json"),
         "--max-usd", "100", "--concurrency", "1",
         "--summary", str(tmp_path / "summary.md"), *extra]
    )


def summary(tmp_path):
    return (tmp_path / "summary.md").read_text()


def test_nothing_broken_is_approved_with_one_run(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    assert run_gate(tmp_path, baseline()) == gate.APPROVED
    assert fakes.asked == ["case-a", "case-b", "case-c", "case-d"]
    text = summary(tmp_path)
    assert "APPROVED" in text and "Commit measured: `" in text
    assert "since the baseline: changed" in text


def test_a_confirmed_failure_is_a_regression(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    fakes.intent = {"case-b": 2}
    assert run_gate(tmp_path, baseline()) == gate.REGRESSION
    assert fakes.asked[4:] == ["case-b"], "only that case, until it is confirmed"
    assert "`case-b` intent: failed 2 of 2" in summary(tmp_path)


def test_a_failure_that_does_not_repeat_does_not_block(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    fakes.intent = {"case-b": 1}
    assert run_gate(tmp_path, baseline()) == gate.APPROVED
    assert "`case-b` intent: failed 1 of 3" in summary(tmp_path)


def test_three_of_three_when_the_baseline_asks_for_it(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    fakes.intent = {"case-b": 2}
    assert run_gate(tmp_path, baseline(fails=3)) == gate.APPROVED
    fakes.intent = {"case-b": 3}
    assert run_gate(tmp_path, baseline(fails=3)) == gate.REGRESSION


def test_the_judges_need_three_cases_at_once(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    fakes.invented = {"case-a": 3, "case-b": 3}
    assert run_gate(tmp_path, baseline()) == gate.APPROVED
    assert "`case-a` faithful: failed 3 of 3" in summary(tmp_path)

    fakes.invented = {"case-a": 3, "case-b": 3, "case-c": 3}
    assert run_gate(tmp_path, baseline()) == gate.REGRESSION
    fakes.invented = {"case-a": 3, "case-b": 3, "case-c": 3}
    assert run_gate(tmp_path, baseline(judge_cases=4)) == gate.APPROVED


@pytest.mark.parametrize("critical, code", [(True, gate.REGRESSION), (False, gate.APPROVED)])
def test_one_confirmed_judged_check_blocks_only_in_a_critical_case(monkeypatch, tmp_path, critical, code):
    fakes = Fakes(monkeypatch)
    cases = [CASES[0], {**CASES[1], "critical": True} if critical else CASES[1], *CASES[2:]]
    fakes.invented = {"case-b": 3}
    assert run_gate(tmp_path, baseline(cases), cases) == code
    assert "`case-b`" in summary(tmp_path)
    # One repeat confirms a critical case; the other isn't paid
    assert fakes.asked[4:] == ["case-b"] * (1 if critical else 2)


def test_a_critical_case_that_cannot_be_measured_is_not_an_approval(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    cases = [{**CASES[0], "critical": True}, *CASES[1:]]
    fakes.mute = {"case-a"}
    assert run_gate(tmp_path, baseline(cases), cases) == gate.UNMEASURED


def test_the_report_warns_about_a_judge_without_calibration(monkeypatch, tmp_path):
    Fakes(monkeypatch)
    monkeypatch.setattr(run_evals, "calibration_warnings", lambda judge_hash: ["NOT CALIBRATED"])
    monkeypatch.setattr(run_evals, "calibration_agreement", lambda judge_hash: [judge_hash])
    assert run_gate(tmp_path, baseline()) == gate.APPROVED
    assert "- WARNING: NOT CALIBRATED" in summary(tmp_path)
    assert f"- {run_evals.judge_hash(JUDGE)}" in summary(tmp_path)


def test_pairs_that_did_not_always_pass_and_informative_checks_only_report(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    base = baseline()
    base["cases"]["case-a"]["passed_always"] = ["reply"]
    fakes.intent = {"case-a": 3, "case-b": 3}
    base_informative = baseline(informative=["intent"])
    assert run_gate(tmp_path, base_informative) == gate.APPROVED
    assert len(fakes.asked) == 4, "nothing to confirm"
    fakes.intent = {"case-a": 3}
    assert run_gate(tmp_path, base) == gate.APPROVED
    assert "Only reported" in summary(tmp_path)


def test_a_missing_verdict_that_could_change_the_answer_is_not_an_approval(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    fakes.mute = {"case-a"}
    assert run_gate(tmp_path, baseline()) == gate.APPROVED, "one case can't block"
    fakes.mute = {"case-a", "case-b", "case-c"}
    assert run_gate(tmp_path, baseline()) == gate.UNMEASURED


def test_new_and_changed_cases_are_listed_and_not_run(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    base = baseline([*CASES, make_case("case-gone")])
    cases = [make_case("case-a", urgency=["high"]), *CASES[1:], make_case("case-new")]
    assert run_gate(tmp_path, base, cases) == gate.APPROVED
    assert fakes.asked == ["case-b", "case-c", "case-d"]
    text = summary(tmp_path)
    assert "new: case-new" in text and "changed: case-a" in text
    assert "removed: case-gone" in text


@pytest.mark.parametrize(
    "broken, reason",
    [
        (lambda base: None, "no baseline"),
        (lambda base: {**base, "judge_hash": "other"}, "judge changed"),
        (lambda base: {**base, "scoring_hash": "other"}, "scoring code changed"),
        (lambda base: {**base, "cases": {}}, "no case can be compared"),
        (lambda base: {**base, "model": "mystery"}, "No price"),
        (lambda base: {"model": MODEL}, "KeyError"),
    ],
)
def test_it_stops_before_paying_when_it_cannot_measure(monkeypatch, tmp_path, broken, reason):
    fakes = Fakes(monkeypatch)
    assert run_gate(tmp_path, broken(baseline())) == gate.UNMEASURED
    assert fakes.asked == []
    assert reason in summary(tmp_path)


def test_without_the_secret_nothing_is_measured(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert run_gate(tmp_path, baseline()) == gate.UNMEASURED
    assert fakes.asked == []


@pytest.mark.parametrize("error", [RATE_LIMIT, BAD_KEY])
@pytest.mark.parametrize("on_call", [1, 2])
def test_an_incomplete_run_is_not_a_result(monkeypatch, tmp_path, error, on_call):
    fakes = Fakes(monkeypatch)
    fakes.intent = {"case-b": 3}
    fakes.fail = {"case-b": (on_call, error)}  # the first run, or a repeat
    assert run_gate(tmp_path, baseline()) == gate.UNMEASURED
    assert "NOT MEASURED" in summary(tmp_path)


def test_the_spending_limit_leaves_it_unmeasured(monkeypatch, tmp_path):
    Fakes(monkeypatch)
    assert run_gate(tmp_path, baseline(), CASES, "--max-usd", "0.15") == gate.UNMEASURED


def test_the_broken_variant_is_applied_and_still_works_with_the_history(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    run_gate(tmp_path, baseline(), CASES, "--prompt-variant", "broken_for_gate_test")
    assert all("ALERT" not in s and "Don't commit Fran" not in s for s in fakes.systems)
    assert "broken_for_gate_test" in summary(tmp_path)
    prompts = prompt_variants.load_variant("broken_for_gate_test")
    assert set(prompts) == {"store", "freelance", "hr"}
    for prompt in prompts.values():
        assert "ALERT" not in prompt
    assert "Don't make up" not in prompts["store"] + prompts["hr"]
    assert with_client_history(prompts["freelance"] + CLIENT_PROFILE_SECTION)


def test_the_baseline_written_by_compare_is_read_by_the_gate(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    cases = json.loads(gate.CASES.read_text())[:1]
    case_id = cases[0]["id"]
    result = {"id": case_id, "checks": {n: {"passed": True, "detail": "d"} for n in ALWAYS}}
    for name in ("tool_args",):
        result["checks"][name] = {"applies": False, "passed": None, "detail": "d"}
    run = {
        "model": MODEL,
        "judge": JUDGE,
        "fingerprints": run_evals.fingerprints(cases, MODEL, JUDGE),
        "results": [result],
    }
    base = compare.baseline([run], [case_id])
    assert base["cases"][case_id]["passed_always"] == ALWAYS
    (tmp_path / "baseline.json").write_text(json.dumps(base))
    loaded = gate.load_baseline(tmp_path / "baseline.json")
    compared, skipped = gate.split_cases(loaded, cases)
    assert [c["id"] for c in compared] == [case_id] and not any(skipped.values())
    assert fakes.asked == []


def test_a_passing_error_is_tried_once_more(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    fakes.hiccup = {"case-b": 1}
    assert run_gate(tmp_path, baseline()) == gate.APPROVED
    assert fakes.asked.count("case-b") == 2

    fakes.hiccup, fakes.asked = {}, []
    fakes.judge_down = {"case-b": 1}
    assert run_gate(tmp_path, baseline()) == gate.APPROVED
    assert fakes.asked.count("case-b") == 1, "the draft isn't paid again"

    fakes.judge_down = {"case-b": 9}
    assert run_gate(tmp_path, baseline()) == gate.UNMEASURED


def test_it_stops_at_the_first_confirmed_regression(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    fakes.intent = {"case-b": 3}
    fakes.invented = {"case-a": 3}
    assert run_gate(tmp_path, baseline()) == gate.REGRESSION
    assert fakes.asked[4:] == ["case-b"], "one repeat confirms it; case-a isn't paid"


def test_deterministic_cases_are_repeated_before_the_judged_ones(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    fakes.invented = {"case-a": 3}
    fakes.intent = {"case-c": 1}
    assert run_gate(tmp_path, baseline()) == gate.APPROVED
    assert fakes.asked[4:] == ["case-c", "case-c", "case-a", "case-a"]


def test_a_confirmed_regression_stands_although_another_case_is_missing(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    fakes.intent = {"case-b": 3, "case-c": 3}
    fakes.fail = {"case-c": (2, RATE_LIMIT)}
    assert run_gate(tmp_path, baseline()) == gate.REGRESSION


def test_critical_cases_are_reported_first(monkeypatch, tmp_path):
    fakes = Fakes(monkeypatch)
    cases = [*CASES[:2], {**CASES[2], "critical": True}, CASES[3]]
    fakes.intent = {"case-a": 3, "case-c": 3}
    assert run_gate(tmp_path, baseline(cases), cases) == gate.REGRESSION
    text = summary(tmp_path)
    assert text.index("`case-c` (critical) intent") < text.index("`case-a` intent")


def test_an_import_that_fails_or_a_crash_is_not_a_regression(monkeypatch, tmp_path):
    code = (
        "import runpy, sys; sys.modules['evals.run_evals'] = None; "
        "runpy.run_module('evals.gate', run_name='__main__')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=run_evals.REPO, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == gate.UNMEASURED and "NOT MEASURED" in result.stdout

    Fakes(monkeypatch)
    (tmp_path / "summary.md").mkdir()  # writing the report crashes
    assert run_gate(tmp_path, baseline()) == gate.UNMEASURED


def workflow():
    return yaml.safe_load((run_evals.REPO / ".github/workflows/evals.yml").read_text())


def test_the_workflow_starts_and_runs_only_when_it_should():
    found = workflow()
    # YAML 1.1 reads the key "on" as true
    assert found[True] == {"pull_request": {"types": ["labeled"]}, "workflow_dispatch": None}
    assert found["permissions"] == {"contents": "read"}
    assert set(found["jobs"]) == {"evals"}
    job = found["jobs"]["evals"]
    assert job["if"] == (
        "github.event_name == 'workflow_dispatch' || "
        "(github.event.label.name == 'run-evals' && "
        "github.event.pull_request.head.repo.full_name == github.repository)"
    )
    assert "permissions" not in job
    assert job["concurrency"]["cancel-in-progress"] is False
    assert "github.event.label.name" in job["concurrency"]["group"]
    assert job["name"].endswith("&& 'evals' || 'evals (not run)' }}")
    for step in job["steps"]:
        assert "${{" not in step.get("run", "")
        if "uses" in step:
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
        assert "LANGFUSE" not in str(step)
