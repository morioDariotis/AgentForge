"""Trusted M02 observation checks. Candidate modules only run in a child."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INIT = """
import json, random, sys
from dataclasses import asdict, replace
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
def emit(value):
    print(json.dumps(value, allow_nan=False))
"""
MATCH = """
from qm.domain.models import Lineup, Role, new_world
from qm.domain.match import Rules, Squad, Tactic
from qm.sim.engine import simulate_match
world = new_world(19)
def team(club, roles=None, reverse=False):
    players = tuple(sorted(world.players_by_club(club), key=lambda p:p.id))
    mapping = world.default_lineup(club).mapping if roles is None else dict(zip(
        (p.id for p in players), roles, strict=False))
    if reverse:
        players = tuple(reversed(players))
        mapping = dict(reversed(tuple(mapping.items())))
    return Squad(club, players), Lineup(club, mapping)
def match(seed=17, rules=None, home_roles=None, away_roles=None, reverse=False,
          home='appleby', away='chudley', tactics=(Tactic.BALANCED, Tactic.BALANCED)):
    h, hl = team(home, home_roles, reverse)
    a, al = team(away, away_roles, reverse)
    return simulate_match(h,a,hl,al,*tactics,seed=seed,rules=rules)
def validity():
    return {club: {pid: role.value for pid, role in team(club)[1].mapping.items()}
            for club in ('appleby','chudley')}
"""


def child(code):
    result = subprocess.run(
        [sys.executable, "-IB", "-c", INIT + code, str(ROOT)],
        cwd=ROOT, capture_output=True, timeout=16, check=False,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    if result.returncode or result.stderr:
        detail = result.stderr.decode(errors="replace").strip().splitlines()
        pytest.fail(f"Candidate subprocess exit {result.returncode}: "
                    f"{detail[-1][:400] if detail else 'no stderr'}", pytrace=False)
    return json.loads(result.stdout)


def test_scoring_transitions():
    observed = child("""
from qm.domain.match import SnitchState
from qm.sim.scoring import advance_snitch, multiplier, apply_goal
s = SnitchState()
score = (0,0)
history = []
for catcher, side in [(None,None),('h',0),('a',None),('h',0),(None,None),('a',1),(None,0)]:
    s = advance_snitch(s,catcher)
    before = score
    if side is not None:
        score = apply_goal(score,side,multiplier(s,('h','a')[side]))
    history.append([s.owner,s.streak,s.cooldown,multiplier(s,'h'),multiplier(s,'a'),before,score])
for _ in range(10):
    s = advance_snitch(advance_snitch(s),'a')
emit([history,multiplier(s,'a')])
""")
    assert observed == [[
        [None, 0, 0, 1, 1, [0, 0], [0, 0]],
        ["h", 1, 1, 2, 1, [0, 0], [20, 0]],
        ["h", 1, 0, 2, 1, [20, 0], [20, 0]],
        ["h", 2, 1, 3, 1, [20, 0], [50, 0]],
        ["h", 2, 0, 3, 1, [50, 0], [50, 0]],
        ["a", 1, 1, 1, 2, [50, 0], [50, 20]],
        ["a", 1, 0, 1, 2, [50, 20], [60, 20]],
    ], 12]


def test_rules_validation():
    assert child("""
from qm.domain.match import Rules
ok = []
for args in ((0,10),(3,0),(-1,4),(1,-2),(True,1),(3,1.5)):
    try: Rules(*args)
    except ValueError: ok.append(True)
    else: ok.append(False)
emit([asdict(Rules()),asdict(Rules(2,7)),ok])
""") == [{"periods": 3, "period_length": 10}, {"periods": 2, "period_length": 7}, [True] * 6]


def test_power_and_fatigue():
    ratings, raw, factors = child("""
from qm.domain.models import Lineup, Role, new_world
from qm.domain.match import Squad, Tactic
from qm.sim.power import effective_rating, role_power, tactic_factors
b = new_world(6).players_by_club('appleby')
p = replace(b[0], speed=37,passing=59,finishing=83,keeping=75,beating=66,seeking=92,stamina=51)
q = replace(b[1], speed=100,seeking=100,stamina=100)
readings = [[effective_rating(p,r,t) for r in Role] for t in (1,18,2000)]
lineup = Lineup('appleby',{q.id:Role.SEEKER,p.id:Role.SEEKER})
emit([readings,role_power(Squad('appleby',(q,p)),lineup,1),
      {t.value:tactic_factors(t) for t in Tactic}])
