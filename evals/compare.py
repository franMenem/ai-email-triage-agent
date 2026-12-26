"""
Compares groups of repeated runs (run_evals.py --name) without mistaking luck for an
improvement. No network.

    uv run python -m evals.compare haiku-base                  # one group
    uv run python -m evals.compare haiku-base haiku-variant    # second against first
    uv run python -m evals.compare --power FILE... GROUP...    # how many runs are needed
    uv run python -m evals.compare --false-blocks haiku-base   # would the CI check cry wolf?
    uv run python -m evals.compare --write-baseline haiku-base # baseline of the CI check

The unit is the case, not the run: each case has a pass rate per check (over the runs
where the check applies and has a verdict), two groups are compared case by case, and
the 95% interval comes from resampling the cases (bootstrap). Runs of the same case
are not independent, so they don't add up as if they were different emails.

A check that is missing (no verdict, or it didn't apply) in more than half of the runs
of a case leaves that case out of both groups for that check; it is listed. With more
than 2 cases left out, no conclusion is drawn about that check.
"""

import argparse
import json
import math
import random
import statistics
from pathlib import Path

from evals.rescore import group_files
from evals.run_evals import calibration_agreement, calibration_warnings, needs_rescore
from evals.scoring import CHECKS, JUDGED_CHECKS, all_passed, outcome

EVALS_DIR = Path(__file__).parent
ALL = "all checks"
MAX_LEFT_OUT = 2
# With fewer cases that change than this, the interval is optimistic
MIN_CHANGED = 6
BOOTSTRAP_SAMPLES = 10_000
SEED = 7

# The decision rule for a prompt variant, fixed before measuring it
MIN_GAIN = 0.03
# helpful has almost no history: the power simulation assumes this rate in both groups
ASSUMED_HELPFUL = 0.97
# The observed rates are pulled towards the mean of the group as if each case had these
# many extra runs at the mean: with few runs a case looks like it never or always
# fails. Two weights, so the results are a range.
SMOOTHING = (0.5, 3.0)

# The CI check (gate.py): a pair that fails is run this many more times and is
# confirmed with this many failures in total; the judged checks block only with this
# many cases confirmed at once, or with one critical case
GATE_REPEATS = 2
GATE_FAILS = 2
GATE_JUDGE_CASES = 3

# The false block simulation: failure rates are drawn from what the runs allow to
# believe, around a group mean that is never taken as zero
FAILURE_FLOOR = 0.01
DRAWS = 2000


# --- Loading ----------------------------------------------------------------------
def load_group(directory, name):
    """The runs of a group, checked: complete and all of exactly the same thing."""
    paths = group_files(directory, name)
    if not paths:
        raise SystemExit(f"No runs of {name!r} in {directory}")
    runs = [json.loads(path.read_text()) for path in paths]
    for path, run in zip(paths, runs):
        if "fingerprints" not in run or "complete" not in run:
            raise SystemExit(f"{path.name} has no fingerprints: it isn't a group run")
        if not run["complete"]:
            how = (
                f"python -m evals.rescore {name} --judge --max-usd N"
                if needs_rescore(run)
                else "repeat the run_evals command"
            )
            raise SystemExit(f"{path.name} is incomplete: finish it first ({how})")
        if run["fingerprints"] != runs[0]["fingerprints"]:
            raise SystemExit(f"{path.name} isn't the same as {paths[0].name}")
    # A group cut before its last run was created has complete files, but not all
    wanted = max(run.get("repeat", 1) for run in runs)
    if len(runs) < wanted:
        raise SystemExit(
            f"{name!r} has {len(runs)} of the {wanted} runs asked for: finish it first"
        )
    return runs


