import copy
from pathlib import Path

import pytest

from agentforge.cli import main, project_plan
from agentforge.plan import PlanError, load_plan, validate_plan

ROOT = Path(__file__).resolve().parents[1]


def plan():
    return load_plan(ROOT / '.agentforge/plan.json')


def test_order():
    data = plan()
    order = validate_plan(data)
    assert len(order) == len(data['tasks'])
    for task in data['tasks']:
        assert all(order.index(d) < order.index(task['id']) for d in task['depends_on'])


def test_validation_order_is_deterministic_without_mutating_the_plan():
    data = plan()
    expected = validate_plan(data)
    reordered = copy.deepcopy(data)
    reordered["tasks"].reverse()
    original = copy.deepcopy(reordered)

    assert validate_plan(reordered) == expected
    assert reordered == original


@pytest.mark.parametrize('kind', ['duplicate', 'cycle', 'missing', 'empty_scope', 'unknown_ms'])
def test_invalid(kind):
    data = copy.deepcopy(plan())
    t = data['tasks'][0]
    if kind == 'duplicate': data['tasks'].append(t)
    elif kind == 'cycle': t['depends_on'] = [t['id']]
    elif kind == 'missing': t['depends_on'] = ['nonexistent']
    elif kind == 'empty_scope': t['scope'] = []
    else: t['milestone'] = 'unknown'
    with pytest.raises(PlanError): validate_plan(data)


def test_cli(capsys):
    assert main(['--repo', str(ROOT), 'validate']) == 0
    assert 'no acceptance implied' in capsys.readouterr().out
    assert main(['--repo', str(ROOT), 'plan']) == 0
    assert 'PLANNED' in capsys.readouterr().out


def test_escape(tmp_path):
    (tmp_path / '.agentforge').mkdir()
    (tmp_path / '.agentforge/project.toml').write_text('schema_version=1\nplan="../outside.json"')
    outside = tmp_path.parent / 'outside.json'
    outside.write_text('{}')
    try:
        with pytest.raises(ValueError): project_plan(tmp_path)
    finally: outside.unlink()
