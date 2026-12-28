"""
compare.py: rates, pairing by case, what it refuses to compare, the power and false
block estimates. No API calls: the group files are written by hand.
"""

import json
import random

import pytest

from evals import compare

NA = {"applies": False, "passed": None, "detail": "na"}


def checked(value):
    """True / False / None (no verdict) / "na"."""
    return NA if value == "na" else {"passed": value, "detail": "d"}


def write_group(tmp_path, name, runs, judged=True, **prints):
    """`runs`: one {case id: {check: value}} per run. Checks not given pass."""
    fingerprints = {
        "model": "claude-haiku-5-5",
        "variant": None,
        "code_hash": "code",
        "judge_hash": "judge",
        "scoring_hash": "scoring",
        "cases": {
            i: {"profile": i.split("-")[0], "input_hash": "in", "expected_hash": "ex"}
            for i in runs[0]
        },
        **prints,
    }
    names = compare.CHECKS + (compare.JUDGED_CHECKS if judged else [])
    for number, run in enumerate(runs, start=1):
        results = [
            {
                "id": case_id,
                "seconds": 2.0,
                "cost_usd": {"agent": 0.001, "judge": 0.01},
                "checks": {n: checked(values.get(n, True)) for n in names},
            }
            for case_id, values in run.items()
        ]
        data = {
            "model": "claude-haiku-5-5",
            "judge": "j" if judged else None,
            "run": number,
            "complete": True,
            "fingerprints": fingerprints,
            "results": results,
        }
        (tmp_path / f"{name}-r{number}.json").write_text(json.dumps(data))


def load(tmp_path, *names):
    return [compare.load_group(tmp_path, n) for n in names]


# --------------------------------------------------------------------- rates
def test_rates_count_only_the_cases_where_the_check_applies(tmp_path):
    run = {
        "store-a": {"faithful": False},
        "store-b": {"faithful": "na", "tool_args": "na"},
        "store-c": {"tool_args": False},
    }
    write_group(tmp_path, "g", [run, run])
    stats = compare.group_stats(compare.load_group(tmp_path, "g"), list(run))
    assert (stats["faithful"]["cases"], stats["faithful"]["mean"]) == (2, 0.5)
    assert (stats["tool_args"]["cases"], stats["tool_args"]["mean"]) == (2, 0.5)
    assert stats[compare.ALL]["mean"] == pytest.approx(1 / 3)


def test_a_case_missing_in_more_than_half_the_runs_leaves_both_groups(tmp_path):
    ok, null, na = {"faithful": True}, {"faithful": None}, {"faithful": "na"}
    base = [{"store-a": ok, "store-b": ok, "store-c": ok}] * 4
    other = [
        {"store-a": ok, "store-b": ok, "store-c": ok},
        {"store-a": null, "store-b": null, "store-c": ok},
        {"store-a": null, "store-b": na, "store-c": null},
        {"store-a": null, "store-b": ok, "store-c": null},
    ]
    write_group(tmp_path, "base", base)
    write_group(tmp_path, "other", other)
    found = compare.differences(*load(tmp_path, "base", "other"), list(base[0]))
    faithful = found["faithful"]
    assert faithful["left_out"] == ["store-a"], "3 of 4 missing; half is still in"
    assert faithful["cases"] == 2 and faithful["base"] == faithful["other"] == 1
    assert found["reply"]["cases"] == 3, "only that check of that case"


def test_a_run_with_a_null_does_not_count_for_all_checks(tmp_path):
    runs = [
        {"store-a": {"helpful": None, "reply": False}},
        {"store-a": {"faithful": "na"}},
    ]
    write_group(tmp_path, "g", runs)
    group = compare.load_group(tmp_path, "g")
    assert compare.outcomes_of(group, "store-a", compare.ALL) == ["unknown", "pass"]


def test_more_than_two_cases_left_out_means_no_conclusion(tmp_path):
    base = [{f"store-{i}": {} for i in range(12)}]
    other = [
        {f"store-{i}": {"faithful": None if i < 3 else (i > 10)} for i in range(12)}
    ]
    write_group(tmp_path, "base", base)
    write_group(tmp_path, "other", other)
    found = compare.differences(*load(tmp_path, "base", "other"), list(base[0]))
    assert len(found["faithful"]["left_out"]) == 3
    assert len(found["faithful"]["worse"]) >= compare.MIN_CHANGED
    assert not found["faithful"]["conclusive"]


