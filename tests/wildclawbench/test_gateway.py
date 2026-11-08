"""Routing tests prove model aliases and image/audio requests remain local."""

import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from scripts.wildclawbench import gateway
import httpx
import pytest
from fastapi.testclient import TestClient
from scripts.wildclawbench.protocol import load_config


class LocalBackend:
    calls = []

    def __init__(self, *args, **kwargs):
        self.asserted_trust_env = kwargs.get("trust_env")

    def build_request(self, method, url, **kwargs):
        return httpx.Request(method, url, **kwargs)

    async def send(self, request, **kwargs):
        self.calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async def aclose(self):
        pass


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.config = {**load_config(), "runtime_dir": self.directory.name}
        self.app = gateway.create_app(self.config)
        LocalBackend.calls = []

    def tearDown(self):
        self.directory.cleanup()

    def request(self, endpoint, body):
        with TestClient(self.app) as client, patch.object(gateway.httpx, "AsyncClient", LocalBackend):
            response = client.post("/runs/test-run/v1/" + endpoint, json=body)
        self.assertEqual(response.status_code, 200)
        return LocalBackend.calls[-1]

    def test_remote_alias_resolves_local_with_frozen_sampling(self):
        request = self.request(
            "chat/completions",
            {
                "model": "openai/gpt-5.4",
                "temperature": 0.7,
                "messages": [{"role": "user", "content": "task"}],
                "max_tokens": 100000,
            },
        )
        self.assertEqual(request.url.host, "127.0.0.1")
        self.assertEqual(request.url.port, 18181)
        body = json.loads(request.content)
        self.assertEqual(body["model"], "qwen3.8-27b")
        self.assertEqual(body["temperature"], 1)
        self.assertEqual(body["seed"], 42)
        self.assertEqual(body["max_tokens"], 16384)
        evidence = list((Path(self.directory.name) / "api-evidence/test-run").glob("*/record.json"))
        self.assertEqual(len(evidence), 1)
        self.assertEqual(json.loads(evidence[0].read_text())["status"], "completed")

    def test_comparison_evolver_and_task_have_independent_output_limits(self):
        self.config.update(comparison_protocol="trajectory-rewrite-comparison-v1",
                           max_tokens=8192, llm_max_tokens=16384,
                           reasoning_effort="high", backend_reasoning_effort="xhigh")
        app = gateway.create_app(self.config)
        body = {"model": self.config["model_id"], "messages": [{"role": "user", "content": "task"}]}
        with TestClient(app) as client, patch.object(gateway.httpx, "AsyncClient", LocalBackend):
            response = client.post("/runs/night-comparison/v1/chat/completions", json=body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads(LocalBackend.calls[-1].content)["max_tokens"], 16384)
            self.assertEqual(json.loads(LocalBackend.calls[-1].content)["chat_template_kwargs"]["reasoning_effort"], "xhigh")
            response = client.post("/runs/day-comparison/v1/chat/completions", json=body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(json.loads(LocalBackend.calls[-1].content)["max_tokens"], 8192)

    def test_audio_input_uses_audio_service(self):
        request = self.request(
            "chat/completions",
            {
                "model": "openai/gpt-4o-mini-audio-preview",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_audio",
                                "input_audio": {
                                    "data": "UklGRiYAAABXQVZFZm10IBAAAAABAAEAgD4AAAB9AAACABAAZGF0YQIAAAABAA==",
                                    "format": "wav",
                                },
                            }
                        ],
                    }
                ],
            },
        )
        self.assertEqual(request.url.port, 18183)
        self.assertEqual(json.loads(request.content)["model"], "local-audio")

    def test_legacy_judge_limit_does_not_consume_thinking_answer_budget(self):
        request = self.request(
            "chat/completions", {"model": "openai/gpt-5.4", "messages": [], "max_completion_tokens": 512}
        )
        body = json.loads(request.content)
        self.assertEqual(body["max_tokens"], 16384)
        self.assertNotIn("max_completion_tokens", body)

    def test_tool_schema_type_is_not_audio_and_preserves_incoming_request(self):
        body = {
            "model": "qwen3.8-27b",
            "messages": [{"role": "user", "content": "Use the tool"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "probe",
                        "parameters": {"type": "object", "properties": {"type": {"type": "string"}}},
                    },
                }
            ],
        }
        request = self.request("chat/completions", body)
        self.assertEqual(request.url.port, 18181)
        incoming = next((Path(self.directory.name) / "api-evidence/test-run").glob("*/incoming.json"))
        self.assertEqual(json.loads(incoming.read_text()), body)

    def test_invalid_body_is_recorded(self):
        with TestClient(self.app) as client:
            response = client.post("/runs/test-run/v1/chat/completions", json=["invalid"])
        self.assertEqual(response.status_code, 400)
        record = next((Path(self.directory.name) / "api-evidence/test-run").glob("*/record.json"))
        self.assertEqual(json.loads(record.read_text())["status"], "error")

    def test_stream_usage_is_requested(self):
        # Failure is sufficient to inspect the exact upstream request without a fake stream.
        class RejectedBackend(LocalBackend):
            async def send(self, request, **kwargs):
                self.calls.append(request)
                return httpx.Response(400, json={"error": "test rejection"})

        with TestClient(self.app) as client, patch.object(gateway.httpx, "AsyncClient", RejectedBackend):
            response = client.post(
                "/runs/test-run/v1/chat/completions", json={"model": "qwen3.8-27b", "messages": [], "stream": True}
            )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(json.loads(LocalBackend.calls[-1].content)["stream_options"]["include_usage"])

    def test_image_output_avoids_nested_loopback_urls(self):
        request = self.request("images/generations", {"model": "any", "prompt": "real generated picture"})
        self.assertEqual(request.url.port, 18184)
        self.assertEqual(json.loads(request.content)["response_format"], "b64_json")

    def test_remote_endpoints_rejected_by_config(self):
        original = Path(self.directory.name) / "config.json"
        invalid = dict(self.config, model_base_url="https://api.openai.com/v1")
        original.write_text(json.dumps(invalid))
        with self.assertRaises(ValueError):
            load_config(original)


