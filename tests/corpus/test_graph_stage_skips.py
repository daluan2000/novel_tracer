from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter

import pytest
from fastapi.testclient import TestClient

from novel_agent.corpus.knowledge_graph.models import ExtractionBatch, CatalogDecision, MentionBindingBatch
from novel_agent.corpus.knowledge_graph.storage import GraphStorage, SCHEMA
from novel_agent.corpus.knowledge_graph.stages import STAGE_SCHEMA
from test_graph_recovery import ProviderError, app_with_model
from test_knowledge_graph import upload, wait_job


TEXT = '第一章 家中\n\n贾宝玉到了。甄宝玉到了。甄家的宝玉在家里读书。二人分别住在不同地方。'


def stage_model(target):
    calls = Counter()
    def request(schema, payload):
        if schema is ExtractionBatch:
            return {'entities': [{'local_id': name, 'name': name, 'type': 'person',
                'mentions': [{'span_id': 'core', 'quote': name, 'occurrence': 3 if name == '宝玉' else 1}]}
                for name in ('贾宝玉', '甄宝玉', '宝玉')]}
        phase = ('auditing' if 'current_profiles' in payload else 'cataloging') if schema is CatalogDecision else ('binding_audit' if 'review_instruction' in payload else 'linking')
        calls[phase] += 1
        if phase == target:
            raise ProviderError(400, 'data_inspection_failed')
        if schema is CatalogDecision:
            cards = {card['name']: card for card in payload['cards']}
            profiles = []
            for name in ('贾宝玉', '甄宝玉'):
                if name not in cards:
                    continue
                forms = [name] if target == 'auditing' else [name, '宝玉']
                forms = [form for form in forms if form in cards]
                profiles.append({'anchor_mention_id': cards[name]['excerpts'][0]['mention_id'],
                    'canonical_name': name, 'name_forms': [{'name': form, 'kind': 'full_name' if form == name else 'given_name'} for form in forms],
                    'supporting_mentions': [cards[form]['excerpts'][0]['mention_id'] for form in forms],
                    'person_name': None if target == 'auditing' else {'family_name': name[0], 'given_name': '宝玉'}})
            return {'profiles': profiles}
        return {'bindings': [{'mention_id': mention['mention_id'],
            'entity_id': next(c['entity_id'] for c in mention['candidates'] if c['canonical_name'] == '贾宝玉'),
            'supporting_mentions': [mention['mention_id']]} for mention in payload['mentions']]}
    return request, calls


