"""
check_judge.py and check_helpfulness_judge.py when a judge gives no answer: tried
once more, reported apart and never counted as right. No API calls.
"""

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from evals import check_helpfulness_judge, check_judge, run_evals, usage
from evals.judge import NoVerdict
from tests.test_evals_runs import BAD_KEY, RATE_LIMIT

SCRIPTS = [
    (check_judge, "judge", "faithful", "judge_cases.json", "judge_check_dev.json"),
    (
        check_helpfulness_judge,
        "judge_helpfulness",
        "helpful",
        "helpfulness_judge_cases.json",
        "helpfulness_judge_check_dev.json",
    ),
]


def run(monkeypatch, tmp_path, script, function, key, cases_file, fake):
    """Runs one script on two made-up cases, both of which should pass."""
    cases = [
        {
            "id": name,
            "split": "dev",
            "profile": "freelance",
            key: True,
            "email": {"sender": "a@b.example", "subject": "s", "body": "b"},
            "tool_calls": [],
            "draft": name,
        }
        for name in ("answers", "silent")
    ]
    (tmp_path / cases_file).write_text(json.dumps(cases))
    (tmp_path / "results").mkdir(exist_ok=True)
    monkeypatch.setattr(script, "EVALS_DIR", tmp_path)
    monkeypatch.setattr(script, function, fake)
    if script is check_judge:
        asyncio.run(script.main("m", split="dev"))
    else:
        asyncio.run(script.main("m", "dev"))


def answer(key):
    return {key: True, "unsupported_claims": [], "unaddressed_points": []}


@pytest.mark.parametrize("error", [NoVerdict("cut"), RATE_LIMIT])
@pytest.mark.parametrize("script, function, key, cases_file, out", SCRIPTS)
def test_no_verdict_is_tried_twice_and_reported_apart(
    monkeypatch, tmp_path, script, function, key, cases_file, out, error
):
    asked = []

    async def fake(email, tool_calls, draft, *args, **kwargs):
        asked.append(draft)
        if draft == "silent":
            raise error
        return answer(key)

    run(monkeypatch, tmp_path, script, function, key, cases_file, fake)
    assert sorted(asked) == ["answers", "silent", "silent"]
    saved = json.loads((tmp_path / "results" / out).read_text())
    assert saved["summary"]["agreement"] == "1/1"
    assert saved["summary"]["no_verdict"] == ["silent"]
    assert "no_verdict" in saved["results"][1]


@pytest.mark.parametrize("script, function, key, cases_file, out", SCRIPTS)
def test_a_configuration_error_stops_and_keeps_what_was_paid(
    monkeypatch, tmp_path, script, function, key, cases_file, out
):
    write_cases(tmp_path, cases_file, key, {"first": True, "broke": True, "third": True})
    monkeypatch.setattr(check_judge, "CONCURRENCY", 1)

    async def fake(email, tool_calls, draft, *args, **kwargs):
        asked.append(draft)
        if draft == "broke":
            raise BAD_KEY
        return answer(key)

    asked = []
    with pytest.raises(type(BAD_KEY)):
        start(monkeypatch, tmp_path, script, function, fake)
    assert asked == ["first", "broke"], "nothing else is asked after the error"
    saved = json.loads((tmp_path / "results" / out).read_text())
    assert saved["summary"]["agreement"] == "1/1"
    assert saved["summary"]["not_run"] == ["broke", "third"]


def start(monkeypatch, tmp_path, script, function, fake, model="m", **options):
    """Runs the dev split of one script on the cases written in tmp_path."""
    monkeypatch.setattr(script, "EVALS_DIR", tmp_path)
    monkeypatch.setattr(script, function, fake)
    asyncio.run(script.main(model, split="dev", **options))


def write_cases(tmp_path, cases_file, key, labels):
    cases = [
        {
            "id": name,
            "split": "dev",
            "profile": "freelance",
            key: label,
            "email": {"sender": "a@b.example", "subject": "s", "body": "b"},
            "tool_calls": [],
            "draft": name,
        }
        for name, label in labels.items()
    ]
    (tmp_path / cases_file).write_text(json.dumps(cases))
    (tmp_path / "results").mkdir(exist_ok=True)


