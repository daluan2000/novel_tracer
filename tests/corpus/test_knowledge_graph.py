from __future__ import annotations

import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from novel_agent.agent.tools import build_tools
from novel_agent.corpus.knowledge_graph.extraction import assemble, validate_batch, windows
from novel_agent.corpus.knowledge_graph.models import GraphError, IndexBatch
from novel_agent.corpus.knowledge_graph.storage import GraphStorage, SCHEMA_VERSION
from novel_agent.corpus.repository import NovelCorpus
from novel_agent.runtime.config import EmbeddingConfig
from novel_agent.web.app import create_app


TEXT = ("第一章 拜师\n\n张三拜李四为师。张三又名阿三。李四持有青云剑。"
        + "山路悠长，风吹过树梢。" * 35
        + "\n第二章 重逢\n\n张三与李四再度相遇。"
        + "山路悠长，风吹过树梢。" * 35)


def sample_batch(payload):
    segments = payload["segments"]

    def segment_for(text):
        return next((segment["id"] for segment in segments if text in segment["text"]), None)

    entities = [{"id": str(i), "name": name, "type": kind, "segment": segment}
                for i, (name, kind) in enumerate((("张三", "person"), ("李四", "person"), ("青云剑", "item")), 1)
                if (segment := segment_for(name)) is not None]
    alias_segment = segment_for("张三又名阿三。")
    if alias_segment is not None:
        entities[0]["aliases"] = [{"name": "阿三", "segment": alias_segment}]
    relations = [{"source": source, "target": target, "type": kind, "segment": segment}
                 for source, target, kind, text in (("1", "2", "disciple_of", "张三拜李四为师。"),
                                                    ("2", "3", "possesses", "李四持有青云剑。"))
                 if (segment := segment_for(text)) is not None]
    return {"entities": entities, "relations": relations}


class ScriptModel:
    def __init__(self):
        self.calls = []
        self.fail_at = None
        self.fail_from = None
        self.entered = threading.Event()
        self.release = None

    def with_structured_output(self, schema, **kwargs):
        assert kwargs == {"method": "function_calling", "include_raw": True}

        def invoke(messages):
            payload = json.loads(messages[1].content)
            self.calls.append((schema.__name__, payload))
            assert schema is IndexBatch
            if self.release:
                self.entered.set()
                assert self.release.wait(5)
            if self.fail_at == len(self.calls) or (self.fail_from is not None and len(self.calls) >= self.fail_from):
                raise TimeoutError("provider-secret-must-not-leak")
            return sample_batch(payload)

        return SimpleNamespace(invoke=invoke)


def upload(client, text=TEXT):
    response = client.post("/api/novels", files={"file": ("sample.txt", text.encode(), "text/plain")})
    assert response.status_code == 201
    return response.json()["novel_id"]


def wait_job(client, novel_id, expected="completed"):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = client.get(f"/api/novels/{novel_id}/graph/status").json()
        if status["job"] and status["job"]["status"] == expected:
            return status
        if status["job"] and status["job"]["status"] == "failed" and expected != "failed":
            pytest.fail(str(status))
        time.sleep(0.01)
    pytest.fail(f"Job did not reach {expected}: {status}")