def check_comparable(base, other, ids, allow_code_change=False):
    """Stops if the two groups weren't judged and scored the same way. Returns the
    notes to print with the comparison."""
    a, b = base[0]["fingerprints"], other[0]["fingerprints"]
    for key in ("judge_hash", "scoring_hash"):
        if a[key] != b[key]:
            raise SystemExit(f"The groups have a different {key}: can't compare them")
    for case_id in ids:
        for key in ("input_hash", "expected_hash"):
            if a["cases"][case_id][key] != b["cases"][case_id][key]:
                raise SystemExit(f"{case_id} has a different {key} in each group")
    if a["code_hash"] == b["code_hash"]:
        return []
    if not allow_code_change:
        raise SystemExit(
            "The agent's code or data changed between the groups (--allow-code-change)"
        )
    return ["NOTE: the agent's code or data is different in the two groups."]


def select_ids(groups, only=None, profiles=None):
    """The cases that are in every group, limited by id prefixes and profiles."""
    cases = groups[0][0]["fingerprints"]["cases"]
    ids = [i for i in cases if all(i in g[0]["fingerprints"]["cases"] for g in groups)]
    if only:
        ids = [i for i in ids if i.startswith(tuple(only.split(",")))]
    if profiles:
        ids = [i for i in ids if cases[i]["profile"] in profiles.split(",")]
    if not ids:
        raise SystemExit("No case is in every group with those filters")
    return ids


# --- Rates ------------------------------------------------------------------------
def outcomes_of(runs, case_id, name):
    """The outcome of one check of one case in each run."""
    found = []
    for run in runs:
        checks = next(r["checks"] for r in run["results"] if r["id"] == case_id)
        if name == ALL:
            whole = all_passed(checks)
            found.append({True: "pass", False: "fail", None: "unknown"}[whole])
        else:
            found.append(outcome(checks[name]) if name in checks else "na")
    return found


def rate(outcomes):
    """The pass rate, or None if more than half of the runs are missing."""
    verdicts = [o for o in outcomes if o in ("pass", "fail")]
    if not verdicts or len(outcomes) - len(verdicts) > len(outcomes) / 2:
        return None
    return verdicts.count("pass") / len(verdicts)


def check_names(groups):
    judged = all(run["judge"] for runs in groups for run in runs)
    return CHECKS + (JUDGED_CHECKS if judged else []) + [ALL]


def rates_by_case(groups, ids, name):
    """([{case: rate} of each group], cases left out) for one check. A case where the
    check doesn't apply in any run of any group isn't counted nor listed."""
    rates = [{} for _ in groups]
    left_out = []
    for case_id in ids:
        outcomes = [outcomes_of(runs, case_id, name) for runs in groups]
        if all(o == "na" for group in outcomes for o in group):
            continue
        found = [rate(group) for group in outcomes]
        if None in found:
            left_out.append(case_id)
            continue
        for group, value in zip(rates, found):
            group[case_id] = value
    return rates, left_out


def bootstrap_interval(diffs, samples=BOOTSTRAP_SAMPLES, seed=SEED):
    """95% interval of the mean difference, resampling the cases."""
    rng = random.Random(seed)
    size = len(diffs)
    means = sorted(sum(rng.choices(diffs, k=size)) / size for _ in range(samples))
    return means[int(0.025 * samples)], means[int(0.975 * samples) - 1]


def _mean(values):
    return statistics.fmean(values) if values else None


def helpful_drop(diffs, left_out=0, samples=BOOTSTRAP_SAMPLES):
    """The veto on the average of helpful, for the report and for --power: it drops
    3 points or more and the whole interval is below zero. `diffs`: variant minus
    base, case by case. Returns "veto"; "report" when it drops that much but too few
    cases changed, or too many were left out, to conclude (a person decides); or
    None."""
    if not diffs or _mean(diffs) > -MIN_GAIN + 1e-9:
        return None
    if sum(d != 0 for d in diffs) < MIN_CHANGED or left_out > MAX_LEFT_OUT:
        return "report"
    return "veto" if bootstrap_interval(diffs, samples)[1] < 0 else None


