"""对正式库活动版本跑 BM25 / 向量 / 混合检索测评，输出召回率等指标。

用法：
    python D:/work/clean/eval/evaluate.py

产物：
    eval/metrics.json   明细指标
    eval/report.md      可读报告
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parent
FLY_ROOT = WORKSPACE.parent / "Fly_Agent"
sys.path.insert(0, str(FLY_ROOT))

from rag.knowledge.config import load_settings  # noqa: E402
from rag.knowledge.corpus import hash_value  # noqa: E402
from rag.knowledge.embeddings import BGEClient  # noqa: E402
from rag.knowledge.milvus import MilvusIndex  # noqa: E402
from rag.knowledge.releases import active_release  # noqa: E402
from rag.knowledge.search import (  # noqa: E402
    RRF_WEIGHTS, expand_query, reciprocal_rank_fusion,
)

KS = (1, 3, 5, 10)


def metrics_at(ranked: list[str], relevant: set[str], k: int) -> dict:
    top = ranked[:k]
    hit_ranks = [rank for rank, chunk_id in enumerate(top, 1) if chunk_id in relevant]
    dcg = sum(1.0 / math.log2(rank + 1) for rank in hit_ranks)
    idcg = sum(1.0 / math.log2(rank + 1)
               for rank in range(1, min(len(relevant), k) + 1))
    return {
        "hit": 1.0 if hit_ranks else 0.0,
        "recall": len(hit_ranks) / len(relevant) if relevant else 0.0,
        "precision": len(hit_ranks) / k,
        "mrr": 1.0 / hit_ranks[0] if hit_ranks else 0.0,
        "ndcg": dcg / idcg if idcg else 0.0,
    }


def average(rows: list[dict]) -> dict:
    if not rows:
        return {}
    return {key: sum(row[key] for row in rows) / len(rows) for key in rows[0]}


def fmt(value: float) -> str:
    return f"{value * 100:.1f}%"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--evalset", default=str(HERE / "evalset.jsonl"))
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--report", default=str(HERE / "report.md"))
    parser.add_argument("--metrics", default=str(HERE / "metrics.json"))
    parser.add_argument("--production", action="store_true",
                        help="使用正式检索链路：口语同义词扩展（RRF 权重取 search.py 的 RRF_WEIGHTS）")
    args = parser.parse_args()

    queries = [json.loads(line) for line in Path(args.evalset).read_text(encoding="utf-8").splitlines() if line.strip()]
    if not queries:
        raise SystemExit("测评集为空")
    retrieval_queries = [expand_query(item["query"]) for item in queries] if args.production \
        else [item["query"] for item in queries]

    settings = load_settings()
    _, manifest, records, bm25 = active_release(settings)
    record_map = {row["chunk_id"]: row for row in records}

    embedder = BGEClient(settings)
    try:
        if hash_value(embedder.configuration) != manifest["embedding_version"]:
            raise SystemExit("查询 BGE 配置与活动版本不一致，请检查索引")
        vectors = embedder.encode(retrieval_queries)
    finally:
        embedder.close()

    dense = MilvusIndex(settings)
    started = time.time()
    try:
        dense_hits_all = [dense.search(manifest["collection"], vector, limit=args.k) for vector in vectors]
    finally:
        dense.close()

    methods = {"bm25": {}, "dense": {}, "hybrid": {}}
    per_query = []
    by_chapter = defaultdict(lambda: defaultdict(list))

    for index, (item, dense_hits) in enumerate(zip(queries, dense_hits_all)):
        query = item["query"]
        retrieval_query = retrieval_queries[index]
        relevant = set(item["relevant_chunk_ids"])
        unknown = relevant - set(record_map)
        if unknown:
            raise SystemExit(f"{item['qid']} 的相关块不在活动语料中：{sorted(unknown)}")

        bm_hits = bm25.search(retrieval_query, limit=args.k)
        for hit in dense_hits:
            row = record_map.get(hit["chunk_id"])
            if row is None or hit.get("corpus_version") != manifest["corpus_version"] \
                    or hit.get("embedding_version") != manifest["embedding_version"] \
                    or hit.get("content_sha256") != row["content_sha256"]:
                raise SystemExit(f"稠密结果与活动语料版本不一致：{hit['chunk_id']}")

        hybrid_hits = reciprocal_rank_fusion(
            {"bm25": bm_hits, "dense": dense_hits}, limit=args.k,
            weights=RRF_WEIGHTS if args.production else None)
        ranked = {
            "bm25": [hit["chunk_id"] for hit in bm_hits],
            "dense": [hit["chunk_id"] for hit in dense_hits],
            "hybrid": [hit["chunk_id"] for hit in hybrid_hits],
        }
        entry = {"qid": item["qid"], "chapter": item["chapter"], "query": query,
                 "relevant_count": len(relevant),
                 "top1_hybrid": ranked["hybrid"][0] if ranked["hybrid"] else None,
                 "metrics": {}}
        for name, ids in ranked.items():
            entry["metrics"][name] = {str(k): metrics_at(ids, relevant, k) for k in KS}
            for k in KS:
                methods[name].setdefault(str(k), []).append(entry["metrics"][name][str(k)])
            by_chapter[item["chapter"]][name].append(entry["metrics"][name]["5"])
        per_query.append(entry)

    summary = {
        name: {str(k): average(rows[str(k)]) for k in KS}
        for name, rows in methods.items()
    }
    chapter_summary = {
        chapter: {name: average(rows) for name, rows in data.items()}
        for chapter, data in by_chapter.items()
    }
    failures = [
        {"qid": row["qid"], "chapter": row["chapter"], "query": row["query"],
         "top1": row["top1_hybrid"]}
        for row in per_query
        if row["metrics"]["hybrid"]["10"]["hit"] == 0
    ]

    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "config": "project",
        "production_tuning": args.production,
        "release_id": manifest["release_id"],
        "corpus_version": manifest["corpus_version"],
        "collection": manifest["collection"],
        "queries": len(queries),
        "chunks": len(records),
        "k": args.k,
        "summary": summary,
        "by_chapter": chapter_summary,
        "per_query": per_query,
        "hybrid_misses_top10": failures,
        "elapsed_seconds": round(time.time() - started, 2),
    }
    Path(args.metrics).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        "# 知识库检索测评报告",
        "",
        f"- 配置：正式库（project）",
        f"- 检索链路：{'调优后（口语同义词扩展）' if args.production else '原始'}",
        f"- 活动版本：`{manifest['release_id']}`",
        f"- 语料：{len(records)} 块 / {len(by_chapter)} 章节",
        f"- 测评题：{len(queries)} 条",
        f"- 耗时：{payload['elapsed_seconds']}s",
        "- 指标说明：Hit=TopK 至少命中一个相关块；Recall=相关块召回比例；MRR=首个相关块排名倒数；nDCG=排序质量。",
        "",
        "| 方法 | Hit@1 | Hit@3 | Hit@5 | Recall@5 | MRR@10 | nDCG@5 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name in ("bm25", "dense", "hybrid"):
        s = summary[name]
        lines.append(
            f"| {name} | {fmt(s['1']['hit'])} | {fmt(s['3']['hit'])} | "
            f"{fmt(s['5']['hit'])} | {fmt(s['5']['recall'])} | "
            f"{s['10']['mrr']:.3f} | {s['5']['ndcg']:.3f} |"
        )
    lines += [
        "",
        "## 各章节混合检索 Recall@5",
        "",
        "| 章节 | 题数 | Recall@5 | Hit@5 |",
        "|---|---:|---:|---:|",
    ]
    for chapter, data in sorted(chapter_summary.items()):
        hybrid = data["hybrid"]
        lines.append(
            f"| {chapter} | {len(by_chapter[chapter]['hybrid'])} | "
            f"{fmt(hybrid['recall'])} | {fmt(hybrid['hit'])} |"
        )
    if failures:
        lines += ["", "## 混合检索 Top10 未命中", "", "| QID | 章节 | 问题 |", "|---|---|---|"]
        for row in failures:
            lines.append(f"| {row['qid']} | {row['chapter']} | {row['query']} |")
    else:
        lines += ["", "混合检索 Top10 全部命中相关块。"]
    lines.append("")
    Path(args.report).write_text("\n".join(lines), encoding="utf-8")

    print(f"测评完成：{len(queries)} 题，耗时 {payload['elapsed_seconds']}s")
    for name in ("bm25", "dense", "hybrid"):
        s = summary[name]
        print(f"{name:6s} Hit@5={fmt(s['5']['hit'])} Recall@5={fmt(s['5']['recall'])} MRR@10={s['10']['mrr']:.3f}")
    print(f"报告：{args.report}")
    print(f"明细：{args.metrics}")


if __name__ == "__main__":
    main()
