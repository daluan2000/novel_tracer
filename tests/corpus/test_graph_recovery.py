from __future__ import annotations

import json
import sqlite3
from collections import Counter
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from novel_agent.corpus.knowledge_graph.recovery import PhaseRecovery, RequestFailure, PendingUnits, classify
from novel_agent.corpus.knowledge_graph.catalog import build_catalog
from novel_agent.corpus.knowledge_graph.models import GraphError
from novel_agent.corpus.knowledge_graph.storage import GraphStorage, JOURNAL_SCHEMA, RECOVERY_SCHEMA, SCHEMA
from novel_agent.web.app import create_app
from test_graph_concurrency import FunctionModel
from test_knowledge_graph import upload, wait_job


class ProviderError(Exception):
    def __init__(self, status, code):
        super().__init__('secret supplier response and original text')
        self.status_code = status
        self.body = {"error": {"code": code, "message": str(self)}}
        self.request_id = 'request-123'


def source(chapters=5):
    return '\n\n'.join(f'第{i + 1}章 山路\n\n批次{i}。' + '张三沿着山路前行。' * 30 for i in range(chapters))


def app_with_model(tmp_path, monkeypatch, function):
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key')
    monkeypatch.setenv('NOVEL_AGENT_GRAPH_EXTRACTION_CONCURRENCY', '1')
    app = create_app(data_root=tmp_path, graph_model_factory=lambda: FunctionModel(function))
    monkeypatch.setattr(app.state.knowledge_graph, '_wait_for_retry', lambda *args: None)
    return app


def test_fixed_rejection_finishes_other_units_and_resume_reuses_them(tmp_path, monkeypatch):
    calls, broken = Counter(), [True]
    def request(schema, payload):
        core = payload['spans'][0]['text']
        calls[core] += 1
        if '批次0' in core and broken[0]:
            raise ProviderError(400, 'data_inspection_failed')
        return {}
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, source())
        base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json()
        failed = wait_job(client, novel, 'failed')
        assert failed['job']['extraction']['completed'] == 4
        assert failed['job']['failed_unit_count'] == 1
        assert not failed['available']
        assert failed['job']['phase'] == 'extracting'
        failures = client.get(base + f"/builds/{job['job_id']}/failures").json()
        assert failures['total'] == 1
        item = failures['items'][0]
        assert item['attempts'] == 1 and item['location']['start_char'] is not None
        assert item['error']['http_status'] == 400
        assert item['error']['provider_code'] == 'data_inspection_failed'
        assert 'secret' not in json.dumps(failures)
        assert client.get(base + f"/builds/{job['job_id']}/failures?limit=0").status_code == 422
        other = upload(client, '第一章 别书\n张三。')
        assert client.get(f'/api/novels/{other}/graph/builds/{job["job_id"]}/failures').status_code == 404
        broken[0] = False
        client.post(base + '/builds', json={'mode': 'resume', 'job_id': job['job_id']})
        completed = wait_job(client, novel)
        assert completed['available'] and completed['job']['failed_unit_count'] == 0
        assert all(n == (2 if '批次0' in text else 1) for text, n in calls.items())


def test_unknown_request_recovers_only_after_other_units(tmp_path, monkeypatch):
    calls = []
    def request(schema, payload):
        core = payload['spans'][0]['text']
        calls.append(core)
        if '批次0' in core and sum('批次0' in value for value in calls) == 1:
            raise RuntimeError('provider-secret')
        return {}
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, source())
        client.post(f'/api/novels/{novel}/graph/builds', json={'mode': 'start'})
        completed = wait_job(client, novel)
        assert len(calls) == 6 and '批次0' in calls[-1]
        assert completed['job']['usage']['failed_request_count'] == 1
        assert completed['job']['interruption_count'] == 0


def test_service_outage_stops_after_three_distinct_exhausted_units(tmp_path, monkeypatch):
    calls = []
    def request(schema, payload):
        calls.append(payload)
        raise ProviderError(503, 'service_unavailable')
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, source(8))
        client.post(f'/api/novels/{novel}/graph/builds', json={'mode': 'start'})
        failed = wait_job(client, novel, 'failed')
        assert failed['job']['error_code'] == 'graph_model_server_error'
        assert len(calls) == 9
        assert failed['job']['failed_unit_count'] == 3