def cost_and_time(runs, ids):
    """Mean USD per email (agent and judges apart) and median seconds."""
    results = [r for run in runs for r in run["results"] if r["id"] in ids]
    costs = {
        role: _mean([r.get("cost_usd", {}).get(role, 0.0) for r in results])
        for role in ("agent", "judge")
    }
    return costs, statistics.median(r["seconds"] for r in results)


# --- One group, two groups --------------------------------------------------------
def group_stats(runs, ids):
    """Per check: mean, lowest and highest rate between the runs."""
    stats = {}
    for name in check_names([runs]):
        (rates,), left_out = rates_by_case([runs], ids, name)
        per_run = []
        for run in runs:
            outcomes = [outcomes_of([run], i, name)[0] for i in rates]
            verdicts = [o for o in outcomes if o in ("pass", "fail")]
            if verdicts:
                per_run.append(verdicts.count("pass") / len(verdicts))
        stats[name] = {
            "cases": len(rates),
            "mean": _mean(list(rates.values())),
            "min": min(per_run, default=None),
            "max": max(per_run, default=None),
            "left_out": left_out,
        }
    return stats


def differences(base, other, ids):
    """Per check: the difference case by case (other minus base) and its interval."""
    found = {}
    for name in check_names([base, other]):
        (before, after), left_out = rates_by_case([base, other], ids, name)
        diffs = [after[i] - before[i] for i in before]
        better = [i for i in before if after[i] > before[i]]
        worse = [i for i in before if after[i] < before[i]]
        found[name] = {
            "cases": len(diffs),
            "base": _mean(list(before.values())),
            "other": _mean(list(after.values())),
            "difference": _mean(diffs),
            "interval": bootstrap_interval(diffs) if diffs else None,
            "better": better,
            "worse": worse,
            "conclusive": len(better) + len(worse) >= MIN_CHANGED
            and len(left_out) <= MAX_LEFT_OUT,
            # Passed in every run of the base and fails in most of the other's
            "broken": [i for i in before if before[i] == 1 and after[i] < 0.5],
            "left_out": left_out,
        }
        if name == "helpful":
            found[name]["drop"] = helpful_drop(diffs, len(left_out))
    return found


def _percent(value):
    return "-" if value is None else f"{100 * value:.1f}%"


def _points(value):
    return "-" if value is None else f"{100 * value:+.1f}"


def print_table(header, rows, markdown=False):
    if markdown:
        print("| " + " | ".join(header) + " |")
        print("|" + "---|" * len(header))
        for row in rows:
            print("| " + " | ".join(row) + " |")
        return
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
    for row in [header, *rows]:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())


def _print_left_out(stats):
    for name, one in stats.items():
        if one["left_out"]:
            warning = (
                " -> no conclusions about this check"
                if len(one["left_out"]) > MAX_LEFT_OUT
                else ""
            )
            print(f"Left out of {name}: {one['left_out']}{warning}")


def _print_costs(label, runs, ids, markdown):
    costs, seconds = cost_and_time(runs, ids)
    text = (
        f"{label}: {len(runs)} runs, {runs[0]['model']} | cost per 1,000 emails: "
        f"USD {1000 * costs['agent']:.2f} (judges USD {1000 * costs['judge']:.2f}) "
        f"| median seconds: {seconds:.1f}"
    )
    print(f"- {text}" if markdown else text)


def report_one(name, runs, ids, markdown=False):
    stats = group_stats(runs, ids)
    print_table(
        ["check", "cases", "mean", "lowest run", "highest run"],
        [
            [check, str(s["cases"]), _percent(s["mean"]), _percent(s["min"]), _percent(s["max"])]
            for check, s in stats.items()
        ],
        markdown,
    )
    print()
    _print_costs(name, runs, ids, markdown)
    _print_left_out(stats)
    print(f"\nRuns in which each case passed all checks (of {len(runs)}):")
    for case_id in ids:
        print(f"- {case_id}: {outcomes_of(runs, case_id, ALL).count('pass')}")


