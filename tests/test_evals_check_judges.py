"""
check_judge.py and check_helpfulness_judge.py when a judge gives no answer: tried
once more, reported apart and never counted as right. No API calls.
"""

import asyncio
import json

import pytest

from evals import check_helpfulness_judge, check_judge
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
def test_a_configuration_error_aborts_the_check(
    monkeypatch, tmp_path, script, function, key, cases_file, out
):
    async def fake(*args, **kwargs):
        raise BAD_KEY

    with pytest.raises(type(BAD_KEY)):
        run(monkeypatch, tmp_path, script, function, key, cases_file, fake)
    assert not (tmp_path / "results" / out).exists()
