"""Every artifact a workflow saves is recorded as a node of its derivation graph."""

from src import constants, derivation_graph
from src.contracts import WorkflowDefinition
from src.workflows import WorkflowEngine, WorkflowStore
from src.workflows.runtime import production_handlers
from tests.test_artifact_cutover import world, own_database  # noqa: F401

GRAPH = 'workflow-report.save'


def flow():
    return WorkflowDefinition.parse({'id': 'report.save', 'version': '1.2.0', 'title': 'Save report',
        'nodes': [{'id': 'report', 'type': 'artifact_store',
                   'config': {'filename': 'report.md', 'content_from': 'inputs.report'}}]})


def run(text):
    store = WorkflowStore()
    run_id = store.create_run(flow(), owner='alice', inputs={'report': text})['run_id']
    assert WorkflowEngine(production_handlers(), store).advance(run_id)['status'] == 'completed'
    return run_id, store.node_runs(run_id)['report'].result


def test_saved_artifact_becomes_an_intact_node(world, tmp_path, monkeypatch):
    monkeypatch.setattr(constants, 'DATA_DIR', str(tmp_path / 'data'))
    run_id, result = run('# First report')
    assert result['derivation'] == {'graph': GRAPH, 'node': 'report', 'recorded': True, 'status': 'done'}
    node = derivation_graph.get_graph('alice', GRAPH)['nodes']['report']
    assert node['op'] == {'kind': 'workflow', 'name': 'report.save', 'version': '1.2.0'}
    assert node['provenance'] == {'run_id': run_id, 'workflow_node': 'report'}
    assert node['state']['status'] == 'done'
    assert [o['artifact_id'] for o in node['state']['outputs']] == result['artifact_ids']
    assert derivation_graph.plan('alice', GRAPH, 'report')['stale'] == []


def test_a_new_run_replaces_the_record(world, tmp_path, monkeypatch):
    monkeypatch.setattr(constants, 'DATA_DIR', str(tmp_path / 'data'))
    _, first = run('# First report')
    _, second = run('# Second report')
    node = derivation_graph.get_graph('alice', GRAPH)['nodes']['report']
    assert [o['artifact_id'] for o in node['state']['outputs']] == second['artifact_ids'] != first['artifact_ids']
    assert node['state']['runs'] == 2
    assert derivation_graph.plan('alice', GRAPH, 'report')['stale'] == []
    assert node['params']['content_sha256'] != derivation_graph.value_hash('')


def test_recording_failure_keeps_the_saved_artifact(world, tmp_path, monkeypatch):
    monkeypatch.setattr(constants, 'DATA_DIR', str(tmp_path / 'data'))

    def broken(*args, **kwargs):
        raise derivation_graph.DerivationError('derivations.too_big', 'full')

    monkeypatch.setattr(derivation_graph, 'record_observed', broken)
    _, result = run('# Report')
    assert result['stored'] is True and result['artifact_ids']
    assert result['derivation']['recorded'] is False and 'full' in result['derivation']['error']

def test_the_local_owner_and_the_signed_out_route_share_one_bucket(tmp_path, monkeypatch):
    from src.owner_identity import DEFAULT_LOCAL_OWNER

    monkeypatch.setattr(constants, 'DATA_DIR', str(tmp_path / 'data'))
    derivation_graph.define_node(DEFAULT_LOCAL_OWNER, 'g', 'n', op={'name': 'x'})
    assert [g['id'] for g in derivation_graph.list_graphs('')] == ['g']
    assert derivation_graph.list_graphs('alice') == []
