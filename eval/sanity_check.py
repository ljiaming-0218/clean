"""复核测评指标是否因题目生成方式而虚高。

做三件事：
1. 统计 query 是否直接包含 source_label（标题泄漏）
2. 打印若干题的真实 Top3 块，人工看是否靠谱
3. 把相关块随机换成同数量的无关块，看指标是否塌到接近 0
"""
from __future__ import annotations

import json
import math
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FLY_ROOT = HERE.parent.parent / "Fly_Agent"
sys.path.insert(0, str(FLY_ROOT))

from rag.knowledge.config import load_settings  # noqa: E402
from rag.knowledge.embeddings import BGEClient  # noqa: E402
from rag.knowledge.milvus import MilvusIndex  # noqa: E402
from rag.knowledge.releases import active_release  # noqa: E402
from rag.knowledge.search import reciprocal_rank_fusion  # noqa: E402


def metrics(ranked, relevant, k=5):
    hits = [i for i, cid in enumerate(ranked[:k], 1) if cid in relevant]
    return {
        "hit": 1.0 if hits else 0.0,
        "recall": len(hits) / len(relevant) if relevant else 0.0,
        "mrr": 1.0 / hits[0] if hits else 0.0,
    }


def avg(rows):
    return {key: sum(r[key] for r in rows) / len(rows) for key in rows[0]}


def main():
    queries = [json.loads(x) for x in (HERE / "evalset.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    settings = load_settings()
    _, manifest, records, bm25 = active_release(settings)
    record_map = {r["chunk_id"]: r for r in records}
    all_ids = list(record_map)

    embedder = BGEClient(settings)
    try:
        vectors = embedder.encode([q["query"] for q in queries])
    finally:
        embedder.close()
    dense = MilvusIndex(settings)
    try:
        dense_all = [dense.search(manifest["collection"], v, limit=10) for v in vectors]
    finally:
        dense.close()

    leaked = sum(1 for q in queries if q["source_label"] in q["query"])
    print(f"标题泄漏：{leaked}/{len(queries)} = {leaked / len(queries):.1%} 的 query 直接包含 source_label")

    rng = random.Random(20261209)
    true_rows, fake_rows = [], []
    samples = []

    for idx, (q, dense_hits) in enumerate(zip(queries, dense_all)):
        bm_hits = bm25.search(q["query"], limit=10)
        ranked = [h["chunk_id"] for h in reciprocal_rank_fusion(
            {"bm25": bm_hits, "dense": dense_hits}, limit=10)]
        true = set(q["relevant_chunk_ids"])

        # 负对照：从其他章节抽同数量无关块当“相关块”
        candidates = [cid for cid in all_ids
                      if cid not in true and record_map[cid]["chapter"] != q["chapter"]]
        fake = set(rng.sample(candidates, min(len(true), len(candidates))))

        true_rows.append(metrics(ranked, true, 5))
        fake_rows.append(metrics(ranked, fake, 5))

        if idx in (0, 4, 16, 36, 60):
            samples.append({
                "qid": q["qid"], "query": q["query"], "chapter": q["chapter"],
                "true_related": sorted(true)[:4],
                "top3": [
                    {"chunk_id": cid, "chapter": record_map[cid]["chapter"],
                     "source_label": record_map[cid].get("source_label"),
                     "hit": cid in true}
                    for cid in ranked[:3]
                ],
            })

    print("\n真实相关块：", avg(true_rows))
    print("随机无关块（负对照）：", avg(fake_rows))
    print("\n抽样 Top3：")
    for sample in samples:
        print(f"\n[{sample['qid']}] {sample['query']}")
        print(f"  章节={sample['chapter']} 真实相关块示例={sample['true_related']}")
        for rank, hit in enumerate(sample["top3"], 1):
            print(f"  Top{rank}: {hit['chunk_id']} | {hit['chapter']} | {hit['source_label']} | 命中={hit['hit']}")


if __name__ == "__main__":
    main()