@pytest.mark.parametrize('target', ['cataloging', 'auditing', 'linking', 'binding_audit'])
def test_each_identity_stage_can_preview_skip_undo_and_resume_without_repeating_skipped_calls(tmp_path, monkeypatch, target):
    request, calls = stage_model(target)
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, TEXT); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json()
        phase = 'auditing' if target == 'binding_audit' else target
        failed = wait_job(client, novel, 'failed')['job']
        assert failed['phase'] == phase
        skipped = {}
        for round_no in range(4):
            page = client.get(base + f'/builds/{job["job_id"]}/failures', params={'phase': phase}).json()
            assert page['total'] > 0
            assert client.get(base + f'/builds/{job["job_id"]}/failures?phase=extracting').json()['total'] == 0
            units = page['items']; assert all(unit['can_skip'] for unit in units)
            unit = units[0]
            detail = client.get(base + '/requests/' + unit['latest_attempt_id']).json()
            assert detail['can_skip'] and detail['request']
            body = {'graph_version': job['graph_version'], 'unit_ids': [u['unit_id'] for u in units], 'reason': '接受本批次不完整'}
            skip = base + f'/builds/{job["job_id"]}/skips'
            before = sum(calls.values())
            preview = client.post(skip + '/preview', json=body)
            assert preview.status_code == 200, preview.text
            assert preview.json()['skipped_characters'] == 0
            assert all(item['phase'] == phase and item['impact_summary'] for item in preview.json()['items'])
            changed = client.post(skip, json=body)
            assert changed.status_code == 200, changed.text
            assert changed.json()['coverage']['source_complete'] is True
            assert changed.json()['coverage']['processing_complete'] is False
            assert changed.json()['coverage']['skipped_by_phase'][phase] >= 1
            assert client.post(skip, json=body).status_code == 200  # Idempotent.
            if round_no == 0:
                assert client.post(skip + '/undo', json=body).status_code == 200
                assert client.post(skip, json=body).status_code == 200
            assert sum(calls.values()) == before
            skipped.update({u['unit_id']: u['attempts'] for u in units})
            assert client.post(base + '/builds', json={'mode': 'resume', 'job_id': job['job_id']}).status_code == 202
            # A later, distinct audit round can still fail; each needs its own decision.
            for _ in range(250):
                status = client.get(base + '/status').json()
                if status['job']['status'] in {'failed', 'completed'}:
                    break
                time.sleep(.02)
            if status['job']['status'] == 'completed':
                break
        assert status['job']['status'] == 'completed', status
        assert status['coverage']['processing_complete'] is False
        assert status['coverage']['source_complete'] is True
        final = client.get(base + f'/builds/{job["job_id"]}/failures?include_skipped=true').json()['items']
        assert {u['unit_id']: u['attempts'] for u in final} == skipped
        assert all(not u['can_undo'] and u['undo_blocked_reason'] for u in final)
        assert client.post(skip + '/undo', json=body).status_code == 409
        meta = client.get(base + '/entities', params={'version': status['active_version'], 'q': '宝玉'}).json()
        assert meta['source_complete'] and not meta['processing_complete']
        assert client.get(base + '/history').json()['items'][0]['coverage']['processing_complete'] is False
        if target in {'linking', 'binding_audit'}:
            pending = client.get(base + '/unresolved', params={'version': status['active_version']}).json()
            assert pending['total'] >= 1
        if target == 'auditing':
            assert len(meta['items']) == 2  # Skipping review preserves the grounded profiles.


@pytest.mark.parametrize('operation,phase', [('materialize', 'materializing'), ('publish', 'publishing')])
def test_stage_events_scope_filter_pagination_and_local_error_details(tmp_path, monkeypatch, operation, phase):
    app = app_with_model(tmp_path, monkeypatch, lambda *_: {})
    monkeypatch.setenv('OPENAI_API_KEY', 'stage-secret-key')
    monkeypatch.setattr(app.state.knowledge_graph.storage, operation, lambda *_: (_ for _ in ()).throw(ValueError('write failed API_KEY=stage-secret-key')))
    with TestClient(app) as client:
        novel = upload(client, TEXT); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json()
        assert wait_job(client, novel, 'failed')['job']['phase'] == phase
        endpoint = base + f'/builds/{job["job_id"]}/events'
        response = client.get(endpoint, params={'phase': phase, 'level': 'error', 'limit': 1}).json()
        assert response['total'] == 1 and len(response['items']) == 1
        event = response['items'][0]
        assert event['phase'] == phase
        assert event['details']['exception_type'] == 'ValueError' and event['details']['trace']
        assert 'stage-secret-key' not in json.dumps(response)
        assert client.get(endpoint + '?offset=1').json()['items'] == []
        assert client.get(endpoint + '?phase=linking').json()['total'] == 0
        assert client.get(endpoint + '?phase=invalid').status_code == 422
        other = upload(client, '第一章 其他\n李四。')
        assert client.get(f'/api/novels/{other}/graph/builds/{job["job_id"]}/events').status_code == 404


