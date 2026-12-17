from __future__ import annotations

import copy
import uuid

import pytest

from pydantic import ValidationError
from fastapi.testclient import TestClient

from novel_agent.corpus.knowledge_graph.models import GraphError, MergeEntitiesRequest
from novel_agent.corpus.knowledge_graph.revisions import GraphRevisions, load_snapshot, merge_entities_snapshot
from novel_agent.corpus.knowledge_graph.storage import GraphStorage, encode, now
from novel_agent.web.app import create_app
from test_knowledge_graph import ScriptModel, upload, wait_job

IDENTITY = {"source_hash": "book", "parser": "1", "mapping": "same"}


def span(name, start):
    return {"start_char": start, "end_char": start + len(name), "quote": name,
            "section_id": "s", "section_order": 0, "start_line": 1, "end_line": 1, "chunk_id": "c"}


def seed(storage, *, variant=None, identity=IDENTITY, apply=False, novel="n"):
    version, job = uuid.uuid4().hex, uuid.uuid4().hex
    revisions = GraphRevisions(storage)
    entities = {name: {"id": version + name, "name": name, "type": "item" if name == "剑" else "person",
                       "aliases": [name + "别名"],
                       "mentions": [span(name, position)]}
                for name, position in (("甲", 0), ("乙", 10), ("丙", 20), ("丁", 30), ("剑", 40))}
    entities["甲"]["mentions"].append(span("甲", 2))
    if variant == "missing":
        entities["甲"]["mentions"].pop()
    if variant == "split":
        entities["另甲"] = {**copy.deepcopy(entities["甲"]), "id": version + "另甲", "mentions": [entities["甲"]["mentions"].pop()]}
    if variant == "outsider":
        entities["甲"]["mentions"].extend(entities["丙"]["mentions"])
        del entities["丙"]
    edges = []
    if variant != "outsider":
        for index, (left, right) in enumerate([("甲", "丙"), ("乙", "丙"), ("甲", "乙"), ("乙", "剑")]):
            source, target = sorted((entities[left]["id"], entities[right]["id"]))
            edges.append({"id": version + str(index), "source": source, "target": target,
                          "type": "related", "groups": [[span("证据", 100 + index * 10)]]})
    bundle = {"entities": {e["id"]: e for e in entities.values()}, "relations": edges}
    if variant == "satisfied":
        merge_entities_snapshot(bundle, [entities["甲"]["id"], entities["乙"]["id"]], entities["乙"]["id"], version, "乙")
    with storage.connect() as db:
        db.execute("INSERT INTO graph_versions VALUES(?,?,'staging','f',?,'{}',?,NULL,'{}')", (version, novel, encode(identity), now()))
        db.execute("INSERT INTO graph_jobs(job_id,novel_id,version,status,created_at,updated_at) VALUES(?,?,?,'building',?,?)", (job, novel, version, now(), now()))
        revisions.capture_build(db, novel, version)
    storage.materialize(version, list(bundle["entities"].values()), bundle["relations"])
    if apply:
        revisions.apply_to_build(version, identity)
    storage.publish(novel, version, job)
    return version, entities


@pytest.fixture
def graph(tmp_path):
    storage = GraphStorage(tmp_path)
    storage.open()
    try:
        version, entities = seed(storage)
        yield storage, GraphRevisions(storage), version, entities
    finally:
        storage.close()


def snapshot(storage, version):
    with storage.connect() as db:
        return load_snapshot(db, version)


def merge_body(version, entities, source="甲", target="乙", **extra):
    return MergeEntitiesRequest(version=version, entity_ids=[entities[source]["id"], entities[target]["id"]],
                                canonical_name=target, **extra)