def report_two(names, base, other, ids, notes, markdown=False):
    found = differences(base, other, ids)
    for note in notes:
        print(note)
    print(f"{names[1]} against {names[0]}, {len(ids)} cases\n")
    before, after = (runs[0]["fingerprints"]["cases"] for runs in (base, other))
    for label, has, lacks in ((names[0], before, after), (names[1], after, before)):
        alone = [i for i in has if i not in lacks]
        if alone:
            print(f"Only in {label}, not compared: {', '.join(alone)}")
    rows = []
    for check, one in found.items():
        interval = one["interval"]
        verdict = "" if one["conclusive"] else "inconclusive"
        rows.append(
            [
                check,
                str(one["cases"]),
                _percent(one["base"]),
                _percent(one["other"]),
                _points(one["difference"]),
                "-" if not interval else f"{_points(interval[0])} to {_points(interval[1])}",
                f"{len(one['better'])} / {len(one['worse'])}",
                verdict,
            ]
        )
    print_table(
        ["check", "cases", names[0], names[1], "points", "95% interval", "better / worse", ""],
        rows,
        markdown,
    )
    print()
    for label, runs in zip(names, (base, other)):
        _print_costs(label, runs, ids, markdown)
    _print_left_out(found)
    critical = {r["id"] for r in base[0]["results"] if r.get("critical")}
    for check, one in found.items():
        for kind in ("better", "worse"):
            if one[kind]:
                marked = [f"{i} (critical)" if i in critical else i for i in one[kind]]
                print(f"{check}, {kind}: {', '.join(marked)}")
        broken = [
            i for i in one["broken"] if i in critical or check == "helpful"
        ]
        if broken and check != ALL:
            print(f"VETO {check}: passed always in {names[0]}, fails most runs: {broken}")
    helpful = found.get("helpful", {})
    if helpful.get("drop") == "veto":
        low, high = helpful["interval"]
        print(
            f"VETO helpful: down {-100 * helpful['difference']:.1f} points, "
            f"95% interval {_points(low)} to {_points(high)}"
        )
    elif helpful.get("drop") == "report":
        print(
            f"helpful is down {-100 * helpful['difference']:.1f} points but it is "
            "inconclusive: not a veto, reported for a person to decide"
        )


# --- Old files: how many runs, and false blocks -----------------------------------
def load_runs(names, directory):
    """Result files or group names, without asking for fingerprints: every run."""
    runs = []
    for name in names:
        paths = [Path(name)] if name.endswith(".json") else group_files(directory, name)
        if not paths:
            raise SystemExit(f"No runs of {name!r} in {directory}")
        runs += [json.loads(path.read_text()) for path in paths]
    return runs


def history(runs):
    """{check: {case: [passed, ...]}} of the runs. In files older than "not
    applicable", a judge that had no reply to read passed: it isn't counted."""
    found = {}
    for run in runs:
        for result in run["results"]:
            for name, check in result.get("checks", {}).items():
                old_na = name in JUDGED_CHECKS and check["detail"] == "no reply drafted"
                if outcome(check) in ("pass", "fail") and not (old_na and check["passed"]):
                    case = found.setdefault(name, {}).setdefault(result["id"], [])
                    case.append(outcome(check) == "pass")
    return found


def smoothed(cases, weight):
    """{case: pass probability}, pulled towards the mean of the group."""
    mean = _mean([v for values in cases.values() for v in values])
    return {
        case_id: (sum(values) + weight * mean) / (len(values) + weight)
        for case_id, values in cases.items()
    }


def _passes(rng, probability, runs):
    return sum(rng.random() < probability for _ in range(runs))


def _interval_above_zero(rng, diffs, samples):
    """Whether the 95% interval of the mean difference is all above zero."""
    size = len(diffs)
    allowed = int(0.025 * samples)
    for _ in range(samples):
        if sum(rng.choices(diffs, k=size)) <= 1e-9:
            allowed -= 1
            if allowed < 0:
                return False
    return True


