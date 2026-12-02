"""Step 6, the rule shown learning: the rule as it stood after each round of its training (sim/dispatch_stages.json), a run
under any of them (sim.control, "training_round"), the numbers the 3D model's Learning view draws (tools/build_viewer_replay.py),
the view itself and the tour's stop for it (viewer3d/index.html), and what the demo script says of them."""

import importlib.util
import json
import math
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from sim import control, dispatch_learned
from sim.agv import AgvFleet, Energy, Traffic
from sim.kernel import Clock, EventLog
from sim.metrics import check, summary, timeline
from sim.terminal import Terminal

ROOT = Path(__file__).resolve().parent.parent
LEARNED = {"policies": {"dispatch": "learned"}}
SHIFT = {"workload": "shift", "seed": 1, **LEARNED}
MEASURES = ("agv_wait_for_agv_min", "agv_km", "quay_moves_per_crane_hour", "ship_turnaround_min", "cost_min")


def tool(name):
    sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def stages():
    return dispatch_learned.load_stages()


@pytest.fixture(scope="module")
def record():
    return json.loads((ROOT / "docs" / "learned-dispatch-training.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def recorded():
    return json.loads((ROOT / "viewer3d" / "terminal-variants.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def learning(recorded):
    return recorded["learning"]


@pytest.fixture(scope="module")
def page():
    return (ROOT / "viewer3d" / "index.html").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def script():
    return (ROOT / "docs" / "demo-script.md").read_text(encoding="utf-8")


def waited(t_end, step, level):
    """The minutes jobs waited for an AGV in all, from the level of jobs with no AGV at their pickup yet: as the page adds them up."""
    return sum(n * (min((i + 1) * step, t_end) - i * step) / 60.0 for i, n in enumerate(level))


# ---- the rule after each round of its training ------------------------------------------------------------


def test_the_stages_are_the_training_record_and_nothing_else(stages, record):
    curve, trained = record["curve"], json.loads(dispatch_learned.WEIGHTS.read_text(encoding="utf-8"))
    assert stages["features"] == list(dispatch_learned.FEATURES) and stages["made"] == trained["made"] and stages["from"] == "docs/learned-dispatch-training.json"
    assert [st["round"] for st in stages["stages"]] == [c["round"] for c in curve] == list(range(9))
    assert stages["stages"][0]["weights"] == [0.0] * 13 and stages["stages"][0]["shifts"] == 0 and stages["stages"][0]["by_lot"] == 0       # before any training
    for st, c in zip(stages["stages"][1:], curve[1:]):
        assert st["weights"] == c["weights"] and st["shifts"] == c["episodes"] and st["by_lot"] == c["so_far"]["by_lot"] and st["share_by_lot"] == c["epsilon"]
    for st, c in zip(stages["stages"], curve):
        assert {m: st[m] for m in MEASURES} == {m: c[m] for m in MEASURES}
    assert stages["stages"][-1]["weights"] == [trained["weights"][f] for f in dispatch_learned.FEATURES]      # the last round is the rule as trained
    assert (stages["stages"][-1]["shifts"], stages["stages"][-1]["by_lot"]) == (trained["training"]["shifts"], trained["training"]["by_lot"]) == (120, 30745)
    assert stages["development"] == {"seeds": trained["training"]["development_seeds"], "shifts": len(curve[0]["runs"])} and stages["development"]["shifts"] == 8
    assert set(stages["yardsticks"]) == {"nearest_feasible", "nearest_job"}
    for name, y in stages["yardsticks"].items():
        assert y == {m: record["yardsticks"][name][m] for m in MEASURES}


def test_the_stages_file_is_written_with_the_write_up(stages, record):
    learner = tool("learned_dispatch")
    trained = json.loads(dispatch_learned.WEIGHTS.read_text(encoding="utf-8"))
    assert learner.stages_file(trained, record) == dispatch_learned.STAGES.read_text(encoding="utf-8")
    assert dispatch_learned.STAGES in learner.documents()                    # so `report --check`, which the preflight runs, holds it too
    assert learner.report(True, say=lambda line: None) == 0


def test_weights_after_a_round_and_what_it_refuses(tmp_path, stages):
    assert dispatch_learned.weights_after(0) == (0.0,) * 13
    assert dispatch_learned.weights_after(8) == tuple(json.loads(dispatch_learned.WEIGHTS.read_text(encoding="utf-8"))["weights"][f] for f in dispatch_learned.FEATURES)
    assert dispatch_learned.weights_after(1) == tuple(stages["stages"][1]["weights"]) != dispatch_learned.weights_after(8)
    for bad in (9, -1, True, 1.0, "1", None):
        with pytest.raises(ValueError, match="whole number from 0 to 8"):
            dispatch_learned.weights_after(bad)
    with pytest.raises(ValueError, match="dispatch_stages.json is missing.*python tools/learned_dispatch.py report"):
        dispatch_learned.load_stages(tmp_path / "dispatch_stages.json")
    other = tmp_path / "other.json"
    for change in ({"features": ["drive"]}, {"stages": stages["stages"][1:]}, {"stages": [{**stages["stages"][0], "weights": [0.0]}]}):
        other.write_text(json.dumps({**stages, **change}), encoding="utf-8")
        with pytest.raises(ValueError, match="does not fit the rule as it is now"):
            dispatch_learned.load_stages(other)


def test_untrained_the_rule_takes_the_job_that_waited_longest_and_the_lowest_numbered_agv():
    fleet = SimpleNamespace(weights=dispatch_learned.weights_after(0), clock=SimpleNamespace(now=900.0), agvs={})
    old, new = SimpleNamespace(kind="store", released=100.0, id="J1"), SimpleNamespace(kind="store", released=700.0, id="J2")
    near, far = SimpleNamespace(n=7), SimpleNamespace(n=2)
    pairs = [(new, near, 3), (old, near, 40), (old, far, 90), (new, far, 60)]
    assert dispatch_learned.learned(fleet, pairs) == (old, far, 90)                           # the longest drive on offer: it takes no account of it
    assert dispatch_learned.nearest_job(fleet, pairs) == (new, near, 3)
    fleet.weights = dispatch_learned.weights_after(8)
    assert dispatch_learned.learned(fleet, pairs)[1] is near                                  # trained, it weighs the drive


# ---- a run under the rule at a stage ----------------------------------------------------------------------


def test_a_run_can_be_made_under_the_rule_at_any_round(dames):
    assert control.scenario_for(LEARNED).dispatch_weights is None                             # left out: the rule as trained, from its own file
    sc = control.scenario_for({**LEARNED, "training_round": 0})
    assert sc.dispatch_weights == (0.0,) * 13 and sc.policies["dispatch"] == "learned"
    assert control.scenario_for({**SHIFT, "training_round": 1}).dispatch_weights == dispatch_learned.weights_after(1)
    runs = {n: control.run({**LEARNED, **({} if n is None else {"training_round": n})}, dames) for n in (None, 8, 0)}
    assert all(not check(t) for t in runs.values())
    assert runs[0].fleet.weights == (0.0,) * 13 and runs[8].fleet.weights == runs[None].fleet.weights
    assert summary(runs[8]) == summary(runs[None]) and runs[8].end_s == runs[None].end_s      # the last round is the rule as trained: the same run
    assert summary(runs[0]) != summary(runs[None])
    assert Terminal(dames, sc).fleet.weights == (0.0,) * 13


def test_what_the_setting_refuses(dames):
    with pytest.raises(ValueError, match='training_round is a setting of the learned dispatch rule: it needs "policies": {"dispatch": "learned"}'):
        control.scenario_for({"training_round": 0})
    with pytest.raises(ValueError, match="learned dispatch rule"):
        control.scenario_for({"workload": "shift", "training_round": 2, "policies": {"dispatch": "nearest_job"}})
    for bad in (9, -1, 2.5, "0", True):
        with pytest.raises(ValueError, match="the training round must be a whole number from 0 to 8"):
            control.scenario_for({**LEARNED, "training_round": bad})
    clock = Clock()
    traffic = Traffic(clock, dames, EventLog(clock), Energy())
    with pytest.raises(ValueError, match="weights are for the learned dispatch rule"):
        AgvFleet(clock, dames, traffic, traffic.log, n=4, policy="nearest_job", weights=(0.0,) * 13)
    with pytest.raises(ValueError, match="one for each of the 13 things it looks at"):
        AgvFleet(clock, dames, traffic, traffic.log, n=4, policy="learned", weights=(0.0, 1.0))


def test_the_series_counts_what_the_rule_was_trained_to_keep_low(dames):
    """jobs_unserved is the level of jobs with no AGV at their pickup yet. Added up over the run it is the wait of every job for
    its AGV: the cost in the words of the weights file, read every ten seconds there and exactly here."""
    t = control.run({}, dames)
    series = timeline(t)
    assert len(series["jobs_unserved"]) == series["n"] and all(a >= b - 1e-9 for a, b in zip(series["jobs_unserved"], series["jobs_waiting"]))    # a job with no AGV yet is among them
    by_job = sum((j.times["at_pickup"] - j.released) / 60.0 for j in t.fleet.jobs if "at_pickup" in j.times)
    assert all("at_pickup" in j.times for j in t.fleet.jobs) and waited(t.end_s, series["step_s"], series["jobs_unserved"]) == pytest.approx(by_job, rel=0.01)
    assert "no AGV at its pickup yet" in json.loads(dispatch_learned.WEIGHTS.read_text(encoding="utf-8"))["cost_in_words"]


# ---- what the Learning view draws -------------------------------------------------------------------------


def test_the_learned_shift_is_a_what_if_and_the_page_has_the_same_shift_earlier(learning, recorded, stages):
    builder = tool("build_viewer_replay")
    variant = next(v for v in recorded["variants"] if v["id"] == learning["run"] == builder.LEARN_RUN == "shift-learned")
    assert variant["settings"] == SHIFT == next(v["settings"] for v in control.VARIANTS if v["id"] == "shift-learned") and "Learning" in variant["about"]
    planned = next(v for v in recorded["variants"] if v["id"] == "shift")
    assert {**planned["settings"], **LEARNED} == SHIFT                                         # the shift the tour already shows, with one thing changed
    assert [e["round"] for e in learning["earlier"]] == list(builder.LEARN_EARLIER) == [0, 1]
    for e in learning["earlier"]:
        assert e["settings"] == {**SHIFT, "training_round": e["round"]} and len(e["jobs_unserved"]) == math.ceil(e["t_end"] / e["step_s"])
        assert set(e["summary"]) == set(builder.LEARN_NUMBERS) and abs(e["summary"]["end_min"] * 60 - e["t_end"]) <= 3.0      # the end, to a tenth of a minute
    # the curve is the stages file's
    assert learning["rounds"] == [{k: st[k] for k in ("round", "shifts", "by_lot", *MEASURES)} for st in stages["stages"]]
    assert learning["yardsticks"] == stages["yardsticks"] and learning["development"] == stages["development"] and learning == {**builder.learning_curve(), "earlier": learning["earlier"]}


def test_this_shift_shows_what_the_curve_shows(learning, recorded):
    """A shift the training never saw (seed 1 is one of the test's): untrained the rule does clearly worse on it, and after the first
    round about as it does when trained. The figures the dashboard's table gives."""
    run = next(v for v in recorded["variants"] if v["id"] == "shift-learned")["replay"]
    before, first = learning["earlier"]
    total = {0: waited(before["t_end"], before["step_s"], before["jobs_unserved"]), 1: waited(first["t_end"], first["step_s"], first["jobs_unserved"]),
             8: waited(run["t_end"], run["series"]["step_s"], run["series"]["jobs_unserved"])}
    assert [round(total[n]) for n in (0, 1, 8)] == [5123, 4247, 4269]
    assert total[8] < 0.9 * total[0] and abs(total[1] - total[8]) < 0.02 * total[8]
    assert (before["summary"]["agv_wait_for_agv_min"], first["summary"]["agv_wait_for_agv_min"], run["summary"]["agv_wait_for_agv_min"]) == (6.4, 5.3, 5.3)
    assert before["summary"]["agv_km"] > 1.05 * run["summary"]["agv_km"] and before["summary"]["ship_turnaround_min"] > run["summary"]["ship_turnaround_min"]
    rounds = learning["rounds"]
    gained = [(rounds[0][m] - rounds[1][m]) / (rounds[0][m] - rounds[-1][m]) for m in ("agv_wait_for_agv_min", "agv_km")]
    assert all(g >= 0.9 for g in gained)                                                        # "nearly all of it gained in the first round"
    changes = " ".join((ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split())
    assert f"jobs wait {total[0]:,.0f} minutes in all untrained, {total[1]:,.0f} after the first round and {total[8]:,.0f} as trained" in changes


def test_the_control_room_page_carries_the_learning_too():
    room = tool("control_room").ControlRoom()
    data = json.loads(room.page.split("window.PORT_DATA = ", 1)[1].split(";</script>", 1)[0].replace("<\\/", "</"))
    kept = json.loads((ROOT / "viewer3d" / "terminal-variants.json").read_text(encoding="utf-8"))["learning"]
    assert data["variants"]["learning"] == kept                                               # the curve from the stages file, the earlier runs as recorded
    assert [v["id"] for v in data["variants"]["variants"]][-2:] == ["shift", "shift-learned"] and all(v["replay"] is None for v in data["variants"]["variants"])


# ---- the view and the tour's stop -------------------------------------------------------------------------


def test_the_dashboard_has_a_learning_view_beside_that_run_only(page):
    assert '<button type="button" data-tab="learn" id="tab-learn" aria-pressed="false" hidden>Learning</button>' in page
    assert '<div class="charts learn" id="learn" hidden></div>' in page
    assert "const LEARN = (data.variants && data.variants.learning) || null;" in page
    assert "canon(r.settings) !== canon(v.settings)) return null;" in page                    # only the run the page has the earlier rounds of
    assert "tabLearn.hidden = !(dash && dash.learn);" in page and 'if (dashTab === "learn" && !(dash && dash.learn)) dashTab = "charts";' in page
    assert '["charts", "why", "table", "learn"].includes(tab)' in page and 'learnEl.hidden = dashTab !== "learn";' in page
    for part in ("function drawCurve(fig, key, digits, what)", "function drawLearn()", "function learnTable()", "function learnOf(r)",
                 'drawCurve(el("fig-learn-wait"), "agv_wait_for_agv_min", 2,', 'drawCurve(el("fig-learn-km"), "agv_km", 0,', 'figure("learn-shift", "Jobs waiting for an AGV, this shift", "minutes so far")'):
        assert part in page, part
    assert "the axis does not start at zero" in page and "Arrow keys read each round. The Table view has every number." in page
    assert '["nearest_feasible", "Planned rule", "The planned rule (Nearest with charge)", "dash", "6 4"]' in page
    assert '["nearest_job", "One line, by hand", "One line written by hand (Nearest job first)", "dots", "2 4"]' in page
    assert control.POLICY_NAMES["nearest_feasible"] == "Nearest with charge" and control.POLICY_NAMES["nearest_job"] == "Nearest job first"
    assert '(dash.learn ? learnTable() : "")' in page                                         # the same numbers as a table
    assert ".charts.learn { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1.3fr); }" in page
    assert ".charts, .charts.learn { grid-template-columns: minmax(0, 1fr); }" in page          # one column on a phone
    assert "gapTo: o.own ? before : null" in page and 'dash: o.own || !o.round ? null : "5 4"' in page      # the saving shaded; a line that lies on another dashed


def test_the_tour_stops_on_the_learning(page, learning, script):
    stops = page.split("function buildShots() {", 1)[1].split("const capKicker", 1)[0]
    titles = re.findall(r'shots\.push\(\{ module: "([^"]+)", title: (?:"([^"]+)"|[^,]+),', stops)
    names = [t for _, t in titles]
    at = names.index("A rule that learned")
    assert titles[at][0] == "AGVs" and names[at - 1] == "A whole shift" and names[at + 1] == "Where vehicles wait"
    stop = stops.split('title: "A rule that learned"', 1)[1].split("shots.push(", 1)[0]
    assert 'run: taught, dash: "learn", needsDash: true' in stop and 'v.id === "shift-learned" && (v.replay || CONTROL)' in stops
    # the caption's sentence, from the numbers it is computed from
    rounds = learning["rounds"]
    a, b = rounds[0]["agv_wait_for_agv_min"], rounds[-1]["agv_wait_for_agv_min"]
    assert (f"{b:.1f}", f"{a:.1f}", rounds[-1]["shifts"], learning["development"]["shifts"]) == ("5.5", "6.2", 120, 8)
    for part in ("It trained on ${b.shifts} simulated shifts: on ", "${LEARN.development.shifts} others kept aside, a job waits ${w(b).toFixed(1)} minutes for its AGV instead of ${w(a).toFixed(1)}",
                 "nearly all of it gained in the first round", "(w(a) - w(R[1])) / (w(a) - w(b)) >= 0.9", "A rule one line long, written by hand, does as well: the dotted line."):
        assert part in stop, part
    hand = learning["yardsticks"]["nearest_job"]
    assert hand["agv_wait_for_agv_min"] <= b and hand["agv_km"] <= rounds[-1]["agv_km"]         # "does as well": on these shifts it does no worse
    # and the script
    row = re.search(r"^\| (\d+) \| AGVs \| A rule that learned \| (\d+) s \|", script, flags=re.M)
    assert row and int(row.group(1)) == 16                     # the page lists two ways of showing Charging and plays one, so its own count runs one ahead
    order = [title.strip() for _, title in re.findall(r"^\| (\d+) \| [^|]+ \| ([^|]+) \| \d+ s \|", script, flags=re.M)]
    assert order[14:17] == ["A whole shift", "A rule that learned", "Where vehicles wait"] and len(order) == 19
    assert "The tour has 19 stops" in script and "| Layout | 1, 17, 18, 19 |" in script and "| AGVs | 4, 5, 12, 16 |" in script
    assert "**The shift under the learned rule**" in script and next(v["title"] for v in control.VARIANTS if v["id"] == "shift-learned") == "The shift under the learned rule"
    assert "Stop 16 of the tour shows the learning" in script