def test_merge_updates_all_references_evidence_and_keeps_original_snapshot(graph):
    storage, revisions, version, entities = graph
    original = snapshot(storage, version)
    body = merge_body(version, entities)
    preview = revisions.merge("n", body, IDENTITY, preview=True)
    assert preview["relation_count_before"] == 4 and preview["relation_count_after"] == 2
    assert preview["self_relations_removed"] == 1
    assert preview["target"]["mention_count_before"] == 1
    assert storage.active("n") == version and revisions.history("n", IDENTITY)["total"] == 1
    result = revisions.merge("n", body, IDENTITY)
    merged = snapshot(storage, result["graph_version"])
    target = merged["entities"][entities["乙"]["id"]]
    assert len(target["mentions"]) == 3 and "甲" in target["aliases"]
    assert sorted(len(e["groups"]) for e in merged["relations"]) == [1, 2]
    assert snapshot(storage, version) == original
    with storage.connect() as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM graph_jobs").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM graph_attempts").fetchone()[0] == 0


def test_multi_step_restore_keeps_branches_and_controls_future_rebuilds(graph):
    storage, revisions, original, entities = graph
    first = revisions.merge("n", merge_body(original, entities), IDENTITY)["graph_version"]
    second = revisions.merge("n", merge_body(first, entities, "丁"), IDENTITY)["graph_version"]
    rebuilt, _ = seed(storage, apply=True)
    assert len(snapshot(storage, rebuilt)["entities"]) == 3
    restored = revisions.restore("n", rebuilt, original, IDENTITY)["graph_version"]
    assert snapshot(storage, restored) == snapshot(storage, original)
    assert revisions.corrections("n", restored)["items"] == []
    rebuilt_again, _ = seed(storage, apply=True)
    assert len(snapshot(storage, rebuilt_again)["entities"]) == 5
    branch = revisions.restore("n", rebuilt_again, first, IDENTITY)["graph_version"]
    assert len(revisions.corrections("n", branch)["items"]) == 1
    branch_build, _ = seed(storage, apply=True)
    assert len(snapshot(storage, branch_build)["entities"]) == 4
    history = revisions.history("n", IDENTITY, limit=3)
    assert history["total"] == 8 and len(history["items"]) == 3
    assert revisions.history("n", IDENTITY, offset=3)["items"]
    assert revisions.restore("n", branch_build, second, IDENTITY)["graph_version"]


def batch_body(version, entities, names=("甲", "乙", "丁"), canonical_name="人工确定的名称"):
    return MergeEntitiesRequest(version=version, entity_ids=[entities[name]["id"] for name in names], canonical_name=canonical_name)


def test_batch_merge_with_entered_name_is_one_reversible_revision(graph):
    storage, revisions, original, entities = graph
    before = snapshot(storage, original)
    body = batch_body(original, entities, canonical_name="  人工确定的名称  ")
    preview = revisions.merge("n", body, IDENTITY, preview=True)
    assert [e["name"] for e in preview["entities"]] == ["甲", "乙", "丁"]
    assert preview["target"]["name"] == "人工确定的名称"
    assert preview["target"]["mention_count"] == 4
    assert preview["relation_count_before"] == 4 and preview["relation_count_after"] == 2
    assert storage.active("n") == original
    merged = revisions.merge("n", body, IDENTITY)["graph_version"]
    result = snapshot(storage, merged)
    assert len(result["entities"]) == 3
    target = next(e for e in result["entities"].values() if e["name"] == "人工确定的名称")
    assert {"甲", "乙", "丁"} <= set(target["aliases"])
    assert {m["start_char"] for m in target["mentions"]} == {0, 2, 10, 30}
    assert len(revisions.corrections("n", merged)["items"]) == 1
    assert revisions.history("n", IDENTITY)["total"] == 2
    assert snapshot(storage, original) == before
    restored = revisions.restore("n", merged, original, IDENTITY)["graph_version"]
    assert snapshot(storage, restored) == before
    assert revisions.corrections("n", restored)["items"] == []


@pytest.mark.parametrize("variant,status", [(None, "applied"), ("satisfied", "applied"),
    ("missing", "pending"), ("split", "pending"), ("outsider", "pending")])