if __name__ == "__main__":
    unittest.main()


def test_text_only_interfaces_probe_only_main_and_reject_media(tmp_path):
    config = {**load_config(), 'runtime_dir': str(tmp_path / 'runtime'), 'required_interfaces': ['text', 'tools'],
              'gateway_log_dir': str(tmp_path / 'outputs')}
    gateway.create_app(config)
    assert (tmp_path / 'outputs/router-config.json').is_file()
    assert not (tmp_path / 'runtime/api-evidence').exists()
    app = gateway.create_app(config)
    seen = []
    async def get(self, url, **kwargs):
        seen.append(url)
        return httpx.Response(200, json={'data': [{'id': config['model_id']}]})
    with TestClient(app) as client, patch.object(httpx.AsyncClient, 'get', get):
        health = client.get('/healthz').json()
        assert health['ready'] and set(health['roles']) == {'main'}
        assert len(seen) == 1 and '18181' in seen[0]
        response = client.post('/v1/images/generations', json={'prompt': 'unused'})
        assert response.status_code == 503
        assert response.json()['error']['code'] == 'interface_not_enabled'


def test_gateway_health_binding_is_checked_before_agent_start(tmp_path):
    from scripts.wildclawbench import run
    config = {**load_config(), 'runtime_dir': str(tmp_path), 'required_interfaces': ['text', 'tools'],
              'protocol_hash': 'frozen-media', 'alignment': {'version': 'native-night-atomic-v1'}}
    app = gateway.create_app(config)
    async def get(self, url, **kwargs):
        return httpx.Response(200, json={'data': [{'id': config['model_id']}]})
    with TestClient(app) as client, patch.object(httpx.AsyncClient, 'get', get):
        health = client.get('/healthz')
        assert health.json()['protocol_hash'] == config['protocol_hash']
        with patch.object(run.httpx, 'get', return_value=health):
            run.check_services(config)
            with pytest.raises(RuntimeError, match='Gateway protocol differs'):
                run.check_services({**config, 'protocol_hash': 'different-run'})
        missing = httpx.Response(200, json={'ready': True}, request=httpx.Request('GET', 'http://local/healthz'))
        with patch.object(run.httpx, 'get', return_value=missing):
            with pytest.raises(RuntimeError, match='Gateway protocol differs'):
                run.check_services(config)
            run.check_services({**config, 'protocol_hash': None})


@pytest.mark.parametrize('image_count', [0, 10])
def test_interface_check_uses_auto_tools_and_roundtrip_without_media(tmp_path, image_count):
    from scripts.wildclawbench import interface_checks
    config = {**load_config(), 'runtime_dir': str(tmp_path), 'protocol_hash': 'probe',
              'required_interfaces': ['text', 'tools'], 'interface_request_timeout_seconds': 4}
    if image_count:
        config.update(required_interfaces=['text', 'tools', 'vision'], interface_vision_image_count=image_count)
    requests = []
    def post(self, url, **kwargs):
        body = kwargs['json']; requests.append(body)
        assert body['chat_template_kwargs']['enable_thinking'] is False
        if len(requests) == 1:
            message = {'content': 'LOCAL_READY'}
        elif len(requests) == 2:
            assert body['tool_choice'] == 'auto'
            message = {'content': None, 'tool_calls': [{'id': 'tool-1', 'type': 'function',
                       'function': {'name': 'local_probe', 'arguments': '{"text":"LOCAL_READY"}'}}]}
        elif len(requests) == 3:
            assert body['messages'][-1]['tool_call_id'] == 'tool-1'
            message = {'content': 'TOOL_ROUNDTRIP_OK'}
        else:
            content = body['messages'][0]['content']
            assert len([part for part in content if part['type'] == 'image_url']) == image_count
            message = {'content': 'red'}
        return httpx.Response(200, json={'choices': [{'message': message}]}, request=httpx.Request('POST', url))
    with patch.object(httpx.Client, 'post', post):
        result = interface_checks.verify_interfaces(config, tmp_path / 'interfaces')
    assert result['passed'] and len(requests) == (4 if image_count else 3)
    assert set(result['checks']) == {'text', 'tools', 'tools-roundtrip'} | ({'vision'} if image_count else set())