def _simulate_once(rng, runs, faithful, critical, case_count, samples):
    """One pair of groups of `runs` runs where the variant really halves the
    unfaithful drafts and changes nothing else. True if the rule recommends it.
    The cases are drawn from the rates seen (`faithful`)."""
    diffs = []
    for p in rng.choices(faithful, k=case_count):
        before = _passes(rng, p, runs)
        after = _passes(rng, 1 - (1 - p) / 2, runs)
        diffs.append((after - before) / runs)
    if sum(d != 0 for d in diffs) < MIN_CHANGED or sum(diffs) / len(diffs) < MIN_GAIN:
        return False
    # Veto: in helpful or in a check of a critical case, a case that passed always in
    # the base fails in most runs of the variant
    for p, p_variant in critical:
        if _passes(rng, p, runs) == runs and _passes(rng, p_variant, runs) < runs / 2:
            return False
    helpful = []
    for _ in range(case_count):
        before = _passes(rng, ASSUMED_HELPFUL, runs)
        after = _passes(rng, ASSUMED_HELPFUL, runs)
        if before == runs and after < runs / 2:
            return False
        helpful.append((after - before) / runs)
    if helpful_drop(helpful, samples=samples) == "veto":
        return False
    return _interval_above_zero(rng, diffs, samples)


def planned_cases(cases):
    """The critical ids, and how many cases the comparison of the variant will have:
    the ones of the profiles a variant changes where a reply is expected."""
    count = sum(
        c["profile"] != "hr" and c["expected"].get("needs_reply", True) for c in cases
    )
    return {c["id"] for c in cases if c.get("critical")}, count


def power(
    runs,
    run_counts,
    critical_ids,
    case_count=None,
    simulations=2000,
    samples=1000,
    seed=SEED,
):
    """{number of runs: (lowest, highest)} probability of meeting the whole rule.
    `case_count`: cases of the future comparison (None: as many as in these files).
    Each simulation draws that many from the rates seen in the files."""
    found = history(runs)
    if "faithful" not in found:
        raise SystemExit("These files have no faithful verdicts")
    ranges = {}
    for count in run_counts:
        values = []
        for weight in SMOOTHING:
            rates = {name: smoothed(cases, weight) for name, cases in found.items()}
            # Sorted: the result doesn't depend on the order of the files or cases
            faithful = sorted(rates["faithful"].values())
            size = case_count or len(faithful)
            # (rate in the base, rate in the variant) of each pair of a critical case
            critical = [
                (p, 1 - (1 - p) / 2 if name == "faithful" else p)
                for name, cases in sorted(rates.items())
                if name != "helpful"
                for case_id, p in sorted(cases.items())
                if case_id in critical_ids
            ]
            rng = random.Random(seed)
            wins = sum(
                _simulate_once(rng, count, faithful, critical, size, samples)
                for _ in range(simulations)
            )
            values.append(wins / simulations)
        ranges[count] = (min(values), max(values))
    return ranges


def _confirmed(p, fails_needed):
    """Probability that a pair with pass probability p fails the CI run and, with
    the repeats, gets `fails_needed` failures."""
    q = 1 - p
    more = fails_needed - 1
    return q * sum(
        math.comb(GATE_REPEATS, k) * q**k * p ** (GATE_REPEATS - k)
        for k in range(more, GATE_REPEATS + 1)
    )


def _at_least(probabilities, count):
    """Probability that `count` or more of these independent events happen."""
    exactly = [1.0] + [0.0] * count  # the last one is "count or more"
    for p in probabilities:
        exactly[count] += exactly[count - 1] * p
        for k in range(count - 1, 0, -1):
            exactly[k] = exactly[k] * (1 - p) + exactly[k - 1] * p
        exactly[0] *= 1 - p
    return exactly[count]


