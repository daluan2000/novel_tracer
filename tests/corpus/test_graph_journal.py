from __future__ import annotations

import json
import sqlite3
import threading
from collections import Counter

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from test_graph_recovery import ProviderError, app_with_model, source
from test_knowledge_graph import upload, wait_job
from novel_agent.corpus.knowledge_graph.storage import GraphStorage, SCHEMA, JOURNAL_SCHEMA
from novel_agent.corpus.knowledge_graph.journal import covered_characters


def failed_fixture(tmp_path, monkeypatch):
    calls, broken = Counter(), [True]
    def request(schema, payload):
        core = payload['spans'][0]['text']
        calls[core] += 1
        if '批次0' in core and broken[0]:
            error = ProviderError(400, 'data_inspection_failed')
            error.body['error']['message'] = 'Input data may contain inappropriate content. API_KEY=test-key'
            raise error
        return {}
    return app_with_model(tmp_path, monkeypatch, request), calls, broken


def test_request_snapshots_history_filters_and_scope(tmp_path, monkeypatch):
    app, calls, _ = failed_fixture(tmp_path, monkeypatch)
    with TestClient(app) as client:
        novel = upload(client, source(3)); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json()
        wait_job(client, novel, 'failed')
        page = client.get(base + '/requests?limit=1').json()
        assert page['total'] == 3 and len(page['items']) == 1
        failed = client.get(base + '/requests?status=failed').json()['items'][0]
        detail = client.get(base + '/requests/' + failed['attempt_id']).json()
        assert detail['content_origin'] == 'captured' and detail['can_skip']
        assert '批次0' in detail['request']['messages'][1]['content']
        assert detail['request']['tools'][0]['function']['name'] == 'ExtractionBatch'
        assert detail['error']['provider_message'].startswith('Input data')
        assert 'test-key' not in json.dumps(detail)
        assert detail['response'] is None
        success = client.get(base + '/requests?status=completed&phase=extracting').json()['items'][0]
        assert client.get(base + '/requests/' + success['attempt_id']).json()['response']['parsed'] == {}
        assert client.get(base + '/requests?status=failed&started_after=2099-01-01T00:00:00Z').json()['total'] == 0
        assert client.get(base + '/requests?phase=unknown').status_code == 422
        assert client.get(base + '/requests?started_after=bad').status_code == 422
        assert client.get(base + '/builds').json()['items'][0]['job_id'] == job['job_id']
        other = upload(client, '第一章 另一部书\n张三。')
        assert client.get(f'/api/novels/{other}/graph/requests/{failed["attempt_id"]}').status_code == 404
        assert sum(calls.values()) == 3  # Reading and exporting never call a model.


def test_skip_undo_publish_and_history_preserve_partial_coverage(tmp_path, monkeypatch):
    app, calls, broken = failed_fixture(tmp_path, monkeypatch)
    with TestClient(app) as client:
        novel = upload(client, source(3)); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json()
        failed = wait_job(client, novel, 'failed')['job']
        unit = client.get(base + f'/builds/{job["job_id"]}/failures').json()['items'][0]['unit_id']
        payload = {'graph_version': job['graph_version'], 'unit_ids': [unit], 'reason': '已查看原文，接受缺失'}
        skip = base + f'/builds/{job["job_id"]}/skips'
        assert client.post(skip + '/preview', json=payload).json()['unit_count'] == 1
        # Mixed stale/current selections fail atomically.
        mixed = {**payload, 'unit_ids': [unit, 'extract:1:0']}
        assert client.post(skip, json=mixed).status_code == 409
        assert client.get(base + '/status').json()['job']['failed_unit_count'] == 1
        changed = client.post(skip, json=payload).json()
        assert changed['job']['extraction']['skipped'] == 1
        assert changed['job']['extraction']['completed'] == 2
        assert changed['job']['error_code'] is None
        assert changed['coverage']['source_complete'] is False
        assert client.post(skip, json=payload).status_code == 200
        with app.state.knowledge_graph.storage.connect() as db:
            assert db.execute('SELECT COUNT(*) FROM graph_unit_decisions').fetchone()[0] == 1
        assert client.post(skip + '/undo', json=payload).json()['coverage']['source_complete']
        assert client.post(skip, json=payload).status_code == 200
        assert sum(calls.values()) == 3
        skipped = client.get(base + f'/builds/{job["job_id"]}/failures?include_skipped=true').json()['items'][0]
        assert skipped['disposition'] == 'skipped' and skipped['can_undo']
        client.post(base + '/builds', json={'mode': 'resume', 'job_id': job['job_id']})
        completed = wait_job(client, novel)
        partial_version = completed['active_version']
        assert not completed['coverage']['source_complete']
        assert sum(calls.values()) == 3
        graph = client.get(base + '/entities', params={'version': partial_version, 'q': '张三'}).json()
        assert graph['source_complete'] is False and graph['search_complete'] is True
        assert client.get(base + '/coverage').json()['items'][0]['unit_id'] == unit
        assert client.post(base + '/builds', json={'mode': 'start'}).json()['coverage']['source_complete'] is False
        history = client.get(base + '/history').json()
        assert history['items'][0]['coverage']['skipped_unit_count'] == 1
        assert client.post(skip + '/undo', json=payload).status_code == 409
        log = client.get(base + '/requests?status=failed').json()['items'][0]
        assert log['status'] == 'failed' and log['disposition'] == 'skipped'
        # A clean rebuild does not inherit the skip; restoring a partial snapshot does.
        broken[0] = False
        client.post(base + '/builds', json={'mode': 'rebuild'})
        full = wait_job(client, novel)
        assert full['coverage']['source_complete']
        restored = client.post(base + f'/history/{partial_version}/restore', json={'version': full['active_version']})
        assert restored.status_code == 200
        assert client.get(base + '/status').json()['coverage']['source_complete'] is False
        assert client.get(base + '/coverage').json()['total'] == 1
        assert client.get(base + '/requests', params={'job_id': failed['job_id']}).json()['total'] == 3


