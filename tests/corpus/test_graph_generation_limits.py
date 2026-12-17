from __future__ import annotations

from collections import Counter

import pytest
from fastapi.testclient import TestClient

from novel_agent.corpus.knowledge_graph.extraction import MIN_SPLIT_CHARS, WINDOW_CHARS, split_window, windows
from novel_agent.corpus.repository import NovelCorpus
from test_graph_recovery import ProviderError, app_with_model
from test_knowledge_graph import upload, wait_job


def test_sections_are_covered_once_and_offsets_remain_in_original_chunks(tmp_path):
    path = tmp_path / "long.txt"
    path.write_text("第一章 长路\n\n" + "张三在山路上缓慢前行。\n" * 1100, encoding="utf-8")
    corpus = NovelCorpus.from_path(path)
    coverage = Counter()
    for window in windows(corpus):
        assert window.end - window.start <= WINDOW_CHARS
        for segment in window.segments:
            chunk = corpus.get_chunk(segment.chunk_id)
            assert chunk.start_char <= segment.start < segment.end <= chunk.end_char
            coverage.update(range(segment.start, segment.end))
    expected = {i for chunk in corpus.document.chunks for i in range(chunk.start_char, chunk.end_char)}
    assert set(coverage) == expected and max(coverage.values()) == 1


@pytest.mark.parametrize("limit_code", ["context_length_exceeded", "output"])
def test_capacity_split_only_requests_children_and_checkpoints_results(tmp_path, monkeypatch, limit_code):
    calls = []

    def request(schema, payload):
        length = sum(len(segment["text"]) for segment in payload["segments"])
        calls.append(length)
        if length > 1500:
            if limit_code == "output":
                return {"raw": type("Raw", (), {"response_metadata": {"finish_reason": "length"}})(),
                        "parsed": None, "parsing_error": None}
            raise ProviderError(400, limit_code)
        return {}

    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        text = "第一章 长路\n\n" + "张三在山路上缓慢前行。" * 235
        novel_id = upload(client, text)
        corpus = app.state.novels.get(novel_id).corpus
        root = windows(corpus)[0]
        left, right = split_window(root)
        assert all(child.end - child.start >= MIN_SPLIT_CHARS for child in (left, right))
        base = f"/api/novels/{novel_id}/graph"
        client.post(base + "/builds", json={"mode": "start"})
        status = wait_job(client, novel_id)
        assert calls[0] > 1500 and all(length <= 1500 for length in calls[1:])
        assert status["job"]["extraction"]["completed"] == len(windows(corpus)) + 1
        assert status["job"]["usage"]["request_count"] == len(windows(corpus)) + 2
        with app.state.knowledge_graph.storage.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM graph_units WHERE status='split'").fetchone()[0] == 1


def test_successful_model_output_is_reused_after_local_processing_failure(tmp_path, monkeypatch):
    from novel_agent.corpus.knowledge_graph import service

    calls = []
    def request(schema, payload):
        calls.append(payload)
        return {}

    def fail_processing(*args):
        raise ValueError("local error after successful model call")

    app = app_with_model(tmp_path, monkeypatch, request)
    with TestClient(app) as client:
        novel_id = upload(client, "张三在山路上缓慢前行。")
        base = f"/api/novels/{novel_id}/graph"
        with monkeypatch.context() as patch:
            patch.setattr(service, "validate_batch", fail_processing)
            job = client.post(base + "/builds", json={"mode": "start"}).json()
            failed = wait_job(client, novel_id, "failed")
            assert failed["job"]["error_code"] == "graph_extraction_processing_failed"
            assert failed["job"]["extraction"]["cached"] == 1
        client.post(base + "/builds", json={"mode": "resume", "job_id": job["job_id"]})
        assert wait_job(client, novel_id)["job"]["extraction"]["completed"] == 1
        assert len(calls) == 1