def false_blocks(
    runs,
    fails_needed=GATE_FAILS,
    judge_cases=GATE_JUDGE_CASES,
    informative=(),
    draws=DRAWS,
    seed=SEED,
    critical_ids=frozenset(),
):
    """How often the CI check (gate.py, same rule) would block with nothing changed,
    taking these runs as its baseline. {part: (lowest, highest)}.

    A pair that always passed can still fail sometimes. Each draw takes a failure
    rate for every pair from its Beta posterior (prior: the mean failure rate of the
    check, with the weights of SMOOTHING) and computes the probability of blocking
    with those rates; the result is the mean over the draws. The critical cases are
    `critical_ids` and the ones the runs mark as such (old files mark none)."""
    found = history(runs)
    critical = set(critical_ids)
    critical |= {r["id"] for run in runs for r in run["results"] if r.get("critical")}
    values = {"deterministic": [], "judges": [], "total": []}
    for weight in SMOOTHING:
        pairs = []  # (check, case, alpha, beta) of the pairs that can block
        for name, cases in found.items():
            if name in informative:
                continue
            passed = _mean([v for results in cases.values() for v in results])
            mean = max(1 - passed, FAILURE_FLOOR)
            pairs += [
                (name, case_id, weight * mean, weight * (1 - mean) + len(results))
                for case_id, results in cases.items()
                if all(results)  # only pairs that passed always can block
            ]
        rng = random.Random(seed)
        sums = dict.fromkeys(values, 0.0)
        for _ in range(draws):
            quiet, judged = 1.0, {}
            for name, case_id, alpha, beta in pairs:
                p = _confirmed(1 - rng.betavariate(alpha, beta), fails_needed)
                if name in JUDGED_CHECKS:
                    # The judged checks count cases: a case counts once
                    judged[case_id] = 1 - (1 - judged.get(case_id, 0)) * (1 - p)
                else:
                    quiet *= 1 - p
            # One critical case blocks alone; if none does, the others are counted
            no_critical = math.prod(1 - p for c, p in judged.items() if c in critical)
            others = [p for c, p in judged.items() if c not in critical]
            blocked_by_judges = 1 - no_critical * (1 - _at_least(others, judge_cases))
            sums["deterministic"] += 1 - quiet
            sums["judges"] += blocked_by_judges
            sums["total"] += 1 - quiet * (1 - blocked_by_judges)
        for part, total in sums.items():
            values[part].append(total / draws)
    return {part: (min(v), max(v)) for part, v in values.items()}


# --- The baseline of the CI check -------------------------------------------------
def always_passed(runs, ids):
    """{case: [checks that passed in every run]}, the pairs the CI check protects."""
    found = {case_id: [] for case_id in ids}
    for name in check_names([runs]):
        if name == ALL:
            continue
        (rates,), _ = rates_by_case([runs], ids, name)
        for case_id, value in rates.items():
            if value == 1:
                found[case_id].append(name)
    return found


def baseline(runs, ids, fails=GATE_FAILS, judge_cases=GATE_JUDGE_CASES, informative=()):
    """What gate.py needs from a group of runs, and nothing else."""
    if not runs[0]["judge"]:
        raise SystemExit("The baseline needs runs with judges (--judge)")
    unknown = set(informative) - set(CHECKS + JUDGED_CHECKS)
    if unknown:
        raise SystemExit(f"Unknown checks: {sorted(unknown)}")
    prints = runs[0]["fingerprints"]
    passed = always_passed(runs, ids)
    return {
        "model": runs[0]["model"],
        "judge": runs[0]["judge"],
        "judge_hash": prints["judge_hash"],
        "scoring_hash": prints["scoring_hash"],
        "code_hash": prints["code_hash"],  # only to report that it changed
        "minimums": {
            "fails": fails,
            "judge_cases": judge_cases,
            "informative": sorted(informative),
        },
        "cases": {
            case_id: {
                "input_hash": prints["cases"][case_id]["input_hash"],
                "expected_hash": prints["cases"][case_id]["expected_hash"],
                "passed_always": passed[case_id],
            }
            for case_id in ids
        },
    }


