"""Model-free end-to-end build benchmark with fixed simulated request latency.

Run: python -X utf8 scripts/benchmark_graph_concurrency.py
Only generated files below tmp/ are written. No network requests are made.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from novel_agent.corpus.knowledge_graph.extraction import windows
from novel_agent.corpus.knowledge_graph.service import KnowledgeGraphService
from novel_agent.corpus.repository import NovelCorpus


class DelayedModel:
    def __init__(self, delay):
        self.delay = delay

    def with_structured_output(self, schema, **kwargs):
        def invoke(messages):
            time.sleep(self.delay)
            payload = json.loads(messages[1].content)
            for segment in payload["segments"]:
                match = re.search(r"人物[甲乙丙丁戊己庚辛]", segment["text"])
                if match:
                    return {"entities": [{"id": "e", "name": match.group(),
                                          "type": "person", "segment": segment["id"]}]}
            return {}

        return SimpleNamespace(invoke=invoke)


def run(root, workers, delay):
    root.mkdir(parents=True)
    source = root / "source.txt"
    source.write_text("\n".join(
        f"第{round_no * 8 + index + 1}章 散步\n{name}走过山路。" + "山路悠长，风吹过树梢。" * 40
        for round_no in range(4) for index, name in enumerate(f"人物{x}" for x in "甲乙丙丁戊己庚辛")),
        encoding="utf-8")
    corpus = NovelCorpus.from_path(source)
    item = SimpleNamespace(novel_id="benchmark", corpus=corpus,
                           source_hash=hashlib.sha256(source.read_bytes()).hexdigest())
    novels = SimpleNamespace(get=lambda _: item, list=lambda: [item])
    service = KnowledgeGraphService(root, novels, model_factory=lambda: DelayedModel(delay))
    with patch.dict(os.environ, {"OPENAI_API_KEY": "benchmark-no-network",
                    "NOVEL_AGENT_GRAPH_EXTRACTION_CONCURRENCY": str(workers)}):
        service.open()
        try:
            service.build(item.novel_id)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                job = service.storage.job(item.novel_id)
                if job["status"] in {"completed", "failed"}:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("benchmark build timed out")
        finally:
            service.close()
        result = service.status(item.novel_id)
        assert result["job"]["status"] == "completed", result["job"]
        job = result["job"]
    assert job["usage"]["request_count"] == len(windows(corpus))
    assert set(job["phase_model_seconds"]) == {"extracting"}
    with service.storage.connect() as db:
        input_bytes, output_bytes = db.execute("""
            SELECT SUM(length(CAST(request.content_json AS BLOB))),
                   SUM(length(CAST(response.content_json AS BLOB)))
            FROM graph_attempt_content a JOIN graph_payloads request ON a.request_hash=request.hash
            JOIN graph_payloads response ON a.response_hash=response.hash
            """).fetchone()
    return {"workers": workers, "elapsed_seconds": job["elapsed_seconds"],
            "phase_seconds": job["phase_elapsed_seconds"], "model_seconds": job["phase_model_seconds"],
            "requests": job["usage"]["request_count"], "counts": result["counts"],
            "serialized_input_bytes": input_bytes, "serialized_output_bytes": output_bytes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay", type=float, default=0.15)
    args = parser.parse_args()
    if not 0.05 <= args.delay <= 1:
        parser.error("--delay must be between 0.05 and 1 second")
    root = Path(__file__).resolve().parents[1] / "tmp" / f"graph-concurrency-{uuid.uuid4().hex[:8]}"
    serial = run(root / "serial", 1, args.delay)
    concurrent = run(root / "concurrent", 4, args.delay)
    assert serial["requests"] == concurrent["requests"]
    assert serial["counts"] == concurrent["counts"]
    report = {"fixture": "8 independent names, 4 occurrences each, fixed model latency; no network",
              "delay_seconds": args.delay, "serial": serial, "concurrent": concurrent,
              "total_speedup": serial["elapsed_seconds"] / concurrent["elapsed_seconds"]}
    report_path = root / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"report": str(report_path), **report}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