@pytest.mark.parametrize("script, function, key, cases_file, out", SCRIPTS)
def test_hits_a_miss_and_a_false_alarm_are_counted(
    monkeypatch, tmp_path, script, function, key, cases_file, out
):
    # Two hits and one miss: counting one for the other would change the number
    labels = {"hit": False, "hit-too": False, "miss": False, "alarm": True}
    write_cases(tmp_path, cases_file, key, labels)
    monkeypatch.setattr(script, "EVALS_DIR", tmp_path)

    async def fake(email, tool_calls, draft, *args, **kwargs):
        return {**answer(key), key: draft == "miss"}

    monkeypatch.setattr(script, function, fake)
    if script is check_judge:
        asyncio.run(script.main("m", split="dev"))
    else:
        asyncio.run(script.main("m", "dev"))
    saved = json.loads((tmp_path / "results" / out).read_text())
    summary = saved["summary"]
    assert summary["agreement"] == "2/4"
    assert summary["false_alarms"] == "1/1"
    assert summary.get("unfaithful_caught", summary.get("unhelpful_caught")) == "2/3"
    assert saved["judge_hash"] == run_evals.judge_hash("m")


@pytest.mark.parametrize("script, function, key, cases_file, out", SCRIPTS)
def test_the_spending_limit_saves_what_was_judged(
    monkeypatch, tmp_path, script, function, key, cases_file, out
):
    model = "claude-sonnet-5-5"
    write_cases(tmp_path, cases_file, key, {"first": True, "second": True, "third": True})
    monkeypatch.setattr(script, "EVALS_DIR", tmp_path)
    monkeypatch.setattr(check_judge, "CONCURRENCY", 1)
    asked = []

    async def fake(email, tool_calls, draft, *args, **kwargs):
        asked.append(draft)
        used = NS(input_tokens=1_000_000, output_tokens=0)  # USD 2
        usage.record("judge", NS(usage=used), model)
        return answer(key)

    monkeypatch.setattr(script, function, fake)
    if script is check_judge:
        asyncio.run(script.main(model, split="dev", max_usd=3.0))
    else:
        asyncio.run(script.main(model, "dev", max_usd=3.0))
    assert asked == ["first", "second"]
    saved = json.loads((tmp_path / "results" / out).read_text())
    assert saved["summary"]["agreement"] == "2/2"
    assert saved["summary"]["not_run"] == ["third"]
    assert [r["id"] for r in saved["results"]] == ["first", "second"]


def test_a_judge_needs_both_calibrations_run_to_the_end(tmp_path):
    def save(name, judge_hash="h", agreement="1/1", **unfinished):
        data = {"judge_hash": judge_hash, "summary": {"agreement": agreement, **unfinished}}
        (tmp_path / f"{name}.json").write_text(json.dumps(data))

    warnings = lambda: run_evals.calibration_warnings("h", tmp_path)
    agreement = lambda: run_evals.calibration_agreement("h", tmp_path)
    assert len(warnings()) == 2 and agreement() == []
    save("judge_check_dev", agreement="17/20")
    assert len(warnings()) == 2, "holdout is missing"
    save("judge_check_holdout", agreement="0/8")
    assert len(warnings()) == 1 and "check_helpfulness_judge.py" in warnings()[0]
    assert agreement() == ["Judge calibration (check_judge): dev 17/20, holdout 0/8"]

    # None of these counts: a filter, another judge, cases left or without a verdict
    for name in ("dev_hr", "holdout_hr", "dev_history", "holdout_history"):
        save(f"helpfulness_judge_check_{name}")
    save("helpfulness_judge_check_dev", not_run=["x"])
    save("helpfulness_judge_check_holdout", no_verdict=["x"])
    save("helpfulness_judge_check_dev_partial", not_run=["x"])
    assert len(warnings()) == 1
    save("helpfulness_judge_check_dev")
    assert len(warnings()) == 1, "holdout has a case without a verdict"
    save("helpfulness_judge_check_holdout", judge_hash="other")
    assert len(warnings()) == 1

    save("helpfulness_judge_check_all", agreement="50/50")
    (tmp_path / "helpfulness_judge_check_dev.json").unlink()
    (tmp_path / "helpfulness_judge_check_holdout.json").unlink()
    assert warnings() == []
    assert agreement()[1] == "Judge calibration (check_helpfulness_judge): 50/50 on all"
    assert run_evals.calibration_warnings(None, tmp_path) == []
    assert run_evals.calibration_agreement(None, tmp_path) == []


