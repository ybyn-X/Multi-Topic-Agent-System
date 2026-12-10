"""Exercise static topic topology serialization and GET /topics/{topic}/graph."""
import asyncio
import json
import shutil

from aiohttp.test_utils import TestClient, TestServer

from agent_factory import AgentFactory
from task_service.__main__ import RUNTIME, application
from task_service.topology import describe_topic_graph
from tests.test_deployment import write_agent_and_topic
from workflow_runtime import EdgeSpec, InputBinding, NodeSpec, RouteDecision, WorkflowDefinition


AUTH = {'Authorization': 'Bearer local-topology-token'}


def _multi_node_definition(topic='order-flow'):
    triage = NodeSpec(
        'triage', 'shipping',
        input_adapter=lambda inputs: {'messages': [('user', inputs['text'])]},
        output_adapter=lambda state: {'route': 'express', 'summary': state['messages'][-1].content},
        input_bindings=(InputBinding('text', 'text'), InputBinding('priority', 'priority')),
        output_fields=('route', 'summary'),
    )
    fulfill = NodeSpec(
        'fulfill', 'general',
        input_adapter=lambda inputs: {'messages': [('user', inputs['summary'])]},
        output_adapter=lambda state: {'answer': state['messages'][-1].content},
        input_bindings=(InputBinding('summary', 'summary', source_node='triage'),),
        output_fields=('answer',),
        merge_rules={'summary': lambda values: values[0]},
    )
    audit = NodeSpec(
        'audit', 'shipping',
        input_adapter=lambda inputs: {'messages': [('user', inputs['answer'])]},
        output_adapter=lambda state: {'ok': True},
        input_bindings=(InputBinding('answer', 'answer', source_node='fulfill'),),
        output_fields=('ok',),
    )
    edges = (
        EdgeSpec('triage', 'fulfill', condition=lambda out: RouteDecision(True, 'express')),
        EdgeSpec('fulfill', 'audit'),
    )
    return WorkflowDefinition(
        topic,
        {'text': str, 'priority': int},
        (triage, fulfill, audit),
        lambda outputs: outputs['audit'],
        requires_workspace=True,
        edges=edges,
    )


def test_describe_topic_graph_serializes_multi_node_dag_without_secrets_or_callables(tmp_path):
    config = tmp_path / 'config'
    write_agent_and_topic(config, 'shipping', version='v1')
    write_agent_and_topic(config, 'general', version='v1')
    # Add an extra model kwarg that resembles a credential and verify it never leaks.
    shipping_cfg = config / 'agents' / 'shipping' / 'config.toml'
    shipping_cfg.write_text(
        shipping_cfg.read_text(encoding='utf-8')
        + 'api_key = "sk-should-never-leak"\n',
        encoding='utf-8',
    )
    definition = _multi_node_definition()
    factory = AgentFactory(config_dir=config)

    graph = describe_topic_graph(definition, revision=3, factory=factory)
    encoded = json.dumps(graph)
    assert set(graph.keys()) == {'topic', 'revision', 'requires_workspace', 'input_fields', 'nodes', 'edges'}
    assert graph['topic'] == 'order-flow'
    assert graph['revision'] == 3
    assert graph['requires_workspace'] is True
    assert graph['input_fields'] == {'text': 'str', 'priority': 'int'}

    assert [node['node_key'] for node in graph['nodes']] == ['triage', 'fulfill', 'audit']
    for node in graph['nodes']:
        assert set(node.keys()) == {'node_key', 'agent_name', 'agent_summary', 'input_bindings', 'output_fields'}
        assert set(node['agent_summary'].keys()) == {'model_ref', 'tools', 'deferred_tools', 'middleware', 'skills'}
    assert graph['nodes'][0]['agent_name'] == 'shipping'
    assert graph['nodes'][0]['agent_summary']['skills'] == ['shipping']
    assert graph['nodes'][0]['input_bindings'] == [
        {'name': 'text', 'field': 'text', 'source_node': None},
        {'name': 'priority', 'field': 'priority', 'source_node': None},
    ]
    assert graph['nodes'][0]['output_fields'] == ['route', 'summary']
    assert graph['nodes'][1]['input_bindings'] == [
        {'name': 'summary', 'field': 'summary', 'source_node': 'triage'},
    ]
    assert graph['edges'] == [
        {'source': 'triage', 'target': 'fulfill', 'conditional': True},
        {'source': 'fulfill', 'target': 'audit', 'conditional': False},
    ]

    for forbidden in ('private-metadata', 'sk-should-never-leak', 'shipping-prompt-v1', 'general-prompt-v1',
                      'input_adapter', 'output_adapter', 'merge_rules', 'final_output', 'evaluator'):
        assert forbidden not in encoded