def test_schema_six_upgrade_keeps_old_decisions_and_adds_stage_boundaries(tmp_path):
    storage = GraphStorage(tmp_path); storage.root.mkdir()
    with sqlite3.connect(storage.path) as db:
        db.executescript(SCHEMA.replace(STAGE_SCHEMA, '').replace('user_version=7', 'user_version=6'))
        db.execute("INSERT INTO graph_versions(version,novel_id,state,fingerprint,source_identity,model_identity,created_at) VALUES('v','n','staging','f','{}','{}','2026-11-29')")
        db.execute("INSERT INTO graph_jobs(job_id,novel_id,version,status,phase,created_at,updated_at) VALUES('j','n','v','failed','linking','2026-11-29','2026-11-29')")
        db.execute("INSERT INTO graph_units VALUES('v','link:old','linking',0,'h','pending','{}')")
    storage.open()
    try:
        with storage.connect() as db:
            assert db.execute('PRAGMA user_version').fetchone()[0] == 7
            assert db.execute('SELECT stage FROM graph_stage_progress WHERE job_id=\'j\'').fetchone()[0] == 3
        assert storage.unit('v', 'link:old')['input_hash'] == 'h'
    finally:
        storage.close()


def test_binding_skip_survives_restart_and_stage_replay_cannot_unlock_previous_decisions(tmp_path, monkeypatch):
    request, calls = stage_model('linking')
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, TEXT); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json()
        wait_job(client, novel, 'failed')
        unit = client.get(base + f'/builds/{job["job_id"]}/failures').json()['items'][0]
        body = {'graph_version': job['graph_version'], 'unit_ids': [unit['unit_id']]}
        endpoint = base + f'/builds/{job["job_id"]}/skips'
        assert client.post(endpoint, json=body).status_code == 200
        before = calls['linking']
    reopened = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(reopened) as client:
        records = client.get(base + f'/builds/{job["job_id"]}/failures?include_skipped=true').json()['items']
        assert records[0]['can_undo']
        assert client.get(base + '/coverage', params={'version': job['graph_version']}).json()['processing_complete'] is False
        assert client.post(base + '/builds', json={'mode': 'resume', 'job_id': job['job_id']}).status_code == 202
        completed = wait_job(client, novel)
        assert calls['linking'] == before
        assert not completed['coverage']['processing_complete']
        assert client.get(base + '/requests/' + unit['latest_attempt_id']).json()['decisions'][0]['action'] == 'skip'
        # Even if a replay reports an earlier display phase, the persisted boundary remains later.
        with reopened.state.knowledge_graph.storage.connect() as db:
            db.execute("UPDATE graph_versions SET state='staging' WHERE version=?", (job['graph_version'],))
            db.execute("UPDATE graph_jobs SET status='failed',phase='linking' WHERE job_id=?", (job['job_id'],))
        assert client.post(endpoint + '/undo', json=body).status_code == 409


def test_binding_skip_conflicts_are_atomic_and_check_snapshot_hash(tmp_path, monkeypatch):
    request, _ = stage_model('linking')
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, TEXT); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json(); wait_job(client, novel, 'failed')
        unit = client.get(base + f'/builds/{job["job_id"]}/failures').json()['items'][0]
        endpoint = base + f'/builds/{job["job_id"]}/skips'
        body = {'graph_version': job['graph_version'], 'unit_ids': [unit['unit_id']]}
        assert client.post(endpoint, json={**body, 'unit_ids': [unit['unit_id'], 'link:missing']}).status_code == 409
        assert client.get(base + '/status').json()['job']['failed_unit_count'] == 1
        assert client.post(endpoint, json={**body, 'graph_version': 'stale'}).status_code == 409
        with app.state.knowledge_graph.storage.connect() as db:
            db.execute("UPDATE graph_units SET input_hash='changed' WHERE version=? AND unit_id=?", (job['graph_version'], unit['unit_id']))
        assert client.post(endpoint + '/preview', json=body).status_code == 409
        blocked = client.get(base + f'/builds/{job["job_id"]}/failures').json()['items'][0]
        assert not blocked['can_skip'] and '哈希' in blocked['skip_blocked_reason']