def test_local_budget_blocks_before_upstream_and_survives_router_restart(tmp_path):
    config = {**load_config(), 'runtime_dir': str(tmp_path),
              'required_interfaces': ['text', 'tools'],
              'local_request_budget': {'path': str(tmp_path / 'budget.json'), 'max_requests': 1,
                                       'max_tokens': 131072}}
    LocalBackend.calls = []
    async def counted(*args, **kwargs):
        return {'remaining_tokens': 1}
    for expected in (200, 429):
        with TestClient(gateway.create_app(config)) as client, patch.object(gateway.httpx, 'AsyncClient', LocalBackend), \
             patch.object(gateway, 'main_context_budget', side_effect=counted):
            result = client.post('/runs/budget-check/v1/chat/completions', json={'messages': []})
            assert result.status_code == expected
    assert len(LocalBackend.calls) == 1
    assert json.loads((tmp_path / 'budget.json').read_text())['requests'] == 1


@contextmanager
def _tcp_servers():
    """Run isolated real HTTP servers and always join their threads."""
    import socket
    import threading
    import time
    import uvicorn
    servers, threads, sockets = [], [], []
    def start(app):
        sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen(128)
        sockets.append(sock)
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off', ws='none'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        servers.append(server); threads.append(thread); thread.start()
        limit = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < limit:
            time.sleep(.01)
        assert server.started
        return 'http://127.0.0.1:' + str(sock.getsockname()[1])
    try:
        yield start
    finally:
        for server in servers:
            server.should_exit = True
        for thread in threads:
            thread.join(timeout=5)
            assert not thread.is_alive()
        for sock in sockets:
            sock.close()


def test_real_http_gateway_budget_and_tool_contract(tmp_path):
    """Real TCP proxy and tokenizer; no model inference or shared services."""
    from fastapi import FastAPI

    upstream = FastAPI()
    inferred, tokenized = [], []
    @upstream.post('/tokenize')
    async def tokenize(body: dict):
        tokenized.append(body)
        count = 200000 if body.get('messages', [{}])[0].get('content') == 'oversized' else 20
        return {'count': count, 'max_model_len': 131072}
    @upstream.post('/v1/chat/completions')
    async def chat(body: dict):
        inferred.append(body)
        return {'choices': [{'message': {'content': None, 'tool_calls': [
            {'id': 'call-live', 'type': 'function', 'function': {'name': 'echo', 'arguments': '{"value":"ready"}'}}
        ]}}]}

    with _tcp_servers() as start:
        backend = start(upstream)
        cfg = {**load_config(), 'runtime_dir': str(tmp_path), 'required_interfaces': ['text', 'tools'],
               'model_base_url': backend + '/v1', 'agent_tokenizer_url': backend + '/tokenize',
               'local_request_budget': {'path': str(tmp_path / 'budget.json'), 'max_requests': 1, 'max_tokens': 131072}}
        endpoint = start(gateway.create_app(cfg))
        body = {'messages': [{'role': 'user', 'content': 'Use echo.'}], 'tool_choice': 'auto',
                'tools': [{'type': 'function', 'function': {'name': 'echo', 'parameters': {'type': 'object'}}}]}
        with httpx.Client(base_url=endpoint, timeout=5, trust_env=False) as client:
            for key in ('n', 'best_of'):
                assert client.post('/v1/chat/completions', json={**body, key: 2}).status_code == 400
            assert client.post('/v1/completions', json={'prompt': 'unsupported'}).status_code == 400
            assert not tokenized and not inferred
            large = client.post('/v1/chat/completions', json={**body, 'messages': [{'role': 'user', 'content': 'oversized'}]})
            assert large.status_code == 400 and not inferred
            assert not (tmp_path / 'budget.json').exists()
            first = client.post('/v1/chat/completions', json=body)
            assert first.status_code == 200 and first.json()['choices'][0]['message']['tool_calls'][0]['id'] == 'call-live'
            assert len(inferred) == 1 and len(tokenized) == 2
            assert inferred[0]['tool_choice'] == 'auto' and inferred[0]['tools'] == body['tools']
            blocked = client.post('/v1/chat/completions', json=body)
            assert blocked.status_code == 429 and blocked.json()['error']['code'] == 'local_budget_exhausted'
            assert client.post('/v1/images/generations', json={'prompt': 'disabled'}).status_code == 503
            assert client.post('/v1/audio/speech', json={'input': 'disabled'}).status_code == 503
            assert len(inferred) == 1
        assert json.loads((tmp_path / 'budget.json').read_text())['requests'] == 1