def test_http_topic_graph_auth_errors_reload_and_multi_node(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    write_agent_and_topic(config, 'shipping', version='v1')
    write_agent_and_topic(config, 'general', version='v1')
    settings = tmp_path / 'service.toml'
    settings.write_text('default_topic="shipping"\nconfig_dir="config"\nstate_dir="state"\n', encoding='utf-8')
    monkeypatch.setenv('TASK_API_TOKEN', 'local-topology-token')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-env-secret-value')

    async def scenario():
        app, _ = application(settings)
        async with TestClient(TestServer(app)) as client:
            # 401 without Bearer token
            assert (await client.get('/topics/shipping/graph')).status == 401

            # 404 for unknown topic
            missing = await client.get('/topics/missing/graph', headers=AUTH)
            assert missing.status == 404
            assert await missing.json() == {'error': 'UNKNOWN_TOPIC'}

            # 400 for unexpected or duplicate query parameters
            for path in ('/topics/shipping/graph?extra=1', '/topics/missing/graph?limit=10',
                         '/topics/shipping/graph?a=1&a=2'):
                bad = await client.get(path, headers=AUTH)
                assert bad.status == 400, path
                assert await bad.json() == {'error': 'INVALID_PAGE'}

            # 200 for registered topic
            resp = await client.get('/topics/shipping/graph', headers=AUTH)
            assert resp.status == 200
            body = await resp.json()
            assert set(body.keys()) == {'topic', 'snapshot_id', 'revision', 'requires_workspace', 'input_fields', 'nodes', 'edges'}
            assert body['topic'] == 'shipping'
            assert body['revision'] == 1
            assert body['requires_workspace'] is False
            assert body['input_fields'] == {'text': 'str', 'history': 'list'}
            assert body['edges'] == []
            assert len(body['nodes']) == 1
            node = body['nodes'][0]
            assert node['node_key'] == 'reply'
            assert node['agent_name'] == 'shipping'
            assert node['input_bindings'] == [
                {'name': 'text', 'field': 'text', 'source_node': None},
                {'name': 'history', 'field': 'history', 'source_node': None},
            ]
            assert node['output_fields'] == ['answer']
            assert set(node['agent_summary'].keys()) == {
                'model_ref', 'tools', 'deferred_tools', 'middleware', 'skills',
            }
            assert node['agent_summary']['skills'] == ['shipping']

            encoded = json.dumps(body)
            for secret in ('private-metadata', 'shipping-prompt-v1', 'local-topology-token', 'sk-env-secret-value'):
                assert secret not in encoded

            # Reload: add new agent, update shipping skill, remove general
            write_agent_and_topic(config, 'billing', version='v2')
            extra_skill = tmp_path / 'skills' / 'extra' / 'SKILL.md'
            extra_skill.parent.mkdir(parents=True, exist_ok=True)
            extra_skill.write_text('# extra skill', encoding='utf-8')
            shipping_cfg = config / 'agents' / 'shipping' / 'config.toml'
            shipping_cfg.write_text(
                shipping_cfg.read_text(encoding='utf-8').replace(
                    'skills = ["../../../skills/shipping/SKILL.md"]',
                    'skills = ["../../../skills/shipping/SKILL.md", "../../../skills/extra/SKILL.md"]',
                ),
                encoding='utf-8',
            )
            shutil.rmtree(config / 'agents' / 'general')
            (config / 'topics/general.toml').unlink()

            reload_resp = await client.post('/admin/reload', headers=AUTH)
            assert reload_resp.status == 200
            assert (await reload_resp.json())['revision'] == 2

            updated = await (await client.get('/topics/shipping/graph', headers=AUTH)).json()
            assert updated['revision'] == 2
            assert updated['snapshot_id'] != body['snapshot_id']
            assert updated['nodes'][0]['agent_summary']['skills'] == ['shipping', 'extra']

            billing = await (await client.get('/topics/billing/graph', headers=AUTH)).json()
            assert billing['topic'] == 'billing' and billing['revision'] == 2
            assert billing['nodes'][0]['agent_summary']['skills'] == ['billing']
            assert 'billing-prompt-v2' not in json.dumps(billing)
            assert 'private-metadata' not in json.dumps(billing)

            removed = await client.get('/topics/general/graph', headers=AUTH)
            assert removed.status == 404 and await removed.json() == {'error': 'UNKNOWN_TOPIC'}

            # Multi-node workflow registered on runtime is also served faithfully
            app[RUNTIME].sync_topics(
                [_multi_node_definition('order-flow').__class__(
                    'order-flow',
                    {'text': str, 'priority': int},
                    (
                        NodeSpec(
                            'triage', 'shipping',
                            input_adapter=lambda inputs: {'messages': [('user', inputs['text'])]},
                            output_adapter=lambda state: {'summary': state['messages'][-1].content},
                            input_bindings=(InputBinding('text', 'text'),),
                            output_fields=('summary',),
                        ),
                        NodeSpec(
                            'settle', 'billing',
                            input_adapter=lambda inputs: {'messages': [('user', inputs['summary'])]},
                            output_adapter=lambda state: {'answer': state['messages'][-1].content},
                            input_bindings=(InputBinding('summary', 'summary', source_node='triage'),),
                            output_fields=('answer',),
                        ),
                    ),
                    lambda outputs: outputs['settle'],
                    requires_workspace=True,
                    edges=(EdgeSpec('triage', 'settle', condition=lambda out: RouteDecision(True, 'ok')),),
                )],
                config_dir=config,
            )
            multi = await (await client.get('/topics/order-flow/graph', headers=AUTH)).json()
            assert multi['topic'] == 'order-flow'
            assert multi['requires_workspace'] is True
            assert [n['node_key'] for n in multi['nodes']] == ['triage', 'settle']
            assert multi['edges'] == [{'source': 'triage', 'target': 'settle', 'conditional': True}]

    asyncio.run(scenario())