@pytest.fixture
def indexed_book(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    model = ScriptModel()
    with TestClient(create_app(data_root=tmp_path, graph_model_factory=lambda: model)) as client:
        novel_id = upload(client)
        base = f"/api/novels/{novel_id}"
        assert client.post(base + "/graph/builds", json={"mode": "start"}).status_code == 202
        status = wait_job(client, novel_id)
        yield client, novel_id, base, model, status


def test_shared_retrieval_builds_once_per_batch_and_locates_alias_in_other_chapter(indexed_book):
    client, novel_id, base, model, status = indexed_book
    book = client.app.state.novels.get(novel_id)
    corpus = book.corpus
    sections = corpus.document.sections
    assert len(model.calls) == len(windows(corpus)) == 2
    assert status["job"]["usage"]["request_count"] == 2
    assert set(status["job"]["phase_model_seconds"]) == {"extracting"}
    assert status["counts"] == {"entity_count": 3, "relation_count": 2}

    second = sections[1].section_id
    assert client.get(base + "/search", params={"q": "阿三", "startChapterId": f"{novel_id}:{second}"}).json()[0]["sources"] == ["graph"]
    hits = client.get(base + "/search", params={"q": "阿三", "endChapterId": f"{novel_id}:{second}"}).json()
    assert all("graph" in hit["sources"] for hit in hits)
    assert any("张三与李四再度相遇" in hit["snippet"] for hit in hits)
    assert corpus.search("阿三", start_section_id=second) == []

    reader = client.app.state.knowledge_graph.capture(novel_id)
    tools = {tool.name: tool for tool in build_tools(corpus, graph_reader=reader)}
    assert set(tools) == {"get_book_structure", "search_novel", "read_context", "read_section"}
    hits = json.loads(tools["search_novel"].invoke({"keyword": "阿三", "start_section_id": second}))
    assert hits[0]["sources"] == ["graph"] and hits[0]["section_id"] == second
    assert corpus.validate_quote(hits[0]["chunk_id"], hits[0]["snippet"])
    assert client.post(base + "/graph/builds", json={"mode": "start"}).json()["cache_hit"]


def test_graph_path_edges_point_to_original_text(indexed_book):
    client, novel_id, base, _, _ = indexed_book
    reader = client.app.state.knowledge_graph.capture(novel_id)
    source = reader.search("阿三")["items"][0]
    target = reader.search("青云剑")["items"][0]
    result = reader.paths(source["id"], target["id"])
    assert {edge["type"] for edge in result["edges"]} == {"disciple_of", "possesses"}
    assert len(result["paths"]) == 1
    for edge in result["edges"]:
        span = reader.evidence(edge["id"])["items"][0]["spans"][0]
        corpus = client.app.state.novels.get(novel_id).corpus
        assert corpus.validate_quote(span["chunk_id"], span["quote"])
        with reader.storage.connect() as db:
            stored = json.loads(db.execute("SELECT payload FROM graph_evidence_spans").fetchone()[0])
            assert set(stored) == {"chunk_id", "section_order", "start_char", "end_char"}

    result = client.get(base + "/search", params={"q": "阿三和青云剑有何关系"}).json()
    assert result[0]["sources"] == ["keyword", "graph"]
    assert "李四持有青云剑" in result[0]["snippet"]


def test_relation_type_can_find_text_without_a_name_match(indexed_book):
    client, _, base, _, _ = indexed_book
    hits = client.get(base + "/search", params={"q": "谁是谁的师父"}).json()
    assert hits[0]["sources"] == ["graph"]
    assert "张三拜李四为师" in hits[0]["snippet"]


def test_all_search_channels_share_ranking_and_fallback(indexed_book, monkeypatch, tmp_path):
    client, novel_id, base, _, _ = indexed_book
    corpus = client.app.state.novels.get(novel_id).corpus

    class Embeddings:
        failed = False

        def embed_documents(self, texts):
            return [[1.0, 0.0] if "拜李四为师" in text else [0.0, 1.0] for text in texts]

        def embed_query(self, query):
            if self.failed:
                raise TimeoutError("embedding down")
            return [1.0, 0.0]

    provider = Embeddings()
    monkeypatch.setattr("novel_agent.corpus.repository.create_embedding_provider", lambda _: provider)
    config = EmbeddingConfig("test-vector", "test-key")
    generation = corpus.prepare_dense_index(config)
    assert corpus.build_dense_index(config, tmp_path / "dense", generation)
    first = corpus.document.sections[0].section_id
    hit = client.get(base + "/search", params={"q": "张三", "endChapterId": f"{novel_id}:{first}"}).json()[0]
    assert hit["sources"] == ["keyword", "vector", "graph"] and hit["section_id"] == first
    provider.failed = True
    hits = client.get(base + "/search", params={"q": "张三 拜师"}).json()
    assert hits[0]["sources"] == ["keyword", "graph"]


def test_unique_alias_remaps_relationships_but_conflicts_keep_entities_separate(tmp_path):
    source = tmp_path / "book.txt"
    source.write_text("张三又名阿三。李四也叫阿三。阿三拜王五为师。", encoding="utf-8")
    corpus = NovelCorpus.from_path(source)
    window = windows(corpus)[0]
    response = {"entities": [
        {"id": "1", "name": "张三", "type": "person", "segment": 1, "aliases": [{"name": "阿三", "segment": 1}]},
        {"id": "2", "name": "王五", "type": "person", "segment": 1},
        {"id": "3", "name": "阿三", "type": "person", "segment": 1},
    ], "relations": [{"source": "3", "target": "2", "type": "disciple_of", "segment": 1}]}
    entities, edges = assemble([validate_batch(corpus, window, IndexBatch.model_validate(response))])
    assert {entity["name"] for entity in entities} == {"张三", "王五"}
    assert edges[0]["source"] == next(entity["id"] for entity in entities if entity["name"] == "张三")
    response["entities"].append({"id": "4", "name": "李四", "type": "person", "segment": 1,
                                 "aliases": [{"name": "阿三", "segment": 1}]})
    entities, edges = assemble([validate_batch(corpus, window, IndexBatch.model_validate(response))])
    assert {entity["name"] for entity in entities} == {"张三", "李四", "阿三", "王五"}
    assert edges[0]["source"] == next(entity["id"] for entity in entities if entity["name"] == "阿三")


def test_validation_keeps_grounded_aliases_and_rejects_bad_locations(tmp_path):
    path = tmp_path / "book.txt"
    path.write_text(TEXT, encoding="utf-8")
    corpus = NovelCorpus.from_path(path)
    window = windows(corpus)[0]
    payload = sample_batch(window.payload(corpus))
    payload["entities"][0]["aliases"].append({"name": "虚构别名", "segment": 1})
    payload["entities"].append({"name": "虚构人物", "id": "4", "type": "person", "segment": 1})
    payload["relations"].append({"source": "3", "target": "2", "type": "disciple_of", "segment": 1})
    payload["relations"].append({"source": "1", "target": "2", "type": "disciple_of", "segment": 999})
    validated = validate_batch(corpus, window, IndexBatch.model_validate(payload))
    assert validated["rejected"] == {"entities": 1, "aliases": 1, "relations": 2}
    entities, relations = assemble([validated, validated])
    assert len(relations) == 2 and all(len(edge["groups"]) == 1 for edge in relations)
    assert [e["aliases"] for e in entities if e["name"] == "张三"] == [["阿三"]]


@pytest.mark.parametrize("legacy", [1, 5, 7])
def test_upgrade_removes_old_graph_but_keeps_other_book_data(tmp_path, monkeypatch, legacy):
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    app = create_app(data_root=tmp_path)
    with TestClient(app) as client:
        novel_id = upload(client)
        base = f"/api/novels/{novel_id}"
        conversation = client.post("/api/conversations", json={"novel_id": novel_id})
        assert conversation.status_code == 201
        conversation_id = conversation.json()["conversation_id"]
    storage = app.state.knowledge_graph.storage
    with sqlite3.connect(storage.path) as db:
        db.execute(f"PRAGMA user_version={legacy}")
        db.execute("CREATE TABLE graph_identity_decisions(payload TEXT)")
        db.execute("INSERT INTO graph_identity_decisions VALUES ('old graph data')")
        db.execute("INSERT INTO graph_versions(version,novel_id,state,fingerprint,source_identity,model_identity,created_at) "
                   "VALUES ('old',?,'published','old','{}','{}','2025-01-01')", (novel_id,))
        db.execute("INSERT INTO graph_novels VALUES (?, 'old')", (novel_id,))
    vector_cache = tmp_path / "indexes" / "cached-model"
    vector_cache.mkdir(parents=True, exist_ok=True)
    (vector_cache / "metadata.json").write_text("retained", encoding="utf-8")
    with TestClient(create_app(data_root=tmp_path)) as client:
        assert not client.get(base + "/graph/status").json()["available"]
        assert client.get(base + "/search", params={"q": "张三"}).json()
        assert any(row["conversation_id"] == conversation_id for row in client.get(base + "/conversations").json()["items"])
        assert (vector_cache / "metadata.json").read_text(encoding="utf-8") == "retained"
        with client.app.state.knowledge_graph.storage.connect() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert db.execute("SELECT COUNT(*) FROM graph_versions").fetchone()[0] == 0
            assert db.execute("SELECT name FROM sqlite_schema WHERE name='graph_identity_decisions'").fetchone() is None


def test_graph_failure_preserves_text_search(indexed_book, monkeypatch):
    client, _, base, _, _ = indexed_book

    class BrokenGraph:
        def retrieval_locations(self, *_):
            raise sqlite3.OperationalError("test database error")

    monkeypatch.setattr(client.app.state.knowledge_graph, "capture", lambda _: BrokenGraph())
    hits = client.get(base + "/search", params={"q": "张三"}).json()
    assert hits[0]["sources"] == ["keyword"]


def test_process_lock_is_exclusive(tmp_path):
    storage = GraphStorage(tmp_path)
    storage.open()
    try:
        with pytest.raises(GraphError) as error:
            GraphStorage(tmp_path).open()
        assert error.value.code == "graph_process_busy"
    finally:
        storage.close()