""")
    fresh = [.45 * 83 + .35 * 59 + .20 * 37, .80 * 75 + .20 * 37,
             .80 * 66 + .20 * 37, .75 * 92 + .25 * 37]
    assert ratings[0] == pytest.approx(fresh)
    assert ratings[1] == pytest.approx([v - 17 * .20 * (1 - 51 / 150) for v in fresh])
    assert ratings[2] == [1] * 4
    assert raw == pytest.approx({"chaser": 0, "keeper": 0, "beater": 0, "seeker": (fresh[-1] + 100) / 70})
    assert factors == {
        "balanced": [1, 1, 1, 1], "attack": [1.30, .80, .90, 1], "defence": [.78, 1.40, .90, 1.10],
        "snitch_hunt": [.80, .90, 1.55, .90], "press": [1.08, .90, .90, 1.60],
    }


def assert_match(result, period_ends, roles=None):
    score = dict.fromkeys((result["home_id"], result["away_id"]), 0)
    stats = {team: dict.fromkeys(("shots", "saves", "goals", "catches"), 0) for team in score}
    home, away = score
    buckets = {team: {} for team in score}
    contributions = {team: {} for team in score}
    owner, streak, last_catch = None, 0, -2
    last_tick, last_kind, pending, ended, sides = 0, "", None, [], []
    for event in result["events"]:
        tick, kind, team, player = (event[k] for k in ("tick", "kind", "team_id", "player_id"))
        assert last_tick <= tick <= period_ends[-1] and tick >= 1
        if tick != last_tick:
            assert pending is None
            sides = []
        else:
            assert last_kind != "PERIOD_END"
        factor, delta = 1, 0
        if kind == "PERIOD_END":
            assert team is player is pending is None
            ended.append(tick)
        else:
            key = {"SHOT": "shots", "SAVE": "saves", "GOAL": "goals", "CATCH": "catches"}[kind]
            stats[team][key] += 1
            if player is not None:
                counters = contributions[team].setdefault(player, dict.fromkeys(stats[team], 0))
                counters[key] += 1
                if roles:
                    assert roles[team][player] == {"SHOT": "chaser", "GOAL": "chaser",
                                                   "SAVE": "keeper", "CATCH": "seeker"}[kind]
            else:
                assert kind == "SAVE"
                if roles:
                    assert "keeper" not in roles[team].values()
            if kind == "CATCH":
                assert not sides and pending is None and tick > last_catch + 1
                streak = streak + 1 if team == owner else 1
                owner, last_catch = team, tick
                factor = streak + 1
            elif kind == "SHOT":
                side = (home, away).index(team)
                assert pending is None and (not sides or sides[-1] < side)
                pending = (team, player)
                sides.append(side)
            else:
                assert pending is not None
                if kind == "GOAL":
                    assert pending == (team, player)
                    factor = streak + 1 if team == owner else 1
                    delta = factor * 10
                    score[team] += delta
                    buckets[team][factor] = buckets[team].get(factor, 0) + 1
                else:
                    assert pending[0] != team
                pending = None
        assert (event["points_delta"], event["multiplier"]) == (delta, factor)
        assert (event["home_score"], event["away_score"]) == (score[home], score[away])
        last_tick, last_kind = tick, kind
    assert pending is None and ended == period_ends
    for side, team, opponent in (("home", home, away), ("away", away, home)):
        observed = result[side + "_stats"]
        counts = stats[team]
        assert all(observed[key] == count for key, count in counts.items())
        assert counts["shots"] == counts["goals"] + stats[opponent]["saves"]
        assert observed["total_points"] == result[side + "_score"] == score[team]
        assert observed["goals_by_multiplier"] == [[k, v] for k, v in sorted(buckets[team].items())]
        assert observed["player_contributions"] == [
            [pid, *(values[key] for key in ("shots", "saves", "goals", "catches"))]
            for pid, values in sorted(contributions[team].items())
        ]


def test_engine_seeded_and_immutable():
    outcomes, stable, intact, unchanged_rng, roles = child(MATCH + """