def _write_baseline(args, informative):
    runs = load_group(args.dir, args.groups[0])
    ids = select_ids([runs], args.only, args.profiles)
    # The baseline is committed: it must never carry the cases of a client
    known = {c["id"] for c in json.loads((EVALS_DIR / "cases.json").read_text())}
    if set(ids) - known:
        raise SystemExit(f"Not cases of evals/cases.json: {sorted(set(ids) - known)}")
    data = baseline(runs, ids, args.gate_fails, args.judge_cases, informative)
    Path(args.out).write_text(json.dumps(data, indent=1) + "\n")
    if runs[0]["fingerprints"]["variant"]:
        print("NOTE: these runs used a prompt variant, the CI check runs without it.")
    print(f"Saved: {args.out} ({len(ids)} cases)")


def _range(values, decimals=1):
    low, high = (f"{100 * v:.{decimals}f}%" for v in values)
    return f"{low} to {high}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("groups", nargs="+", help="group names: BASE [OTHER]")
    parser.add_argument("--dir", default=EVALS_DIR / "results")
    parser.add_argument("--only", help="case id prefixes, comma separated")
    parser.add_argument("--profiles", help="profiles, comma separated")
    parser.add_argument("--allow-code-change", action="store_true")
    parser.add_argument("--markdown", action="store_true", help="tables for the README")
    parser.add_argument("--power", action="store_true", help="also takes result files")
    parser.add_argument("--runs", default="3,5,7,10", help="numbers of runs for --power")
    parser.add_argument("--false-blocks", action="store_true", help="also takes files")
    parser.add_argument(
        "--cases",
        default=EVALS_DIR / "cases.json",
        help="for --power and --false-blocks: which cases are critical",
    )
    parser.add_argument(
        "--write-baseline", action="store_true", help="baseline of the CI check"
    )
    parser.add_argument("--out", default=EVALS_DIR / "baseline.json")
    # The minimums of the CI check, for --false-blocks and --write-baseline
    parser.add_argument("--gate-fails", type=int, choices=(2, 3), default=GATE_FAILS)
    parser.add_argument("--judge-cases", type=int, default=GATE_JUDGE_CASES)
    parser.add_argument("--informative", default="", help="checks that never block")
    args = parser.parse_args(argv)
    informative = [name for name in args.informative.split(",") if name]

    if args.power:
        cases = json.loads(Path(args.cases).read_text())
        critical_ids, case_count = planned_cases(cases)
        ranges = power(
            load_runs(args.groups, args.dir),
            [int(n) for n in args.runs.split(",")],
            critical_ids,
            case_count,
        )
        print(
            "Probability of recommending a variant that halves the unfaithful drafts, "
            f"with {case_count} cases"
        )
        print_table(
            ["runs", "probability"],
            [[str(n), _range(v)] for n, v in ranges.items()],
            args.markdown,
        )
        return
    if args.false_blocks:
        cases = json.loads(Path(args.cases).read_text())
        found = false_blocks(
            load_runs(args.groups, args.dir),
            args.gate_fails,
            args.judge_cases,
            informative,
            critical_ids=planned_cases(cases)[0],
        )
        print("Probability that the CI check blocks with nothing changed")
        print_table(
            ["part", "probability"],
            [[part, _range(v, 3)] for part, v in found.items()],
            args.markdown,
        )
        return
    if args.write_baseline:
        if len(args.groups) != 1:
            parser.error("--write-baseline takes one group")
        _write_baseline(args, informative)
        return
    if len(args.groups) > 2:
        parser.error("compare takes one or two groups")
    groups = [load_group(args.dir, name) for name in args.groups]
    for judge_hash in sorted({g[0]["fingerprints"]["judge_hash"] or "" for g in groups}):
        for warning in calibration_warnings(judge_hash):
            print(f"WARNING: {warning}")
        for line in calibration_agreement(judge_hash):
            print(line)
    ids = select_ids(groups, args.only, args.profiles)
    if len(groups) == 1:
        report_one(args.groups[0], groups[0], ids, args.markdown)
        return
    notes = check_comparable(*groups, ids, args.allow_code_change)
    report_two(args.groups, *groups, ids, notes, args.markdown)


if __name__ == "__main__":
    main()
