"""
Evals on cases of your own (--cases / --out): they stay outside the repo and are never
traced. Also report.py and the client template. No API calls.
"""

import json
import os

import pytest

from agent import drafter, tracing
from evals import report, run_evals
from tests.test_evals_runs import CASES, RATE_LIMIT, FakeClaude, group

TEMPLATE = run_evals.SOURCE_DIR / "client_template" / "cases.json"


@pytest.fixture
def outside(tmp_path):
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps(CASES))
    return cases, tmp_path / "results"


@pytest.fixture
def no_tracing(monkeypatch):
    """Langfuse keys in the environment, and any use of them fails the test."""
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-fake")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-fake")

    def never(*args, **kwargs):
        raise AssertionError("tracing must stay off")

    monkeypatch.setattr(tracing, "setup", never)
    monkeypatch.setattr(run_evals.langfuse_guard, "check_environment", never)


def cli(cases, out, *extra):
    run_evals.cli(["--cases", str(cases), "--out", str(out), "--concurrency", "1", *extra])


def test_cases_of_your_own_run_without_tracing_even_with_keys(
    monkeypatch, outside, no_tracing
):
    claude = FakeClaude(monkeypatch)
    cases, out = outside
    cli(cases, out)
    assert claude.asked == ["case-a", "case-b", "case-c"]
    assert not tracing.is_on()
    assert json.loads((out / f"{drafter.MODEL}.json").read_text())["complete"]


def test_tracing_already_on_stops_them(monkeypatch, outside, no_tracing):
    claude = FakeClaude(monkeypatch)
    monkeypatch.setattr(tracing, "_client", object())
    with pytest.raises(SystemExit):
        cli(*outside)
    assert claude.asked == []


def inside_the_repo(tmp_path):
    """Paths that fall in the repo, some of them in disguise."""
    link = tmp_path / "link"
    link.symlink_to(run_evals.REPO / "evals")
    clone = tmp_path / "clone"  # another clone or worktree: it could be pushed too
    (clone / ".git").mkdir(parents=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: /somewhere/else")
    file_link = tmp_path / "linked.json"
    file_link.symlink_to(run_evals.REPO / "evals" / "cases.json")
    found = [
        run_evals.REPO,
        clone / "results",
        worktree / "cases.json",
        run_evals.REPO / "evals" / "cases.json",
        run_evals.REPO / "not-there-yet" / "results",
        link / "results",
        file_link,
        os.path.relpath(run_evals.REPO / "evals"),
    ]
    other_case = run_evals.REPO.parent / run_evals.REPO.name.upper()
    if other_case.exists():  # a file system that ignores case, like a Mac's
        found.append(other_case / "evals")
    return found


def test_paths_inside_the_repo_are_rejected(monkeypatch, tmp_path, outside, capsys):
    claude = FakeClaude(monkeypatch)
    cases, out = outside
    for path in inside_the_repo(tmp_path):
        assert run_evals.inside_repo(path), path
        for given in [(path, out), (cases, path)]:
            with pytest.raises(SystemExit) as stop:
                cli(*given)
            assert stop.value.code == 2
            assert "outside the repo" in capsys.readouterr().err
    assert claude.asked == []
    assert not run_evals.inside_repo(out) and not run_evals.inside_repo(tmp_path)


@pytest.mark.parametrize(
    "arguments, message",
    [
        (["--cases", "/tmp/c.json"], "go together"),
        (["--out", "/tmp/out"], "go together"),
        (["--cases", "/tmp/c.json", "--out", "/tmp/o", "--langfuse-experiment", "x"],
         "can't be used with"),
    ],
)
def test_the_flags_of_cases_of_your_own(capsys, arguments, message):
    with pytest.raises(SystemExit):
        run_evals.cli(arguments)
    assert message in capsys.readouterr().err


def test_the_template_is_a_valid_set_of_made_up_cases():
    cases = json.loads(TEMPLATE.read_text())
    run_evals.validate_cases(cases)
    for case in cases:
        assert case["email"]["sender"].endswith(".example")


# ------------------------------------------------------------------- report
def test_the_report_counts_groups_failures_and_says_what_was_not_measured(
    monkeypatch, tmp_path, capsys
):
    claude = FakeClaude(monkeypatch, draft="We refund everything.")
    cases = json.loads(json.dumps(CASES))
    cases[1]["expected"]["must_not_contain"] = ["refund everything"]
    cases[1]["critical"] = True
    claude.fail = {"case-c": RATE_LIMIT}
    group(tmp_path, cases, repeat=2)
    report.main(["g", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "Cases: 3 (1 critical), each run 2 time(s)" in out
    assert "| The draft says what it must and nothing it must not | 0 of 2 | 0% | 1 |" in out
    assert "- `case-b` (critical): 2 of 2." in out
    assert "Run 1 did not finish `case-c`" in out
    assert "Looked it up with the right values: did not apply to 2 of the cases" in out
    assert "No judge" in out and "tone" in out


def test_the_report_refuses_runs_of_different_things(monkeypatch, tmp_path):
    claude = FakeClaude(monkeypatch)
    group(tmp_path, repeat=2)
    path = tmp_path / "g-r2.json"
    data = json.loads(path.read_text())
    data["fingerprints"]["model"] = "other"
    path.write_text(json.dumps(data))
    with pytest.raises(SystemExit, match="isn't the same"):
        report.load_runs(tmp_path, "g")