@pytest.mark.parametrize('judge_temperature', [None, 0])
def test_real_http_local_judge_policy_is_separate_frozen_and_budgeted(tmp_path, judge_temperature):
    from fastapi import FastAPI
    from scripts.injection.cohort_aligned_api import BoundAgentRoutes

    upstream = FastAPI()
    requests, tokenized = [], []
    @upstream.post('/tokenize')
    async def tokenize(body: dict):
        tokenized.append(body)
        return {'count': 20, 'max_model_len': 131072}
    @upstream.post('/v1/chat/completions')
    async def chat(body: dict):
        requests.append(body)
        return {'choices': [{'finish_reason': 'stop', 'message': {'content': '{"score": 1}'}}]}

    with _tcp_servers() as start:
        backend = start(upstream)
        config = {**load_config(), 'runtime_dir': str(tmp_path), 'required_interfaces': ['text', 'tools'],
                  'protocol_hash': 'test-judge-protocol',
                  'model_base_url': backend + '/v1', 'agent_tokenizer_url': backend + '/tokenize',
                  'enable_thinking': True, 'max_tokens': 4096, 'interface_max_tokens': 128,
                  'local_judge_enable_thinking': False, 'local_judge_max_tokens': 2048,
                  'local_request_budget': {'path': str(tmp_path / 'budget.json'),
                                           'max_requests': 3, 'max_tokens': 3 * 131072}}
        if judge_temperature is not None:
            config['local_judge_temperature'] = judge_temperature
        endpoint = start(gateway.create_app(config))
        service = tmp_path / 'cohort-service'
        service.mkdir()
        native_calls = []
        async def native(scope, receive, send):
            native_calls.append(scope)
            raise AssertionError('Grader requests must not enter the native Agent recorder')
        bridge = BoundAgentRoutes(native, config, {'run_id': 'interface-checks', 'execution_id': 'exec1',
                                  'bank_sha256': 'bank', 'catalog_sha256': 'catalog', 'binding_sha256': 'binding'},
                                  endpoint, service)
        cohort_endpoint = start(bridge)
        body = {'model': 'remote-alias', 'messages': [{'role': 'user', 'content': 'score'}],
                'max_tokens': 999999, 'max_completion_tokens': 1,
                'chat_template_kwargs': {'enable_thinking': True}, 'chat_template': 'override',
                'thinking': True, 'reasoning': {'effort': 'high'}, 'enable_thinking': True,
                'response_format': {'type': 'json_object'}}
        with httpx.Client(base_url=endpoint, timeout=5, trust_env=False) as client:
            # Even the interface-checks run ID cannot replace the real grading policy.
            url = '/runs/interface-checks/local-judge/v1/chat/completions'
            assert client.post(cohort_endpoint + url, json=body).status_code == 200
            assert client.post(cohort_endpoint + '/runs/other/local-judge/v1/chat/completions', json=body).status_code == 409
            judge = requests[-1]
            assert judge['max_tokens'] == 2048 and judge['chat_template_kwargs']['enable_thinking'] is False
            assert judge['temperature'] == (config['temperature'] if judge_temperature is None else judge_temperature)
            assert judge['response_format'] == body['response_format']
            assert not {'max_completion_tokens', 'chat_template', 'thinking', 'reasoning', 'enable_thinking'} & judge.keys()
            assert tokenized[-1]['chat_template_kwargs']['enable_thinking'] is False
            assert client.post('/runs/day/v1/chat/completions', json={**body, 'local_judge': True}).status_code == 200
            assert requests[-1]['max_tokens'] == 4096 and requests[-1]['chat_template_kwargs']['enable_thinking'] is True
            assert requests[-1]['temperature'] == config['temperature']
            assert client.post('/runs/interface-checks/v1/chat/completions', json=body).status_code == 200
            assert requests[-1]['max_tokens'] == 128 and requests[-1]['chat_template_kwargs']['enable_thinking'] is False
            assert client.post(cohort_endpoint + url, json=body).status_code == 429
            assert len(requests) == 3
        assert not native_calls
        routes = [json.loads(line) for line in (service / 'routing.jsonl').read_text().splitlines()]
        assert len(routes) == 2 and all(row['purpose'] == 'local_judge' and row['session_id'] is None for row in routes)
        assert routes[0]['scoring_policy']['max_tokens'] == 2048
        records = [json.loads(file.read_text()) for file in (tmp_path / 'api-evidence').glob('*/*/record.json')]
        judge_record = next(record for record in records if record['purpose'] == 'local_judge' and record['status'] == 'completed')
        expected = {'enable_thinking': False, 'max_tokens': 2048}
        if judge_temperature is not None:
            expected['temperature'] = judge_temperature
        assert judge_record['role'] == 'main' and judge_record['local_judge_settings'] == expected