from copy import deepcopy
from pickle import dumps
h,hl=team('appleby')
a,al=team('chudley')
before=deepcopy((h,a,hl,al))
bytes_before=dumps((h,a,hl,al))
rng=random.getstate()
first=simulate_match(h,a,hl,al,Tactic.BALANCED,Tactic.BALANCED,seed=17)
others=[match(seed) for seed in (2,11,45,103)]
emit([[asdict(r) for r in [first,*others]],first==match(17)==match(17,reverse=True),
      (h,a,hl,al)==before and dumps((h,a,hl,al))==bytes_before,random.getstate()==rng,validity()])
""")
    assert stable and intact and unchanged_rng
    assert [row["seed"] for row in outcomes] == [17, 2, 11, 45, 103]
    assert len({json.dumps(row["events"]) for row in outcomes}) == len(outcomes)
    for result in outcomes:
        assert_match(result, [10, 20, 30], roles)


def test_engine_controlled_roles_and_rng():
    game, no_actions, calls, empty_draws, weights, expected = child(MATCH + """
class Stream:
    def __init__(self): self.calls=[]; self.weights=[]
    def random(self):
        self.calls.append('draw')
        return 0
    def choices(self, population, weights=None, *, k=1):
        self.calls.append('weighted')
        assert weights and len(weights)==len(population) and all(w>=0 for w in weights) and sum(weights)>0
        self.weights.append(list(weights))
        return [next(p for p,w in zip(population,weights) if w>0)]
r=Stream()
home_roles=[Role.SEEKER]+[Role.CHASER]*6
away_roles=[Role.CHASER]*7
with patch('qm.sim.engine.Random',return_value=r):
    game=match(rules=Rules(3,1),home_roles=home_roles,away_roles=away_roles)
r0=Stream()
with patch('qm.sim.engine.Random',return_value=r0):
    empty=match(rules=Rules(2,2),home_roles=[Role.KEEPER]*7,away_roles=[Role.BEATER]*7)
def chasers(club, roles):
    squad,lineup=team(club,roles)
    return [.45*p.finishing+.35*p.passing+.20*p.speed for p in squad.players if lineup.mapping.get(p.id)==Role.CHASER]
emit([asdict(game),asdict(empty),r.calls,r0.calls,r.weights,
      [chasers('appleby',home_roles),chasers('chudley',away_roles)]])
""")
    assert_match(game, [1, 2, 3])
    assert_match(no_actions, [2, 4])
    assert empty_draws == []
    assert [(e["tick"], e["team_id"]) for e in game["events"] if e["kind"] == "CATCH"] == [
        (1, "appleby"), (3, "appleby"),
    ]
    assert [e["player_id"] for e in game["events"] if e["kind"] == "SAVE"] == [None] * 6
    assert calls.count("draw") == 14
    for wanted in expected:
        observed = next(row for row in weights if len(row) == len(wanted))
        assert [x / sum(observed) for x in observed] == pytest.approx([x / sum(wanted) for x in wanted])
    assert [e["kind"] for e in no_actions["events"]] == ["PERIOD_END", "PERIOD_END"]


def test_lineup_validation_and_balance():
    rejected, stronger, pressured = child(MATCH + """
h,hl=team('appleby')
a,al=team('chudley')
m=dict(hl.mapping)
first=next(iter(m))
foreign=next(iter(al.mapping))
bad=[Lineup(a.id,m),Lineup(h.id,dict(list(m.items())[1:])),
     Lineup(h.id,{**m,first:'chaser'}),
     Lineup(h.id,{**{p:r for p,r in m.items() if p!=first},foreign:Role.BEATER}),
     Lineup(h.id,{**m,next(p.id for p in h.players if p.id not in m):Role.CHASER})]
rejected=[]
for home,away,home_lineup,away_lineup in [(h,a,b,al) for b in bad]+[(h,h,hl,hl),(h,a,hl,bad[0])]:
    try: simulate_match(home,away,home_lineup,away_lineup,Tactic.BALANCED,Tactic.BALANCED,seed=7)
    except ValueError: rejected.append(True)
    else: rejected.append(False)
hi=Squad(h.id,tuple(replace(p,speed=95,finishing=95,passing=95) for p in h.players))
lo=Squad(h.id,tuple(replace(p,speed=23,finishing=23,passing=23) for p in h.players))
ch=Lineup(h.id,dict.fromkeys(hl.mapping,Role.CHASER))
keepers=Lineup(a.id,dict.fromkeys(al.mapping,Role.KEEPER))
def total(team,tactic):
    return sum(simulate_match(team,a,ch,keepers,tactic,Tactic.BALANCED,seed=s,rules=Rules(2,8))
               .home_stats.shots for s in range(211,415))