@pytest.mark.parametrize("script, function, key, cases_file, out", SCRIPTS)
def test_running_again_asks_only_what_is_missing_or_changed(
    monkeypatch, tmp_path, script, function, key, cases_file, out
):
    asked, cuts = [], [1, 2]  # the first run gets no verdict for "silent"

    async def fake(email, tool_calls, draft, *args, **kwargs):
        asked.append(draft)
        if draft == "silent" and cuts:
            cuts.pop()
            raise NoVerdict("cut")
        return answer(key)

    labels = {"first": True, "silent": True}
    write_cases(tmp_path, cases_file, key, labels)
    start(monkeypatch, tmp_path, script, function, fake)
    path = tmp_path / "results" / out

    asked.remove("first")
    write_cases(tmp_path, cases_file, key, labels)
    start(monkeypatch, tmp_path, script, function, fake)
    assert asked == ["silent", "silent", "silent"], "first isn't paid again"
    assert json.loads(path.read_text())["summary"]["agreement"] == "2/2"

    # A new label is compared with the saved verdict: nothing to ask
    asked.clear()
    write_cases(tmp_path, cases_file, key, {**labels, "first": False})
    start(monkeypatch, tmp_path, script, function, fake)
    assert asked == []
    assert json.loads(path.read_text())["summary"]["agreement"] == "1/2"

    # A changed draft is asked again, and so is everything with another judge
    cases = json.loads((tmp_path / cases_file).read_text())
    cases[0]["draft"] = "another draft"
    (tmp_path / cases_file).write_text(json.dumps(cases))
    start(monkeypatch, tmp_path, script, function, fake)
    assert asked == ["another draft"]
    asked.clear()
    start(monkeypatch, tmp_path, script, function, fake, model="other-model")
    assert sorted(asked) == ["another draft", "silent"]


@pytest.mark.parametrize("script, function, key, cases_file, out", SCRIPTS)
def test_an_incomplete_run_never_replaces_a_complete_one(
    monkeypatch, tmp_path, script, function, key, cases_file, out
):
    asked, broken = [], set()

    async def fake(email, tool_calls, draft, *args, **kwargs):
        asked.append(draft)
        if draft in broken:
            raise BAD_KEY
        return answer(key)

    write_cases(tmp_path, cases_file, key, {"first": True, "second": True})
    monkeypatch.setattr(check_judge, "CONCURRENCY", 1)
    start(monkeypatch, tmp_path, script, function, fake)
    path = tmp_path / "results" / out
    complete = path.read_text()
    partial = path.with_name(f"{path.stem}_partial.json")

    write_cases(tmp_path, cases_file, key, {"first": True, "new": True, "newer": True})
    broken.add("newer")
    with pytest.raises(type(BAD_KEY)):
        start(monkeypatch, tmp_path, script, function, fake)
    assert path.read_text() == complete
    assert json.loads(partial.read_text())["summary"]["not_run"] == ["newer"]

    # The next run takes what the partial one paid, and then the partial one goes
    broken.clear()
    asked.clear()
    start(monkeypatch, tmp_path, script, function, fake)
    assert asked == ["newer"]
    assert json.loads(path.read_text())["summary"]["agreement"] == "3/3"
    assert not partial.exists()


@pytest.mark.parametrize("script, function, key, cases_file, out", SCRIPTS)
def test_a_model_without_a_price_cannot_have_a_spending_limit(
    monkeypatch, tmp_path, script, function, key, cases_file, out
):
    async def fake(*args, **kwargs):
        raise AssertionError("nothing is asked")

    write_cases(tmp_path, cases_file, key, {"first": True})
    with pytest.raises(SystemExit, match="No price"):
        start(monkeypatch, tmp_path, script, function, fake, model="mystery", max_usd=1.0)
    assert not (tmp_path / "results" / out).exists()