def test_legacy_reconstruction_is_labelled_and_hash_checked(tmp_path, monkeypatch):
    app, _, _ = failed_fixture(tmp_path, monkeypatch)
    with TestClient(app) as client:
        novel = upload(client, source(2)); base = f'/api/novels/{novel}/graph'
        client.post(base + '/builds', json={'mode': 'start'}); wait_job(client, novel, 'failed')
        attempt = client.get(base + '/requests?status=failed').json()['items'][0]
        with app.state.knowledge_graph.storage.connect() as db:
            db.execute('DELETE FROM graph_attempt_content WHERE attempt_id=?', (attempt['attempt_id'],))
        detail = client.get(base + '/requests/' + attempt['attempt_id']).json()
        assert detail['content_origin'] == 'reconstructed' and detail['reconstruction_limits']
        assert '批次0' in detail['core_text']
        with app.state.knowledge_graph.storage.connect() as db:
            db.execute("UPDATE graph_units SET input_hash='changed' WHERE version=? AND unit_id=?", (attempt['graph_version'], attempt['unit_id']))
        unavailable = client.get(base + '/requests/' + attempt['attempt_id']).json()
        assert unavailable['content_origin'] == 'unavailable' and unavailable['request'] is None
        assert not unavailable['can_skip']


def test_structured_correction_messages_and_returned_text_are_saved(tmp_path, monkeypatch):
    calls = []
    def request(schema, payload):
        calls.append(payload)
        if len(calls) == 1:
            return {'raw': AIMessage(content='invalid JSON output'), 'parsed': None, 'parsing_error': ValueError('format')}
        return {}
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, source(1)); base = f'/api/novels/{novel}/graph'
        client.post(base + '/builds', json={'mode': 'start'}); wait_job(client, novel)
        rows = client.get(base + '/requests').json()['items']
        assert len(rows) == 2 and rows[1]['status'] == 'failed'
        second = client.get(base + '/requests/' + rows[0]['attempt_id']).json()
        first = client.get(base + '/requests/' + rows[1]['attempt_id']).json()
        assert len(first['request']['messages']) == 2 and len(second['request']['messages']) == 3
        assert first['response']['content'] == 'invalid JSON output'
        assert second['request']['messages'][:2] == first['request']['messages']


def test_skip_and_logs_survive_restart_without_reinvoking_completed_units(tmp_path, monkeypatch):
    app, _, _ = failed_fixture(tmp_path, monkeypatch)
    with TestClient(app) as client:
        novel = upload(client, source(2)); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json(); wait_job(client, novel, 'failed')
        failed = client.get(base + '/requests?status=failed').json()['items'][0]
        body = {'graph_version': job['graph_version'], 'unit_ids': [failed['unit_id']], 'reason': '人工确认'}
        assert client.post(base + f'/builds/{job["job_id"]}/skips', json=body).status_code == 200
    reopened, calls, _ = failed_fixture(tmp_path, monkeypatch)
    with TestClient(reopened) as client:
        assert client.get(base + '/requests').json()['total'] == 2
        assert client.get(base + '/requests/' + failed['attempt_id']).json()['decisions'][0]['reason'] == '人工确认'
        client.post(base + '/builds', json={'mode': 'resume', 'job_id': job['job_id']})
        assert wait_job(client, novel)['coverage']['source_complete'] is False
        assert not calls