emit([rejected,[total(hi,Tactic.BALANCED),total(lo,Tactic.BALANCED)],
      [total(lo,Tactic.ATTACK),total(lo,Tactic.DEFENCE)]])
""")
    assert rejected == [True] * 7
    assert stronger[0] > stronger[1] > 0
    assert pressured[0] > pressured[1] > 0


def test_tick_probability_thresholds():
    limits = [
        .055 * (2 * .90 + 1 * .90),
        .23 * 3 * 1.30 * (1 + .06 * 1) / (1 + .14 * 3.2),
        .10 + .26 * (2 * .90) / (1 + .40 * 3),
        .23 * 2 * 1.08 * (1 + .06 * 3.2) / (1 + .14 * 1),
        .10 + .26 * (1 * .80) / (1 + .40 * 2),
    ]
    cases = child(MATCH + f"thresholds={limits!r}\n" + """
from qm.domain.models import Role as R
h,hl=team('appleby',[R.CHASER]*3+[R.KEEPER,R.BEATER,R.SEEKER,R.SEEKER])
a,al=team('chudley',[R.CHASER]*2+[R.KEEPER]*2+[R.BEATER]*2+[R.SEEKER])
def seventy(team):
    return Squad(team.id,tuple(replace(p,speed=70,passing=70,finishing=70,keeping=70,
        beating=70,seeking=70,stamina=70) for p in team.players))
class Tape:
    def __init__(self,values): self.values=iter(values)
    def random(self): return next(self.values)
    def choices(self,population,weights=None,*,k=1): return [population[0]]
out=[]
for index,limit in enumerate(thresholds):
    pair=[]
    for sign in (-1,1):
        draws=[0.,0.,0.,0.,0.]
        draws[index]=limit+sign*1e-7
        if index==1 and sign==1: draws.pop(2)
        if index==3 and sign==1: draws.pop(4)
        with patch('qm.sim.engine.Random',return_value=Tape(draws)):
            r=simulate_match(seventy(h),seventy(a),hl,al,Tactic.ATTACK,Tactic.PRESS,seed=217,rules=Rules(1,1))
        pair.append([(e.kind.value,e.team_id) for e in r.events])
    out.append(pair)
emit(out)
""")
    assert ["CATCH", "appleby"] in cases[0][0] and ["CATCH", "appleby"] not in cases[0][1]
    assert ["SHOT", "appleby"] in cases[1][0] and ["SHOT", "appleby"] not in cases[1][1]
    assert ["SAVE", "chudley"] in cases[2][0] and ["GOAL", "appleby"] in cases[2][1]
    assert ["SHOT", "chudley"] in cases[3][0] and ["SHOT", "chudley"] not in cases[3][1]
    assert ["SAVE", "appleby"] in cases[4][0] and ["GOAL", "chudley"] in cases[4][1]


def test_tick_probability_caps():
    actual = child(MATCH + """
from qm.domain.models import Role as R
class Tape:
    def __init__(self,values): self.values=iter(values)
    def random(self): return next(self.values)
    def choices(self,population,weights=None,*,k=1): return [population[0]]
def run(home_roles,away_roles,draws,tactic=Tactic.BALANCED):
    h,hl=team('appleby',home_roles)
    a,al=team('chudley',away_roles)
    with patch('qm.sim.engine.Random',return_value=Tape(draws)):
        r=simulate_match(h,a,hl,al,tactic,Tactic.BALANCED,seed=6,rules=Rules(1,1))
    return [e.kind.value for e in r.events]
emit([
    run([R.SEEKER]*7,[R.SEEKER]*7,[.329999]),
    run([R.SEEKER]*7,[R.SEEKER]*7,[.330001]),
    run([R.CHASER]*7,[R.KEEPER]*7,[.919999,.99],Tactic.ATTACK),
    run([R.CHASER]*7,[R.KEEPER]*7,[.920001],Tactic.ATTACK),
    run([R.CHASER]+[R.BEATER]*6,[R.KEEPER]*7,[0,.849999]),
    run([R.CHASER]+[R.BEATER]*6,[R.KEEPER]*7,[0,.850001]),
])
""")
    assert actual == [["CATCH", "PERIOD_END"], ["PERIOD_END"], ["SHOT", "GOAL", "PERIOD_END"], ["PERIOD_END"],
                      ["SHOT", "SAVE", "PERIOD_END"], ["SHOT", "GOAL", "PERIOD_END"]]


def test_replay_and_playoff():
    observed = child(MATCH + """