def test_batch_rebuild_replays_whole_group_or_keeps_whole_group_pending(graph, variant, status):
    storage, revisions, original, entities = graph
    revisions.merge("n", batch_body(original, entities), IDENTITY)
    rebuilt, fresh = seed(storage, variant=variant, apply=True)
    rules = revisions.corrections("n", rebuilt)["items"]
    assert len(rules) == 1 and rules[0]["status"] == status
    result = snapshot(storage, rebuilt)
    if status == "applied":
        combined = next(e for e in result["entities"].values() if e["name"] == "人工确定的名称")
        assert len(combined["mentions"]) == 4
        assert {"甲", "乙", "丁"} <= set(combined["aliases"])
    else:
        # A failure in any member must not partially merge the remaining members.
        assert fresh["丁"]["id"] in result["entities"]
        assert fresh["乙"]["id"] in result["entities"]
        assert not any(e["name"] == "人工确定的名称" for e in result["entities"].values())


@pytest.mark.parametrize("extra", [
    {"entity_ids": ["a"]}, {"entity_ids": ["a", "a"]}, {"entity_ids": ["a", "b"], "canonical_name": "   "},
    {"entity_ids": ["a", "b"], "canonical_name": "长" * 101}, {"entity_ids": ["a", ""], "canonical_name": "名"},
    {"entity_ids": ["a", "b"], "source_id": "a"},
])
def test_batch_request_validation(extra):
    with pytest.raises(ValidationError):
        MergeEntitiesRequest.model_validate({"version": "v", "canonical_name": "新名称", **extra})


def test_batch_rejects_invalid_members_without_publishing_or_applying_any_change(graph):
    storage, revisions, original, entities = graph
    before = snapshot(storage, original)
    for body in (batch_body(original, entities, names=("甲", "乙", "剑")),
                 MergeEntitiesRequest(version=original, entity_ids=[entities["甲"]["id"], entities["乙"]["id"], "missing"], canonical_name="新名")):
        with pytest.raises(GraphError):
            revisions.merge("n", body, IDENTITY)
        assert snapshot(storage, original) == before
        assert storage.active("n") == original and revisions.history("n", IDENTITY)["total"] == 1


@pytest.mark.parametrize("variant,status", [(None, "applied"), ("satisfied", "satisfied"),
    ("missing", "pending"), ("split", "pending"), ("outsider", "pending")])
def test_rebuild_matches_source_mentions_and_exposes_conflicts(graph, variant, status):
    storage, revisions, version, entities = graph
    revisions.merge("n", merge_body(version, entities), IDENTITY)
    rebuilt, fresh = seed(storage, variant=variant, apply=True)
    rule = revisions.corrections("n", rebuilt)["items"][0]
    assert rule["status"] == status
    if status == "applied":
        assert fresh["甲"]["id"] not in snapshot(storage, rebuilt)["entities"]
        assert rule["reason"] is None
    elif status == "pending":
        assert rule["reason"]
        assert fresh["甲"]["id"] in snapshot(storage, rebuilt)["entities"]


def test_pending_correction_can_be_skipped_or_replaced_and_wrong_source_is_not_replayed(graph):
    storage, revisions, version, entities = graph
    revisions.merge("n", merge_body(version, entities), IDENTITY)
    rebuilt, fresh = seed(storage, variant="split", apply=True)
    rule = revisions.corrections("n", rebuilt)["items"][0]
    skipped = revisions.skip("n", rebuilt, rule["id"], IDENTITY)["graph_version"]
    assert revisions.corrections("n", skipped)["items"][0]["status"] == "skipped"
    replaced = revisions.merge("n", merge_body(skipped, fresh, replaces_correction_id=rule["id"]), IDENTITY)["graph_version"]
    rules = revisions.corrections("n", replaced)["items"]
    assert len(rules) == 1 and rules[0]["id"] != rule["id"] and rules[0]["status"] == "applied"
    changed_identity = {**IDENTITY, "mapping": "different"}
    incompatible, _ = seed(storage, identity=changed_identity, apply=True)
    assert revisions.corrections("n", incompatible)["items"][0]["status"] == "pending"
    with pytest.raises(GraphError, match="正文"):
        revisions.restore("n", incompatible, version, changed_identity)