def test_combined_structured_and_transport_retries_share_persistent_budget(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setenv('NOVEL_AGENT_STRUCTURED_RETRIES', '5')
    def request(schema, payload):
        calls.append(payload)
        if len(calls) % 3:
            raise ProviderError(503, 'service_unavailable')
        return {'raw': SimpleNamespace(tool_calls=[], content='invalid'), 'parsed': None, 'parsing_error': None}
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, source(1))
        client.post(f'/api/novels/{novel}/graph/builds', json={'mode': 'start'})
        failed = wait_job(client, novel, 'failed')
        assert len(calls) == 16  # Eight real calls per round, one supplementary round.
        assert failed['job']['latest_error']['code'] == 'graph_request_budget_exhausted'
        storage = app.state.knowledge_graph.storage
        with storage.connect() as db:
            row = db.execute('SELECT round,requests FROM graph_unit_recovery').fetchone()
            assert tuple(row) == (1, 8)
    reopened = GraphStorage(tmp_path)
    reopened.open()
    try:
        job = reopened.job(novel)
        with reopened.connect() as db:
            unit = db.execute('SELECT unit_id FROM graph_unit_recovery').fetchone()[0]
        blocked = reopened.prepare_request(job, unit)
        assert blocked['code'] == 'graph_request_budget_exhausted'
        with reopened.connect() as db:
            assert tuple(db.execute('SELECT round,requests FROM graph_unit_recovery').fetchone()) == (1, 8)
    finally:
        reopened.close()


@pytest.mark.parametrize('status,code,expected,fatal', [
    (429, 'insufficient_quota', 'graph_model_quota_exceeded', True),
    (400, 'context_length_exceeded', 'graph_model_input_limit', False),
    (400, 'invalid_parameter', 'graph_model_invalid_request', True),
    (401, 'invalid_api_key', 'graph_model_authentication_failed', True),
    (400, 'data_inspection_failed', 'graph_model_content_rejected', False),
])
def test_provider_error_classification_is_safe(status, code, expected, fatal, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'do-not-show-key')
    error = ProviderError(status, code)
    error.request_id = 'do-not-show-key'
    details = classify(error)
    assert details['code'] == expected and details['fatal'] == fatal
    assert details['request_id'] is None and 'secret' not in json.dumps(details)


def test_v4_migration_preserves_units_and_unknown_legacy_errors(tmp_path):
    storage = GraphStorage(tmp_path)
    storage.root.mkdir()
    with sqlite3.connect(storage.path) as db:
        db.executescript(SCHEMA.replace(JOURNAL_SCHEMA, "").replace(RECOVERY_SCHEMA, '').replace('user_version=6', 'user_version=4'))
        db.execute("INSERT INTO graph_versions(version,novel_id,state,fingerprint,source_identity,model_identity,created_at) VALUES('v','n','published','f','{}','{}','2026-11-29')")
        db.execute("INSERT INTO graph_novels VALUES('n','v')")
        db.execute("INSERT INTO graph_jobs(job_id,novel_id,version,status,created_at,updated_at) VALUES('j','n','v','failed','2026-11-29','2026-11-29')")
        db.execute("INSERT INTO graph_units VALUES('v','extract:0:0','extract',0,'h','completed','{\"saved\":true}')")
        db.execute("INSERT INTO graph_units VALUES('v','extract:1:0','extract',1,'h','pending','{}')")
        db.execute("INSERT INTO graph_attempts(attempt_id,version,unit_id,status,error_code) VALUES('a','v','extract:1:0','failed','model_request_failed')")
    storage.open()
    try:
        with storage.connect() as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == 6
            assert db.execute('SELECT COUNT(*) FROM graph_unit_recovery').fetchone()[0] == 1
        assert storage.unit('v', 'extract:0:0')['result'] == {'saved': True}
        assert storage.failures('v')['items'][0]['error']['summary'] == '模型请求失败，具体原因未知。'
        with pytest.raises(GraphError, match='存在未完成批次'):
            storage.publish('n', 'v', 'j')
        assert storage.active('n') == 'v'
    finally:
        storage.close()


def test_audit_failure_finishes_independent_neighborhoods_before_barrier():
    from test_graph_quality import Checkpoints, batch, entity
    from test_identity_catalog import response
    names = ['林黛玉', '贾宝玉', '薛宝钗', '王熙凤', '史湘云', '贾迎春']
    identities = [(name, [name, name[1:]]) for name in names]
    values = [batch(f'u{i}', [entity(name, i * 100)])
              for i, name in enumerate(name for _, forms in identities for name in forms)]
    calls, phases, records = [], [], Checkpoints()
    first_failed = []
    def invoke(uid, schema, prompt, payload):
        calls.append(uid)
        if uid.startswith('catalog:'):
            return response(payload, [(name, [name]) for name in names])
        if not first_failed:
            first_failed.append(uid)
        if uid == first_failed[0]:
            raise RequestFailure(classify(RuntimeError()), uid)
        return response(payload, identities)
    storage = SimpleNamespace(update_job=lambda *args, **kwargs: None, event=lambda *args: None)
    recovery = PhaseRecovery(SimpleNamespace(storage=storage), {'job_id': 'j'})
    with pytest.raises(PendingUnits):
        build_catalog(values, 'v', invoke, records, lambda _: None, concurrency=2,
                      on_phase=phases.append, map_units=recovery.map, phase_barrier=recovery.barrier)
    assert sum(uid.startswith('audit:') for uid in calls) == len(names)
    assert len([uid for uid in records.records if uid.startswith('audit:')]) == len(names) - 1
    assert phases[-1] == 'auditing' and 'linking' not in phases