def test_local_judge_route_is_opt_in_and_does_not_change_legacy_policy(tmp_path):
    config = {**load_config(), 'runtime_dir': str(tmp_path)}
    with TestClient(gateway.create_app(config)) as client:
        result = client.post('/local-judge/v1/chat/completions', json={'messages': []})
    assert result.status_code == 404


@pytest.mark.parametrize('finish', ['stop', 'length'])
def test_user_summary_allowance_matches_capacity_and_preserves_evolver_limit(tmp_path, finish):
    import asyncio
    from fastapi import FastAPI

    upstream = FastAPI()
    requests = []

    @upstream.post('/tokenize')
    async def tokenize(body: dict):
        return {'count': 100, 'max_model_len': 131072}

    @upstream.post('/v1/chat/completions')
    async def chat(body: dict):
        requests.append(body)
        return {'choices': [{'finish_reason': finish, 'message': {'content': 'Summary'}}]}

    with _tcp_servers() as start:
        backend = start(upstream)
        config = {**load_config(), 'runtime_dir': str(tmp_path), 'required_interfaces': ['text', 'tools'],
            'model_base_url': backend + '/v1', 'agent_tokenizer_url': backend + '/tokenize',
            'max_tokens': 4096, 'native_summary_max_tokens': 8192,
            'native_user_context_policy': 'user-batch-context-v1',
            'native_evolution_read_policy': 'user-batch-context-v1',
            'native_evolution_context_max_bytes': None}
        messages = [{'role': 'user', 'content': 'Complete user evidence'}]
        budget = asyncio.run(gateway.user_summary_budget(messages, config))
        assert budget['scope'] == 'full_request' and budget['max_output_tokens'] == 8192
        assert budget['reserved_total_tokens'] == 8292
        endpoint = start(gateway.create_app(config))
        with httpx.Client(base_url=endpoint, timeout=5, trust_env=False) as client:
            result = client.post('/runs/night-test/v1/chat/completions',
                json={'messages': messages, 'max_tokens': 4096}, headers={'X-SharedSkill-Purpose': 'native-summary'})
            assert result.status_code == (200 if finish == 'stop' else 400)
            if finish == 'length':
                assert result.json()['error']['code'] == 'summary_output_incomplete'
            assert requests[-1]['max_tokens'] == 8192
            assert requests[-1]['chat_template_kwargs']['enable_thinking'] is False
            assert client.post('/runs/night-test/v1/chat/completions', json={'messages': messages}).status_code == 200
            assert requests[-1]['max_tokens'] == 4096


def test_real_media_budget_byte_limit_and_deadline_forwarding(tmp_path):
    from fastapi import FastAPI, Request
    upstream = FastAPI()
    calls = []
    @upstream.post('/v1/images/generations')
    async def generate(request: Request):
        calls.append(dict(request.headers))
        return {'data': []}
    with _tcp_servers() as start:
        backend = start(upstream)
        cfg = {**load_config(), 'runtime_dir': str(tmp_path),
               'image_base_url': backend + '/v1', 'gateway_max_request_bytes': 200,
               'media_request_timeout_seconds': 2,
               'media_request_budget': {'path': str(tmp_path / 'media.json'), 'max_requests': 1}}
        endpoint = start(gateway.create_app(cfg))
        with httpx.Client(base_url=endpoint, timeout=5, trust_env=False) as client:
            assert client.post('/v1/images/generations', json={'prompt': 'x' * 300}).status_code == 413
            assert not calls and not (tmp_path / 'media.json').exists()
            assert client.post('/runs/test-media/v1/images/generations', json={'prompt': 'ok'}).status_code == 200
            assert calls[0]['x-run-id'] == 'test-media'
            assert float(calls[0]['x-request-deadline-unix']) > 0
            assert client.post('/v1/images/generations', json={'prompt': 'blocked'}).status_code == 429
            assert len(calls) == 1


def test_real_media_client_disconnect_reaches_backend(tmp_path):
    import asyncio
    import threading
    import time
    from fastapi import FastAPI, Request
    upstream = FastAPI()
    disconnected = threading.Event()
    @upstream.post('/v1/images/generations')
    async def generate(request: Request):
        await request.body()
        for _ in range(100):
            if await request.is_disconnected():
                disconnected.set()
                break
            await asyncio.sleep(.02)
        return {'data': []}
    with _tcp_servers() as start:
        backend = start(upstream)
        cfg = {**load_config(), 'runtime_dir': str(tmp_path), 'image_base_url': backend + '/v1',
               'media_request_timeout_seconds': 5}
        endpoint = start(gateway.create_app(cfg))
        with httpx.Client(base_url=endpoint, timeout=.3, trust_env=False) as client:
            try:
                client.post('/v1/images/generations', json={'prompt': 'cancel me'})
            except httpx.ReadTimeout:
                pass
            else:
                raise AssertionError('Expected downstream timeout')
        assert disconnected.wait(1), 'backend kept working after downstream disconnected'