def test_merge_guards_and_transaction_rollback(graph, monkeypatch):
    storage, revisions, version, entities = graph
    for body, code in [(merge_body(version, entities, "甲", "剑"), "graph_invalid_merge"),
                       (MergeEntitiesRequest(version=version, entity_ids=["missing", entities["乙"]["id"]],
                                             canonical_name="乙"), "graph_object_not_found")]:
        with pytest.raises(GraphError) as error:
            revisions.merge("n", body, IDENTITY)
        assert error.value.code == code
    with pytest.raises(GraphError) as error:
        revisions.merge("other", merge_body(version, entities), IDENTITY)
    assert error.value.code == "graph_version_changed"
    other, _ = seed(storage)
    with pytest.raises(GraphError) as error:
        revisions.merge("n", merge_body(version, entities), IDENTITY)
    assert error.value.code == "graph_version_changed"
    restored = revisions.restore("n", other, version, IDENTITY)["graph_version"]
    original_materialize = storage.materialize_in
    def broken(*args):
        original_materialize(*args)
        raise RuntimeError("transaction fails after materialization")
    monkeypatch.setattr(storage, "materialize_in", broken)
    count = revisions.history("n", IDENTITY)["total"]
    with pytest.raises(RuntimeError):
        revisions.merge("n", merge_body(restored, entities), IDENTITY)
    assert storage.active("n") == restored
    with storage.connect() as db:
        assert db.execute("SELECT count(*) FROM graph_versions").fetchone()[0] == count
        db.execute("UPDATE graph_jobs SET status='queued' WHERE version=?", (version,))
    with pytest.raises(GraphError) as error:
        revisions.merge("n", merge_body(restored, entities), IDENTITY, preview=True)
    assert error.value.code == "graph_job_conflict"


def test_http_merge_rebuild_restore_restart_and_old_agent_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    model = ScriptModel()
    root = tmp_path / "runtime"
    with TestClient(create_app(data_root=root, graph_model_factory=lambda: model)) as client:
        novel = upload(client)
        base = f"/api/novels/{novel}/graph"
        client.post(base + "/builds", json={"mode": "start"})
        initial_status = wait_job(client, novel)
        original = initial_status["active_version"]
        reader = client.app.state.knowledge_graph.capture(novel)
        left = reader.search("张三")["items"][0]["id"]
        right = reader.search("李四")["items"][0]["id"]
        body = {"version": original, "entity_ids": [left, right], "canonical_name": "人工合并人物"}
        assert client.post(base + "/merges/preview", json=body).status_code == 200
        calls = len(model.calls)
        merged = client.post(base + "/merges", json=body)
        assert merged.status_code == 200
        merged_version = merged.json()["graph_version"]
        assert len(model.calls) == calls
        status = client.get(base + "/status").json()
        assert status["counts"]["entity_count"] == 2
        assert status["job"]["usage"] == initial_status["job"]["usage"]
        assert status["revision"]["operation"] == "merge"
        assert reader.search("张三")["items"][0]["id"] == left
        assert client.get(base + "/entities", params={"version": original, "q": "张三"}).status_code == 409
        assert client.post(base + "/merges", json=body).status_code == 409
        client.post(base + "/builds", json={"mode": "rebuild"})
        rebuilt = wait_job(client, novel)["active_version"]
        assert rebuilt != merged_version
        assert client.get(base + "/status").json()["counts"]["entity_count"] == 2
        assert client.get(base + "/corrections", params={"version": rebuilt}).json()["items"][0]["status"] == "applied"
        restore = client.post(base + f"/history/{original}/restore", json={"version": rebuilt})
        assert restore.status_code == 200
        assert restore.json()["graph_version"] != original
        assert client.get(base + "/status").json()["counts"]["entity_count"] == 3
        client.post(base + "/builds", json={"mode": "rebuild"})
        final = wait_job(client, novel)["active_version"]
        assert client.get(base + "/status").json()["counts"]["entity_count"] == 3
        assert client.get(base + "/history").json()["total"] == 5
    with TestClient(create_app(data_root=root, graph_model_factory=lambda: model)) as client:
        assert client.get(base + "/status").json()["active_version"] == final
        assert client.get(base + "/history").json()["total"] == 5
        assert client.post(base + f"/history/{merged_version}/restore", json={"version": final}).status_code == 200
        assert client.get(base + "/status").json()["counts"]["entity_count"] == 2