from qm.sim.replay import replay, playoff_winner
from qm.domain.match import MatchEvent, EventKind
r=match(18)
actual=replay(r.events,r.home_id,r.away_id)
expected=[(e.home_score,e.away_score) for e in r.events]
shot=next(i for i,e in enumerate(r.events) if e.kind==EventKind.SHOT)
catch=MatchEvent(1,EventKind.CATCH,r.home_id,'home-seeker',0,2,0,0)
bad=[(replace(r.events[0],home_score=33),*r.events[1:]),
     (*r.events[:shot],replace(r.events[shot],team_id='foreign'),*r.events[shot+1:]),
     (*r.events[:shot],replace(r.events[shot],player_id=None),*r.events[shot+1:]),
     r.events[:shot]+r.events[shot+1:],r.events[:shot+1],
     (catch,replace(catch,tick=2,multiplier=3)),(replace(catch,points_delta=1),)]
rejected=[]
for events in bad:
    try: replay(events,r.home_id,r.away_id)
    except ValueError: rejected.append(True)
    else: rejected.append(False)
t=replace(r,home_score=40,away_score=40)
goals=replace(t,home_stats=replace(t.home_stats,goals=3,saves=0),
               away_stats=replace(t.away_stats,goals=2,saves=9))
saves=replace(goals,home_stats=replace(goals.home_stats,goals=2))
coin=replace(saves,home_stats=replace(saves.home_stats,saves=9))
emit([list(actual)==expected,rejected,
      [playoff_winner(x,seed=10) for x in (r,goals,saves)],
      [playoff_winner(coin,seed=s) for s in range(12)],
      [random.Random(s).choice((t.home_id,t.away_id)) for s in range(12)],
      r.home_id if r.home_score>r.away_score else r.away_id if r.home_score<r.away_score else None,
      [coin.home_score,coin.away_score]])
""")
    assert observed[0] and observed[1] == [True] * 7
    assert observed[2][1:] == ["appleby", "chudley"]
    assert observed[3] == observed[4] and set(observed[3]) == {"appleby", "chudley"}
    if observed[5] is not None:
        assert observed[2][0] == observed[5]
    assert observed[6] == [40, 40]


def test_match_cli():
    specs = [("appleby", "chudley", 42), ("chudley", "appleby", 6), ("kenmare", "wigtown", 93)]
    games = child(MATCH + f"""
results=[]
for h,a,seed in {specs!r}:
    world=new_world(seed)
    results.append(asdict(match(seed,home=h,away=a)))
emit(results)
""")
    launcher = [sys.executable, "-IB", "-c",
                "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module('qm',run_name='__main__')",
                str(ROOT), "match"]
    for (home, away, seed), game in zip(specs, games, strict=True):
        args = ["--home", home, "--away", away, "--seed", str(seed)]
        observed = subprocess.run(launcher + args, cwd=ROOT, capture_output=True, text=True, timeout=6, check=False)
        counts = " ".join(f"{kind}={sum(e['kind'] == kind for e in game['events'])}"
                          for kind in ("SHOT", "SAVE", "GOAL", "CATCH", "PERIOD_END"))
        assert observed.returncode == 0 and not observed.stderr, observed.stderr[-1000:]
        assert observed.stdout.splitlines() == [
            f"Score: {home} {game['home_score']} - {game['away_score']} {away}", f"Events: {counts}",
        ]
    for args in (["--home", "missing", "--away", "chudley", "--seed", "5"],
                 ["--home", "appleby", "--away", "appleby", "--seed", "5"],
                 ["--home", "appleby", "--away", "chudley", "--seed", "bad"]):
        bad = subprocess.run(launcher + args, cwd=ROOT, capture_output=True, text=True, timeout=6, check=False)
        assert bad.returncode != 0 and "error:" in bad.stderr and "Traceback" not in bad.stderr and not bad.stdout


def test_changed_python_compiles():
    paths = ("qm/domain/match.py", "qm/sim/scoring.py", "qm/sim/power.py",
             "qm/sim/engine.py", "qm/sim/replay.py", "qm/__main__.py")
    for path in paths:
        compile((ROOT / path).read_bytes(), path, "exec")