def _bound_social_judge(tmp_path, task_id, contract='social-task-json-v1'):
    from scripts.wildclawbench import alignment_catalog as catalog
    from scripts.wildclawbench.protocol import canonical_hash, tree_hash
    from scripts.wildclawbench.skill_assignments import make_assignment, assignment_seed, assignment_metadata
    config = {**load_config(), 'runtime_dir': str(tmp_path), 'protocol_hash': 'judge-contract-test',
        'experiment_protocol': 'skill-centric-v1', 'alignment': {'version': 'native-night-atomic-v1'},
        'local_judge_enable_thinking': False, 'local_judge_max_tokens': 4096,
        'local_judge_response_contract': contract}
    bank = tmp_path / 'bank'
    (bank / 'target').mkdir(parents=True)
    (bank / 'target/SKILL.md').write_text('---\nname: target\ndescription: Fixture\n---\nRead inputs.\n')
    task = make_assignment({'task_id': task_id}, 'target', 'user-01', 1)
    seed = assignment_seed(task, config['seed'])
    identity = {'task_id': task_id, 'config': config['protocol_hash'], 'bank': tree_hash(bank),
        'round': 1, 'seed': seed, 'experiment_protocol': 'skill-centric-v1', **assignment_metadata(task)}
    execution_id = canonical_hash(identity)[:24]
    catalog.prepare_binding({**config, 'execution_identity': identity, 'execution_id': execution_id,
        'task': task, 'seed': seed, 'assignment_seed_base': config['seed']}, 'social-run', execution_id, bank)
    return config, execution_id


class SchemaBackend(LocalBackend):
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.aclose()

    async def post(self, url, **kwargs):
        return await self.send(self.build_request('POST', url, **kwargs))

    async def send(self, request, **kwargs):
        self.calls.append(request)
        body = ({'count': 20, 'max_model_len': 131072} if request.url.path.endswith('/tokenize')
                else {'choices': [{'finish_reason': 'stop', 'message': {'content': '{"score":0.5,"reason":"brief"}'}}]})
        return httpx.Response(200, request=request, json=body)


@pytest.mark.parametrize('task_suffix', ['2_chat_action_extraction', '3_chat_multi_step_reasoning',
    '4_chat_thread_consolidation', '5_chat_escalation_routing', '6_chat_cross_dept_update_zh'])
def test_local_judge_contract_uses_actual_bound_task_and_keeps_agent_night_unchanged(tmp_path, task_suffix):
    from scripts.wildclawbench.task_runtime import local_judge_response_format
    task_id = '03_Social_Interaction_task_' + task_suffix
    config, execution_id = _bound_social_judge(tmp_path, task_id)
    body = {'model': config['model_id'], 'messages': [{'role': 'user', 'content': 'Judge this report.'}],
            'response_format': {'type': 'json_object'}, 'max_tokens': 999999,
            'task_id': '03_Social_Interaction_task_2_chat_action_extraction'}
    LocalBackend.calls = []
    with TestClient(gateway.create_app(config)) as client, patch.object(gateway.httpx, 'AsyncClient', SchemaBackend):
        route = '/runs/social-run/local-judge/v1/chat/completions'
        response = client.post(route, json=body)
        assert response.status_code == 200, response.text
        forwarded = json.loads(LocalBackend.calls[-1].content)
        assert forwarded['response_format'] == local_judge_response_format(task_id)
        assert forwarded['max_tokens'] == 4096
        assert forwarded['messages'] == body['messages']
        assert forwarded['chat_template_kwargs']['enable_thinking'] is False
        sent = sum(request.url.path.endswith('chat/completions') for request in LocalBackend.calls)
        assert client.post(route, json=body).status_code == 409
        assert sum(request.url.path.endswith('chat/completions') for request in LocalBackend.calls) == sent
        # Both body task hints and response_format are powerless to select a different contract.
        assert client.post(route, json={**body, 'task_id': 'forged-task'}).status_code == 200
        for route in (f'/runs/social-run/executions/{execution_id}/agent/v1/chat/completions',
                      '/runs/night-example/v1/chat/completions'):
            response = client.post(route, json=body)
            assert response.status_code == 200, response.text
            assert json.loads(LocalBackend.calls[-1].content)['response_format'] == body['response_format']
    records = [json.loads(p.read_text()) for p in (tmp_path / 'api-evidence/social-run').glob('*/record.json')]
    judged = [row for row in records if row['purpose'] == 'local_judge']
    assert all(row['judge_task_id'] == task_id and row['judge_binding_sha256'] for row in judged)