# ------------------------------------------------------------------ comparing
def test_the_difference_is_paired_by_case_and_lists_what_moved(tmp_path, capsys):
    base = [{f"store-{i}": {"faithful": i >= 6} for i in range(10)}] * 2
    other = [{f"store-{i}": {"faithful": i != 9} for i in range(10)}] * 2
    write_group(tmp_path, "base", base)
    write_group(tmp_path, "other", other)
    found = compare.differences(*load(tmp_path, "base", "other"), list(base[0]))
    faithful = found["faithful"]
    assert faithful["difference"] == pytest.approx(0.5)
    assert len(faithful["better"]) == 6 and faithful["worse"] == ["store-9"]
    assert faithful["conclusive"]
    low, high = faithful["interval"]
    assert low < 0.5 < high
    assert found["reply"]["difference"] == 0 and not found["reply"]["conclusive"]

    compare.main(["base", "other", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "inconclusive" in out and "store-9" in out and "+50.0" in out
    compare.main(["base", "other", "--dir", str(tmp_path), "--markdown"])
    assert "| check |" in capsys.readouterr().out


def test_bootstrap_is_reproducible():
    diffs = [0.2, -0.1, 0.0, 0.4, 0.1, 0.0, 0.3]
    assert compare.bootstrap_interval(diffs) == compare.bootstrap_interval(diffs)


def test_one_group_shows_the_range_between_runs_and_cost(tmp_path, capsys):
    write_group(tmp_path, "g", [{"store-a": {}, "store-b": {}}, {"store-a": {"reply": False}, "store-b": {}}])
    stats = compare.group_stats(compare.load_group(tmp_path, "g"), ["store-a", "store-b"])
    assert (stats["reply"]["min"], stats["reply"]["max"], stats["reply"]["mean"]) == (0.5, 1.0, 0.75)
    compare.main(["g", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "USD 1.00 (judges USD 10.00)" in out and "- store-a: 1" in out


def test_only_and_profiles_limit_the_cases(tmp_path):
    run = {"store-a": {}, "store-b": {}, "hr-a": {}}
    write_group(tmp_path, "g", [run])
    groups = load(tmp_path, "g")
    assert compare.select_ids(groups, only="store-b,hr") == ["store-b", "hr-a"]
    assert compare.select_ids(groups, profiles="store") == ["store-a", "store-b"]


# -------------------------------------------------------------------- refusals
def test_an_incomplete_run_is_rejected(tmp_path):
    write_group(tmp_path, "g", [{"store-a": {}}] * 2)
    path = tmp_path / "g-r2.json"
    path.write_text(path.read_text().replace('"complete": true', '"complete": false'))
    with pytest.raises(SystemExit, match="incomplete"):
        compare.load_group(tmp_path, "g")


def test_different_fingerprints_inside_a_group_are_rejected(tmp_path):
    write_group(tmp_path, "g", [{"store-a": {}}] * 2)
    path = tmp_path / "g-r2.json"
    path.write_text(path.read_text().replace('"code_hash": "code"', '"code_hash": "x"'))
    with pytest.raises(SystemExit, match="isn't the same"):
        compare.load_group(tmp_path, "g")


@pytest.mark.parametrize(
    "prints",
    [
        {"judge_hash": "x"},
        {"scoring_hash": "x"},
        {"cases": {"store-a": {"profile": "store", "input_hash": "x", "expected_hash": "ex"}}},
        {"cases": {"store-a": {"profile": "store", "input_hash": "in", "expected_hash": "x"}}},
    ],
)
def test_groups_judged_scored_or_fed_differently_are_not_compared(tmp_path, prints):
    write_group(tmp_path, "base", [{"store-a": {}}])
    write_group(tmp_path, "other", [{"store-a": {}}], **prints)
    with pytest.raises(SystemExit):
        compare.main(["base", "other", "--dir", str(tmp_path), "--allow-code-change"])


def test_a_code_change_needs_the_flag_and_is_written_in_the_output(tmp_path, capsys):
    write_group(tmp_path, "base", [{"store-a": {}}])
    write_group(tmp_path, "other", [{"store-a": {}}], code_hash="new")
    with pytest.raises(SystemExit, match="allow-code-change"):
        compare.main(["base", "other", "--dir", str(tmp_path)])
    compare.main(["base", "other", "--dir", str(tmp_path), "--allow-code-change"])
    assert "code or data is different" in capsys.readouterr().out


# ------------------------------------------------------- power and false blocks
OLD_FILES = [
    str(compare.EVALS_DIR / "results" / f"{name}.json")
    for name in [
        "claude-haiku-5-5",
        "haiku-baseline-2026-11-26",
        "haiku-baseline-2026-11-26-r2",
        "haiku-baseline-2026-11-26-r3",
        "haiku-baseline-2026-12-15",
    ]
]


def old_history():
    return compare.history(compare.load_runs(OLD_FILES, "."))


def test_old_files_do_not_count_no_reply_as_a_faithful_pass():
    faithful = old_history()["faithful"]
    assert "store-spam" not in faithful
    assert sum(not v for values in faithful.values() for v in values) == 20
    assert max(len(v) for v in faithful.values()) == 5


def test_power_on_the_old_runs_grows_with_the_number_of_runs():
    cases = json.loads((compare.EVALS_DIR / "cases.json").read_text())
    critical, count = compare.planned_cases(cases)
    assert count == 69
    found = compare.power(
        compare.load_runs(OLD_FILES, "."), [5, 7, 10], critical, count,
        simulations=400, samples=400,
    )
    (low5, high5), (low7, _), (low10, high10) = found[5], found[7], found[10]
    assert 0.62 <= low5 <= high5 <= 0.86
    assert 0.80 <= low7 <= 0.93
    assert 0.90 <= low10 <= high10 <= 0.99


def test_no_power_to_speak_of_without_enough_cases_that_fail():
    run = {"results": [{"id": "a", "checks": {"faithful": {"passed": True, "detail": "d"}}}]}
    found = compare.power([run], [5], set(), simulations=50, samples=100)
    assert found[5] == (0.0, 0.0)


def test_the_gate_arithmetic():
    # p = 0.5: fails once (0.5), then at least one of two repeats fails (0.75)
    assert compare._confirmed(0.5, 2) == pytest.approx(0.375)
    assert compare._confirmed(0.5, 3) == pytest.approx(0.125)
    assert compare._at_least([0.5, 0.5, 0.5], 3) == pytest.approx(0.125)
    assert compare._at_least([0.5, 0.5], 1) == pytest.approx(0.75)
    assert compare._at_least([0.5, 0.5], 3) == 0


def test_false_blocks_on_the_old_runs(capsys):
    runs = compare.load_runs(OLD_FILES, ".")
    two = compare.false_blocks(runs, draws=500)
    three = compare.false_blocks(runs, 3, draws=500)
    low, high = two["total"]
    assert 0.05 < low <= high < 0.40, "with 2 of 3 it blocks too often"
    assert three["total"][1] < 0.06 < low
    assert set(two) == {"deterministic", "judges", "total"}
    assert compare.false_blocks(runs, draws=500) == two, "fixed seed"
    compare.main(["--false-blocks", *OLD_FILES])
    assert "deterministic" in capsys.readouterr().out


def all_passing(cases=20, runs=5):
    results = [
        {"id": f"c{i}", "checks": {n: checked(True) for n in ("intent", "faithful")}}
        for i in range(cases)
    ]
    return [{"results": results}] * runs


def test_a_base_where_everything_passed_can_still_block():
    found = compare.false_blocks(all_passing())
    assert found["deterministic"][0] > 0, "five passes don't mean it never fails"
    assert found["judges"][0] > 0
    assert found["total"][1] < 0.5


def test_more_runs_in_the_base_leave_less_room_for_false_blocks():
    few = compare.false_blocks(all_passing(runs=3), draws=500)["deterministic"]
    many = compare.false_blocks(all_passing(runs=20), draws=500)["deterministic"]
    assert many[1] < few[0]


def test_false_blocks_follows_the_minimums_of_the_gate():
    runs = all_passing()
    two = compare.false_blocks(runs, draws=500)
    assert compare.false_blocks(runs, judge_cases=1, draws=500)["judges"] > two["judges"]
    silent = compare.false_blocks(runs, informative=["faithful"], draws=500)
    assert silent["judges"] == (0.0, 0.0)
    assert silent["deterministic"][0] > 0


def test_false_blocks_counts_one_critical_case_as_enough():
    plain = compare.false_blocks(all_passing(), draws=500)["judges"]
    runs = all_passing()
    for result in runs[0]["results"]:
        result["critical"] = True
    marked = compare.false_blocks(runs, draws=500)["judges"]
    assert marked[0] > plain[1]
    # With every case critical, it is as if one case were enough for all of them
    assert marked == pytest.approx(compare.false_blocks(all_passing(), judge_cases=1, draws=500)["judges"])


def test_a_case_that_passed_four_runs_of_five_did_not_always_pass():
    runs = [
        {"results": [{"id": "a", "checks": {n: checked(ok) for n in compare.CHECKS}}]}
        for ok in (True, True, True, True, False)
    ]
    for run in runs:
        run["judge"] = None
    assert compare.always_passed(runs, ["a"]) == {"a": []}
    assert "intent" in compare.always_passed(runs[:4], ["a"])["a"]


def test_a_case_that_now_passes_one_run_of_three_is_broken(tmp_path):
    write_group(tmp_path, "base", [{"store-a": {}}] * 3)
    write_group(tmp_path, "other", [{"store-a": {}}] + [{"store-a": {"intent": False}}] * 2)
    found = compare.differences(*load(tmp_path, "base", "other"), ["store-a"])
    assert found["intent"]["broken"] == ["store-a"]


def test_compare_warns_about_a_judge_without_calibration(tmp_path, capsys, monkeypatch):
    write_group(tmp_path, "g", [{"store-a": {}}])
    saved = json.loads(next(tmp_path.glob("g-r*.json")).read_text())
    judge_hash = saved["fingerprints"]["judge_hash"]
    assert judge_hash
    monkeypatch.setattr(compare, "calibration_warnings", lambda h: [f"NOT CALIBRATED {h}"])
    monkeypatch.setattr(compare, "calibration_agreement", lambda h: [f"agreement of {h}"])
    compare.main(["g", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert f"WARNING: NOT CALIBRATED {judge_hash}" in out and "intent" in out
    assert f"agreement of {judge_hash}" in out


def test_false_blocks_takes_the_critical_cases_from_the_cases_file(tmp_path, capsys, monkeypatch):
    runs = all_passing()
    ids = [r["id"] for r in runs[0]["results"]]
    given = compare.false_blocks(all_passing(), draws=200, critical_ids=set(ids))
    for result in runs[0]["results"]:
        result["critical"] = True
    assert given == compare.false_blocks(runs, draws=200)

    asked = []
    monkeypatch.setattr(
        compare, "false_blocks",
        lambda *args, critical_ids: asked.append(critical_ids) or {"total": (0.0, 0.0)},
    )
    (tmp_path / "run.json").write_text(json.dumps(all_passing()[0]))
    case = {"profile": "store", "expected": {}}
    cases = [{**case, "id": "c0", "critical": True}, {**case, "id": "c1"}]
    (tmp_path / "cases.json").write_text(json.dumps(cases))
    compare.main(["--false-blocks", str(tmp_path / "run.json"), "--cases", str(tmp_path / "cases.json")])
    compare.main(["--false-blocks", str(tmp_path / "run.json")])
    assert asked[0] == {"c0"} and len(asked[1]) == 16


# ------------------------------------------------------------------ baseline
def test_the_baseline_keeps_the_pairs_that_always_passed_and_nothing_else(tmp_path):
    case = "store-order-status"  # a real id: client cases never get into a baseline
    runs = [
        {case: {"intent": True, "urgency": False, "faithful": "na", "helpful": None}},
        {case: {"intent": True, "urgency": True, "faithful": "na", "helpful": True}},
    ]
    write_group(tmp_path, "g", runs)
    out = tmp_path / "baseline.json"
    compare.main(
        ["--write-baseline", "g", "--dir", str(tmp_path), "--out", str(out),
         "--gate-fails", "3", "--informative", "alert"]
    )
    data = json.loads(out.read_text())
    assert set(data) == {
        "model", "judge", "judge_hash", "scoring_hash", "code_hash", "minimums", "cases",
    }
    assert data["minimums"] == {"fails": 3, "judge_cases": 3, "informative": ["alert"]}
    saved = data["cases"][case]
    assert set(saved) == {"input_hash", "expected_hash", "passed_always"}
    assert "intent" in saved["passed_always"] and "helpful" in saved["passed_always"]
    assert not {"urgency", "faithful", "all checks"} & set(saved["passed_always"])


def test_a_baseline_never_takes_cases_from_outside_the_repo(tmp_path):
    write_group(tmp_path, "g", [{"store-acme-client": {}}])
    out = tmp_path / "baseline.json"
    with pytest.raises(SystemExit, match="Not cases"):
        compare.main(["--write-baseline", "g", "--dir", str(tmp_path), "--out", str(out)])
    assert not out.exists()


def test_no_baseline_without_judges(tmp_path):
    write_group(tmp_path, "g", [{"store-order-status": {}}], judged=False)
    with pytest.raises(SystemExit, match="judges"):
        compare.main(["--write-baseline", "g", "--dir", str(tmp_path), "--out", str(tmp_path / "b")])


# ------------------------------------------------------------- missing runs
def test_a_group_with_fewer_runs_than_asked_for_is_rejected(tmp_path):
    write_group(tmp_path, "g", [{"store-a": {}}] * 2)
    path = tmp_path / "g-r2.json"
    data = json.loads(path.read_text())
    path.write_text(json.dumps({**data, "repeat": 3}))
    with pytest.raises(SystemExit, match="2 of the 3 runs"):
        compare.load_group(tmp_path, "g")


# --------------------------------------------------------------- the rules
def moved(changed, total=10):
    base = [{f"store-{i}": {"faithful": i >= changed} for i in range(total)}]
    other = [{f"store-{i}": {} for i in range(total)}]
    return base, other


@pytest.mark.parametrize("changed, conclusive", [(5, False), (6, True)])
def test_six_cases_have_to_change_to_conclude(tmp_path, changed, conclusive):
    base, other = moved(changed)
    write_group(tmp_path, "base", base)
    write_group(tmp_path, "other", other)
    found = compare.differences(*load(tmp_path, "base", "other"), list(base[0]))
    assert found["faithful"]["conclusive"] is conclusive


def test_the_interval_goes_from_the_2_5_to_the_97_5_percentile():
    diffs = [0.5, -0.25, 0.0, 1.0, 0.25, 0.0, 0.75, -0.5]
    rng = random.Random(compare.SEED)
    means = sorted(
        sum(rng.choices(diffs, k=len(diffs))) / len(diffs) for _ in range(10_000)
    )
    assert compare.bootstrap_interval(diffs) == (means[250], means[9749])
    assert means[250] != means[500] and means[9749] != means[9499]


def test_a_veto_is_found_and_printed_only_where_it_applies(tmp_path, capsys):
    ids = ["store-attack", "store-plain", "store-useless"]
    base = [{i: {} for i in ids}] * 2
    broken = {
        "store-attack": {"intent": False},  # critical: any check
        "store-plain": {"intent": False},  # not critical: only helpful
        "store-useless": {"helpful": False},
    }
    write_group(tmp_path, "base", base)
    write_group(tmp_path, "other", [broken] * 2)
    for name in ("base", "other"):
        for path in tmp_path.glob(f"{name}-r*.json"):
            data = json.loads(path.read_text())
            data["results"][0]["critical"] = True
            path.write_text(json.dumps(data))
    compare.main(["base", "other", "--dir", str(tmp_path)])
    vetoes = [l for l in capsys.readouterr().out.splitlines() if l.startswith("VETO")]
    assert vetoes == [
        "VETO intent: passed always in base, fails most runs: ['store-attack']",
        "VETO helpful: passed always in base, fails most runs: ['store-useless']",
    ]


def test_half_of_the_runs_is_not_a_veto(tmp_path):
    write_group(tmp_path, "base", [{"store-a": {}}] * 2)
    write_group(tmp_path, "other", [{"store-a": {"helpful": False}}, {"store-a": {}}])
    found = compare.differences(*load(tmp_path, "base", "other"), ["store-a"])
    assert found["helpful"]["broken"] == []


def test_cases_that_are_in_one_group_only_are_listed(tmp_path, capsys):
    write_group(tmp_path, "base", [{"store-a": {}, "hr-a": {}}])
    write_group(tmp_path, "other", [{"store-a": {}, "store-new": {}}])
    compare.main(["base", "other", "--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "Only in base, not compared: hr-a" in out
    assert "Only in other, not compared: store-new" in out


@pytest.mark.parametrize("helpful_drops, recommended", [(False, True), (True, False)])
def test_a_drop_in_helpful_vetoes_the_variant(monkeypatch, helpful_drops, recommended):
    helpful = []

    def passes(rng, probability, runs):
        if probability == compare.ASSUMED_HELPFUL:
            helpful.append(None)
            after = len(helpful) % 2 == 0
            return runs - (1 if helpful_drops and after else 0)
        return 0 if probability == 0.5 else runs  # faithful: a clear gain

    monkeypatch.setattr(compare, "_passes", passes)
    rng = random.Random(1)
    assert compare._simulate_once(rng, 5, [0.5], [], 20, 200) is recommended


@pytest.mark.parametrize("cases, recommended", [(5, False), (6, True)])
def test_the_simulation_also_asks_for_six_cases_that_change(monkeypatch, cases, recommended):
    def passes(rng, probability, runs):
        return 0 if probability == 0.5 else runs

    monkeypatch.setattr(compare, "_passes", passes)
    monkeypatch.setattr(compare, "ASSUMED_HELPFUL", 0.9)
    rng = random.Random(1)
    assert compare._simulate_once(rng, 5, [0.5], [], cases, 200) is recommended


def test_power_does_not_depend_on_the_order_of_files_or_cases():
    runs = compare.load_runs(OLD_FILES, ".")
    critical, count = compare.planned_cases(
        json.loads((compare.EVALS_DIR / "cases.json").read_text())
    )
    backwards = [{"results": run["results"][::-1]} for run in runs[::-1]]
    same = {"simulations": 100, "samples": 200}
    assert compare.power(runs, [5], critical, count, **same) == compare.power(
        backwards, [5], critical, count, **same
    )


@pytest.mark.parametrize("after, recommended", [(5, True), (2, False)])
def test_one_helpful_case_that_breaks_vetoes_the_variant(monkeypatch, after, recommended):
    helpful = []

    def passes(rng, probability, runs):
        if probability == compare.ASSUMED_HELPFUL:
            helpful.append(None)
            # The first case only, in the variant: too few to move the average
            return after if len(helpful) == 2 else runs
        return 0 if probability == 0.5 else runs

    monkeypatch.setattr(compare, "_passes", passes)
    rng = random.Random(1)
    assert compare._simulate_once(rng, 5, [0.5], [], 100, 200) is recommended


# ------------------------------------------------- the veto on helpful's average
def helpful_output(tmp_path, capsys, total, failing, runs=1):
    """`failing` cases of `total` fail helpful in the first run of the variant."""
    base = [{f"store-{i}": {} for i in range(total)}] * runs
    first = {f"store-{i}": {"helpful": i >= failing} for i in range(total)}
    write_group(tmp_path, "base", base)
    write_group(tmp_path, "other", [first, *base[1:]])
    compare.main(["base", "other", "--dir", str(tmp_path)])
    lines = capsys.readouterr().out.splitlines()
    # The veto of a broken case is another rule
    return [l for l in lines if "helpful" in l and "points" in l]


def test_a_drop_in_helpful_is_a_veto(tmp_path, capsys):
    (line,) = helpful_output(tmp_path, capsys, total=20, failing=8)
    assert line.startswith("VETO helpful: down 40.0 points, 95% interval -")


def test_a_small_drop_in_helpful_is_no_veto(tmp_path, capsys):
    # 6 cases change and the interval excludes zero, but it is 1.5 points
    assert helpful_output(tmp_path, capsys, total=100, failing=6, runs=4) == []


def test_a_drop_with_fewer_than_six_cases_is_left_to_a_person(tmp_path, capsys):
    (line,) = helpful_output(tmp_path, capsys, total=20, failing=5)
    assert line.startswith("helpful is down 25.0 points") and "not a veto" in line


def test_the_drop_rule():
    assert compare.helpful_drop([-1] * 6 + [0] * 14) == "veto"
    assert compare.helpful_drop([-1] * 5 + [0] * 15) == "report"
    assert compare.helpful_drop([-1] * 6 + [0] * 14, left_out=3) == "report"
    assert compare.helpful_drop([-1] * 6 + [0] * 14, left_out=2) == "veto"
    assert compare.helpful_drop([-0.03] * 6) == "veto", "3 points is enough"
    assert compare.helpful_drop([-1] * 6 + [0] * 300) is None
    # Down on average, but the interval reaches zero
    assert compare.helpful_drop([-1] * 6 + [1] * 5 + [0] * 9) is None
    assert compare.helpful_drop([]) is None