def test_split_binding_replays_parent_and_skipped_leaf_without_model_calls(tmp_path, monkeypatch):
    model, _ = stage_model('none')
    text = TEXT + '宝玉继续读书。'
    rejected_start = text.index('甄家的宝玉') + 3
    def request(schema, payload):
        if schema is MentionBindingBatch:
            if len(payload['mentions']) > 1:
                raise TimeoutError('batch timeout')
            if payload['mentions'][0]['start_char'] == rejected_start:
                raise ProviderError(400, 'data_inspection_failed')
        result = model(schema, payload)
        if schema is ExtractionBatch:
            next(e for e in result['entities'] if e['name'] == '宝玉')['mentions'].append({'span_id': 'core', 'quote': '宝玉', 'occurrence': 4})
        return result
    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel = upload(client, text); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json(); wait_job(client, novel, 'failed')
        unit = client.get(base + f'/builds/{job["job_id"]}/failures').json()['items'][0]
        assert unit['unit_id'].endswith(':a') and unit['can_skip']
        parent = unit['unit_id'][:-2]
        body = {'graph_version': job['graph_version'], 'unit_ids': [parent]}
        endpoint = base + f'/builds/{job["job_id"]}/skips'
        assert client.post(endpoint, json=body).status_code == 409
        assert client.post(endpoint, json={**body, 'unit_ids': [unit['unit_id']]}).status_code == 200
        before = client.get(base + '/requests', params={'unit_id': parent}).json()['total']
        client.post(base + '/builds', json={'mode': 'resume', 'job_id': job['job_id']})
        completed = wait_job(client, novel)
        assert completed['available'] and not completed['coverage']['processing_complete']
        assert client.get(base + '/requests', params={'unit_id': parent}).json()['total'] == before
        assert client.get(base + '/requests', params={'unit_id': unit['unit_id']}).json()['total'] == unit['attempts']


def test_identity_skip_coverage_survives_restore_and_clean_rebuild_does_not_inherit_it(tmp_path, monkeypatch):
    failed, _ = stage_model('linking'); working, _ = stage_model('none'); broken = [True]
    app = app_with_model(tmp_path, monkeypatch, lambda schema, payload: (failed if broken[0] else working)(schema, payload))
    with TestClient(app) as client:
        novel = upload(client, TEXT); base = f'/api/novels/{novel}/graph'
        job = client.post(base + '/builds', json={'mode': 'start'}).json(); wait_job(client, novel, 'failed')
        unit = client.get(base + f'/builds/{job["job_id"]}/failures').json()['items'][0]
        body = {'graph_version': job['graph_version'], 'unit_ids': [unit['unit_id']]}
        assert client.post(base + f'/builds/{job["job_id"]}/skips', json=body).status_code == 200
        client.post(base + '/builds', json={'mode': 'resume', 'job_id': job['job_id']})
        partial = wait_job(client, novel)['active_version']
        broken[0] = False
        client.post(base + '/builds', json={'mode': 'rebuild'})
        full = wait_job(client, novel)
        assert full['coverage']['processing_complete']
        restored = client.post(base + f'/history/{partial}/restore', json={'version': full['active_version']})
        assert restored.status_code == 200
        coverage = client.get(base + '/coverage').json()
        assert coverage['source_complete'] and not coverage['processing_complete']
        assert coverage['skipped_by_phase'] == {'linking': 1}
        assert coverage['items'][0]['unit_id'] == unit['unit_id']
        assert client.post(base + '/builds', json={'mode': 'start'}).json()['coverage']['processing_complete'] is False


def test_legacy_resolution_skip_keeps_entities_separate_on_replay():
    from novel_agent.corpus.knowledge_graph.models import ResolutionDecision
    from novel_agent.corpus.knowledge_graph.resolution import resolve
    from novel_agent.corpus.knowledge_graph.stages import SKIPPED
    from test_graph_quality import Checkpoints, batch, entity
    records = Checkpoints()
    values = [batch('a', [entity('张三', 0)]), batch('b', [entity('张三', 100)])]
    result = resolve(values, 'v', lambda *_: ResolutionDecision(decision='ambiguous'), records, lambda _: None, batch_size=1)
    fingerprint, _ = records.records['resolve:1']
    records.records['resolve:1'] = (fingerprint, SKIPPED)
    replay = resolve(values, 'v', lambda *_: pytest.fail('skipped resolution called model'), records, lambda _: None, batch_size=1)
    assert replay == result and len(replay[0]) == 2