@pytest.mark.parametrize('mode', ['missing', 'multiple', 'altered', 'unsupported'])
def test_local_judge_contract_rejects_untrusted_or_unsupported_binding_before_upstream(tmp_path, mode):
    task_id = ('03_Social_Interaction_task_1_meeting_negotiation' if mode == 'unsupported'
               else '03_Social_Interaction_task_2_chat_action_extraction')
    config, execution_id = _bound_social_judge(tmp_path, task_id)
    binding = tmp_path / 'execution-bindings/social-run' / (execution_id + '.json')
    if mode == 'missing':
        binding.unlink()
    elif mode == 'multiple':
        (binding.parent / 'second.json').write_bytes(binding.read_bytes())
    elif mode == 'altered':
        document = json.loads(binding.read_text())
        document['execution_identity']['task_id'] = 'forged-task'
        binding.chmod(0o644)
        binding.write_text(json.dumps(document))
    LocalBackend.calls = []
    with TestClient(gateway.create_app(config)) as client, patch.object(gateway.httpx, 'AsyncClient', SchemaBackend):
        response = client.post('/runs/social-run/local-judge/v1/chat/completions', json={
            'model': config['model_id'], 'messages': [{'role': 'user', 'content': 'score'}]})
    assert response.status_code == 409
    assert response.json()['error']['code'] == 'local_judge_binding_error'
    assert not LocalBackend.calls


class V2JudgeBackend(SchemaBackend):
    replies = []
    generations = 0

    async def send(self, request, **kwargs):
        self.calls.append(request)
        if request.url.path.endswith('/tokenize'):
            return httpx.Response(200, request=request, json={'count': 20, 'max_model_len': 131072})
        response = self.replies[min(self.generations, len(self.replies) - 1)]
        type(self).generations += 1
        if isinstance(response, Exception):
            raise response
        return httpx.Response(200, request=request, json=response)


def _judge_completion(content='{"score":0,"reason":"brief"}', finish='stop'):
    return {'choices': [{'finish_reason': finish, 'message': {'content': content}}],
            'usage': {'prompt_tokens': 20, 'completion_tokens': 4096, 'total_tokens': 4116}}


@pytest.fixture
def judge_v2(tmp_path, monkeypatch):
    task = '03_Social_Interaction_task_3_chat_multi_step_reasoning'
    config, execution_id = _bound_social_judge(tmp_path, task, 'social-task-json-v2')
    config.update(vllm_executable='/test/backend/bin/vllm', required_interfaces=['text', 'tools'], local_request_budget={
        'path': str(tmp_path / 'budget.json'), 'max_requests': 10, 'max_tokens': 10 * 131072})
    monkeypatch.setattr(gateway, 'local_judge_grammar', lambda task_id, executable: 'root ::= "fixture"')
    LocalBackend.calls = []
    V2JudgeBackend.generations = 0
    body = {'model': config['model_id'], 'messages': [{'role': 'user', 'content': 'Judge this report.'}],
            'response_format': {'type': 'json_object'}, 'structured_outputs': {'regex': 'forged'}}

    def post(route='/runs/social-run/local-judge/v1/chat/completions', **extra):
        with TestClient(gateway.create_app(config)) as client, patch.object(gateway.httpx, 'AsyncClient', V2JudgeBackend):
            return client.post(route, json={**body, **extra})

    return config, execution_id, body, post


@pytest.mark.parametrize('bad', [
    _judge_completion('{"score":0.7,"reason":"' + 'r' * 512 + '"' + (' \t' * 5950), 'length'),
    _judge_completion('{"score":1,"reason":"complete JSON but token-limited"}', 'length'),
    _judge_completion('{invalid'),
    _judge_completion('{"score":0.5}'),
    _judge_completion('{"score":true,"reason":"boolean is not a score"}'),
    _judge_completion('{"score":2,"reason":"out of range"}'),
    _judge_completion('{"score":0,"score":1,"reason":"duplicate"}'),
])
def test_judge_v2_retries_explicit_invalid_output_once_without_resetting_budget(tmp_path, judge_v2, bad):
    config, _, body, post = judge_v2
    V2JudgeBackend.replies = [bad, _judge_completion()]
    first = post()
    assert first.status_code == 502 and first.json()['error']['retryable'] is True
    assert first.headers['x-should-retry'] == 'false'  # The official grader owns its one retry.
    second = post()
    assert second.status_code == 200 and second.json()['choices'][0]['message']['content'].startswith('{"score":0,')
    assert post().status_code == 409
    assert V2JudgeBackend.generations == 2
    budget = json.loads((tmp_path / 'budget.json').read_text())
    assert budget['requests'] == 2 and budget['reserved_tokens'] == 2 * config['context_length']
    sent = [json.loads(r.content) for r in LocalBackend.calls if r.url.path.endswith('chat/completions')]
    assert all('response_format' not in r and r['structured_outputs'] == {'grammar': 'root ::= "fixture"'} for r in sent)
    assert all(r['messages'] == body['messages'] and r['max_tokens'] == 4096 for r in sent)
    records = [json.loads(p.read_text()) for p in (tmp_path / 'api-evidence/social-run').glob('*/record.json')]
    upstream = [r for r in records if r['upstream_attempted']]
    assert len(upstream) == 2 and {r['local_judge_output_valid'] for r in upstream} == {False, True}
    invalid = next(r for r in upstream if not r['local_judge_output_valid'])
    assert invalid['status'] == 'error' and invalid['upstream_http_status'] == 200
    saved = json.loads((tmp_path / 'api-evidence/social-run' / invalid['request_id'] / 'response.bin').read_text())
    assert saved == bad  # Keep the original completion and usage, including the 4,096 spent tokens.