def test_identical_retry_payloads_are_deduplicated(tmp_path, monkeypatch):
    calls = []
    def request(schema, payload):
        calls.append(payload)
        if len(calls) == 1:
            raise RuntimeError('temporary unknown request error')
        return {}
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, source(1))
        client.post(f'/api/novels/{novel}/graph/builds', json={'mode': 'start'}); wait_job(client, novel)
        with app.state.knowledge_graph.storage.connect() as db:
            assert db.execute('SELECT COUNT(*) FROM graph_attempt_content').fetchone()[0] == 2
            assert db.execute('SELECT COUNT(DISTINCT request_hash) FROM graph_attempt_content').fetchone()[0] == 1


def test_running_request_has_snapshot_and_stop_keeps_returned_output(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def request(schema, payload):
        entered.set(); assert release.wait(5)
        return {'raw': AIMessage(content='returned after stop'), 'parsed': {}, 'parsing_error': None}
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, source(1)); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json()
        assert entered.wait(4)
        row = client.get(base + '/requests?status=started').json()['items'][0]
        assert client.get(base + '/requests/' + row['attempt_id']).json()['content_origin'] == 'captured'
        body = {'graph_version': job['graph_version'], 'unit_ids': [row['unit_id']]}
        assert client.post(base + f'/builds/{job["job_id"]}/skips', json=body).status_code == 409
        client.post(base + f'/builds/{job["job_id"]}/stop'); release.set()
        wait_job(client, novel, 'stopped')
        assert client.get(base + '/requests/' + row['attempt_id']).json()['response']['content'] == 'returned after stop'


def test_identity_stage_and_unapproved_skips_cannot_bypass_publication(tmp_path, monkeypatch):
    app, _, _ = failed_fixture(tmp_path, monkeypatch)
    with TestClient(app) as client:
        novel = upload(client, source(2)); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json(); wait_job(client, novel, 'failed')
        failed = client.get(base + '/requests?status=failed').json()['items'][0]
        payload = {'graph_version': job['graph_version'], 'unit_ids': [failed['unit_id']]}
        with app.state.knowledge_graph.storage.connect() as db:
            db.execute("UPDATE graph_jobs SET phase='auditing' WHERE job_id=?", (job['job_id'],))
        assert client.post(base + f'/builds/{job["job_id"]}/skips', json=payload).status_code == 409
        with app.state.knowledge_graph.storage.connect() as db:
            db.execute("UPDATE graph_jobs SET phase='extracting' WHERE job_id=?", (job['job_id'],))
            db.execute("UPDATE graph_units SET status='skipped' WHERE version=? AND unit_id=?", (job['graph_version'], failed['unit_id']))
            db.execute('UPDATE graph_unit_recovery SET failed=0 WHERE version=?', (job['graph_version'],))
        client.post(base + '/builds', json={'mode': 'resume', 'job_id': job['job_id']})
        failure = wait_job(client, novel, 'failed')
        assert failure['job']['error_code'] == 'graph_skip_conflict' and not failure['available']


def test_schema_five_upgrade_keeps_checkpoints_and_attempts_without_inventing_snapshots(tmp_path):
    storage = GraphStorage(tmp_path); storage.root.mkdir()
    with sqlite3.connect(storage.path) as db:
        db.executescript(SCHEMA.replace(JOURNAL_SCHEMA, '').replace('user_version=6', 'user_version=5'))
        db.execute("INSERT INTO graph_versions(version,novel_id,state,fingerprint,source_identity,model_identity,created_at) VALUES('v','n','staging','f','{}','{}','2026-11-29')")
        db.execute("INSERT INTO graph_jobs(job_id,novel_id,version,status,created_at,updated_at) VALUES('j','n','v','failed','2026-11-29','2026-11-29')")
        db.execute("INSERT INTO graph_units VALUES('v','extract:0:0','extract',0,'h','completed','{\"cached\":true}')")
        db.execute("INSERT INTO graph_attempts(attempt_id,version,unit_id,status) VALUES('a','v','extract:0:0','completed')")
    storage.open()
    try:
        with storage.connect() as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == 6
            assert db.execute('SELECT COUNT(*) FROM graph_attempts').fetchone()[0] == 1
            assert db.execute('SELECT COUNT(*) FROM graph_attempt_content').fetchone()[0] == 0
        assert storage.unit('v', 'extract:0:0')['result'] == {'cached': True}
    finally:
        storage.close()


def test_skip_character_counts_merge_overlapping_core_ranges():
    assert covered_characters([{'start_char': 10, 'end_char': 30}, {'start_char': 20, 'end_char': 50},
                               {'start_char': 40, 'end_char': 45}, {'start_char': 100, 'end_char': 110}]) == 50