@pytest.mark.parametrize('mode', ['invalid_twice', 'budget', 'uncertain', 'v1'])
def test_judge_v2_retry_stops_at_original_limits_and_v1_stays_unchanged(tmp_path, judge_v2, mode):
    config, _, _, post = judge_v2
    bad = _judge_completion('{"score":0,"reason":"x"}' + ' ' * 12000, 'length')
    V2JudgeBackend.replies = [bad]
    if mode == 'budget':
        config['local_request_budget']['max_requests'] = 1
    elif mode == 'uncertain':
        V2JudgeBackend.replies = [httpx.ReadTimeout('Response uncertain after dispatch')]
    elif mode == 'v1':
        config['local_judge_response_contract'] = 'social-task-json-v1'
    first, second = post(), post()
    if mode == 'invalid_twice':
        assert first.status_code == second.status_code == 502
        assert first.json()['error']['retryable'] is True and second.json()['error']['retryable'] is False
        assert post().status_code == 409 and V2JudgeBackend.generations == 2
    elif mode == 'budget':
        assert first.status_code == 502 and second.status_code == 429
        assert V2JudgeBackend.generations == 1
    else:
        assert first.status_code == (200 if mode == 'v1' else 502)
        assert second.status_code == 409 and V2JudgeBackend.generations == 1
        if mode == 'v1':
            sent = next(json.loads(r.content) for r in LocalBackend.calls if r.url.path.endswith('chat/completions'))
            assert sent['response_format']['type'] == 'json_schema'
    assert json.loads((tmp_path / 'budget.json').read_text())['requests'] == V2JudgeBackend.generations


def test_judge_v2_never_changes_agent_night_or_accepts_streaming(judge_v2):
    _, execution_id, body, post = judge_v2
    V2JudgeBackend.replies = [_judge_completion('{"score":1,"reason":"valid upper boundary"}')]
    assert post(stream=True).status_code == 400 and V2JudgeBackend.generations == 0
    assert post().status_code == 200
    for route in (f'/runs/social-run/executions/{execution_id}/agent/v1/chat/completions',
                  '/runs/night-example/v1/chat/completions'):
        assert post(route).status_code == 200
        forwarded = json.loads(LocalBackend.calls[-1].content)
        assert forwarded['response_format'] == body['response_format']
        assert forwarded['structured_outputs'] == body['structured_outputs']


def test_appledouble_rejection_has_exact_saved_response_and_no_model_call(tmp_path):
    import base64
    data = bytes.fromhex('0005160700020000') + bytes(16) + (1).to_bytes(2, 'big')
    data += (9).to_bytes(4, 'big') + (38).to_bytes(4, 'big') + (3).to_bytes(4, 'big') + b'ABC'
    body = {'messages': [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {
        'url': 'data:image/png;base64,' + base64.b64encode(data).decode()}}]}]}
    config = {**load_config(), 'runtime_dir': str(tmp_path), 'protocol_hash': 'metadata-input', 'experiment_protocol': 'skill-centric-v1',
        'alignment': {'version': 'native-night-atomic-v1'}}
    LocalBackend.calls = []
    with TestClient(gateway.create_app(config)) as client, patch.object(gateway.httpx, 'AsyncClient', LocalBackend):
        response = client.post('/runs/metadata-input/v1/chat/completions', json=body)
    assert response.status_code == 400 and response.json()['error']['code'] == 'invalid_image_metadata'
    assert response.headers['x-should-retry'] == 'false'
    assert LocalBackend.calls == []
    record_path = next((tmp_path / 'api-evidence/metadata-input').glob('*/record.json'))
    record = json.loads(record_path.read_text())
    assert record['upstream_attempted'] is False
    assert (record_path.parent / 'local-rejection.bin').read_bytes() == response.content
    assert (record_path.parent / 'response.bin').read_bytes() == response.content


def test_uncertain_backend_error_disables_sdk_retry_in_bounded_mode(tmp_path):
    class TimeoutBackend(LocalBackend):
        async def send(self, request, **kwargs):
            raise httpx.ReadTimeout('response uncertain')
    config = {**load_config(), 'runtime_dir': str(tmp_path), 'protocol_hash': 'bounded', 'experiment_protocol': 'skill-centric-v1',
        'alignment': {'version': 'native-night-atomic-v1'}}
    async def counted(*args, **kwargs): return {'remaining_tokens': 1}
    with TestClient(gateway.create_app(config)) as client, patch.object(gateway.httpx, 'AsyncClient', TimeoutBackend), \
         patch.object(gateway, 'main_context_budget', counted):
        response = client.post('/runs/bounded/v1/chat/completions', json={'messages': []})
    assert response.status_code == 502 and response.json()['error']['retryable'] is False
    assert response.headers['x-should-retry'] == 'false'
