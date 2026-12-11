"""实验台：在不改正式索引的前提下，测试同义词扩展与融合权重对高难度口语题的影响。

变体：
- 原查询 vs 扩展查询（把口语说法补成语料里的规范词，模拟 alias）
- equal RRF vs dense 加权 RRF vs 纯 dense

用法：
    python D:/work/clean/eval/tune_retrieval.py
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
FLY_ROOT = HERE.parent.parent / "Fly_Agent"
sys.path.insert(0, str(FLY_ROOT))

from rag.knowledge.config import load_settings  # noqa: E402
from rag.knowledge.embeddings import BGEClient  # noqa: E402
from rag.knowledge.milvus import MilvusIndex  # noqa: E402
from rag.knowledge.releases import active_release  # noqa: E402

K = 10
# 规则命中就在 query 后面追加规范词；用 append 而不是替换，避免破坏原意。
EXPANSIONS = [
    (r"流程走过场|流程是啥|怎么跑起来|怎么走|调用顺序|整套调用顺序|从下发到执行|整体流程|大概经过|怎么一步步", "交互时序图"),
    (r"从云端管起来|云端管|怎么管起来|云端管理", "设备管理"),
    (r"照片视频|媒体文件|怎么拿到|怎么取下来|怎么下载", "媒体管理"),
    (r"推流方式|直播方式|哪些方式拉流|支持哪些方式", "支持的直播类型"),
    (r"接入云端|接入我们云平台|接入我们平台", "上云"),
    (r"喇叭|喊话", "喊话器"),
    (r"探照灯开关", "探照灯控制"),
    (r"跟着那个东西动|跟着目标", "AI 跟随"),
    (r"阈值|设太严|漏检|认得更准", "识别置信度"),
    (r"接着上次的位置继续|飞到一半断|中断处继续", "断点续飞"),
    (r"按条件触发|不是到点就飞", "条件任务"),
    (r"定时跑和马上跑", "立即任务 定时任务"),
    (r"验证码", "验证码机制"),
    (r"是不是启用了|状态从哪儿", "FTS 状态"),
    (r"提示文案.*自己改|文案.*填", "告警文案填充"),
    (r"文案.*查", "告警文案查询"),
    (r"多个机场之间怎么接力|接力", "蛙跳任务"),
    (r"证书", "License 证书校验"),
    (r"工作空间 ID.*平台信息", "设置工作空间ID 平台信息"),
    (r"地图上叠加元素", "地图元素"),
    (r"从设备到云端怎么传", "交互时序图"),
    (r"job.*排队执行", "任务 job 执行流程"),
    (r"下发哪些指令", "远程调试指令"),
    (r"不连电脑直接拉", "JSBridge 获取日志"),
]


def expand(query: str) -> str:
    additions = [term for pattern, term in EXPANSIONS
                 if re.search(pattern, query) and term not in query]
    if not additions:
        return query
    unique = list(dict.fromkeys(additions))
    return query + "。" + " ".join(unique)


def weighted_rrf(routes: dict[str, list[dict]], weights: dict[str, float], limit: int) -> list[dict]:
    merged = {}
    for route, hits in routes.items():
        weight = weights.get(route, 1.0)
        seen = set()
        for position, hit in enumerate(hits, 1):
            rank = hit.get("rank", position)
            identifier = hit["chunk_id"]
            if identifier in seen:
                continue
            seen.add(identifier)
            item = merged.setdefault(identifier, {"chunk_id": identifier, "rrf_score": 0.0, "ranks": {}})
            item["ranks"][route] = rank
            item["rrf_score"] += weight / (60 + rank)
    return sorted(merged.values(), key=lambda row: (-row["rrf_score"], row["chunk_id"]))[:limit]


def metrics(ranked: list[str], relevant: set[str], k: int) -> dict:
    hits = [rank for rank, cid in enumerate(ranked[:k], 1) if cid in relevant]
    dcg = sum(1 / math.log2(rank + 1) for rank in hits)
    idcg = sum(1 / math.log2(rank + 1) for rank in range(1, min(len(relevant), k) + 1))
    return {
        "hit": 1.0 if hits else 0.0,
        "recall": len(hits) / len(relevant) if relevant else 0.0,
        "mrr": 1.0 / hits[0] if hits else 0.0,
        "ndcg": dcg / idcg if idcg else 0.0,
    }


def avg(rows):
    return {key: sum(r[key] for r in rows) / len(rows) for key in rows[0]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--evalset", default=str(HERE / "hard_evalset.jsonl"))
    args = parser.parse_args()
    queries = [json.loads(line) for line in Path(args.evalset).read_text(encoding="utf-8").splitlines() if line.strip()]
    settings = load_settings()
    _, manifest, _, bm25 = active_release(settings)

    original = [q["query"] for q in queries]
    expanded = [expand(q["query"]) for q in queries]
    embedder = BGEClient(settings)
    try:
        vectors_orig = embedder.encode(original)
        vectors_exp = embedder.encode(expanded)
    finally:
        embedder.close()
    dense = MilvusIndex(settings)
    try:
        dense_orig = [dense.search(manifest["collection"], v, limit=K) for v in vectors_orig]
        dense_exp = [dense.search(manifest["collection"], v, limit=K) for v in vectors_exp]
    finally:
        dense.close()

    variants = {
        "equal(原始)": {},
        "dense-only(原始)": {},
        "dense×1.5(原始)": {},
        "dense×2(原始)": {},
        "dense×3(原始)": {},
        "equal(扩展)": {},
        "dense-only(扩展)": {},
        "dense×1.5(扩展)": {},
        "dense×2(扩展)": {},
        "dense×3(扩展)": {},
    }
    changed = sum(1 for a, b in zip(original, expanded) if a != b)
    print(f"规则扩展命中：{changed}/{len(queries)} 题")

    for i, q in enumerate(queries):
        relevant = set(q["relevant_chunk_ids"])
        routes_orig = {"bm25": bm25.search(original[i], limit=K), "dense": dense_orig[i]}
        routes_exp = {"bm25": bm25.search(expanded[i], limit=K), "dense": dense_exp[i]}
        ranked = {
            "equal(原始)": [h["chunk_id"] for h in weighted_rrf(routes_orig, {"bm25": 1, "dense": 1}, K)],
            "dense-only(原始)": [h["chunk_id"] for h in routes_orig["dense"]],
            "dense×1.5(原始)": [h["chunk_id"] for h in weighted_rrf(routes_orig, {"bm25": 1, "dense": 1.5}, K)],
            "dense×2(原始)": [h["chunk_id"] for h in weighted_rrf(routes_orig, {"bm25": 1, "dense": 2}, K)],
            "dense×3(原始)": [h["chunk_id"] for h in weighted_rrf(routes_orig, {"bm25": 1, "dense": 3}, K)],
            "equal(扩展)": [h["chunk_id"] for h in weighted_rrf(routes_exp, {"bm25": 1, "dense": 1}, K)],
            "dense-only(扩展)": [h["chunk_id"] for h in routes_exp["dense"]],
            "dense×1.5(扩展)": [h["chunk_id"] for h in weighted_rrf(routes_exp, {"bm25": 1, "dense": 1.5}, K)],
            "dense×2(扩展)": [h["chunk_id"] for h in weighted_rrf(routes_exp, {"bm25": 1, "dense": 2}, K)],
            "dense×3(扩展)": [h["chunk_id"] for h in weighted_rrf(routes_exp, {"bm25": 1, "dense": 3}, K)],
        }
        for name, ids in ranked.items():
            variants[name].setdefault("1", []).append(metrics(ids, relevant, 1))
            variants[name].setdefault("5", []).append(metrics(ids, relevant, 5))
            variants[name].setdefault("10", []).append(metrics(ids, relevant, 10))

    print(f"\n{'变体':<18} {'Hit@1':>8} {'Hit@5':>8} {'Recall@5':>10} {'MRR@10':>8} {'nDCG@5':>8}")
    print("-" * 64)
    for name, data in variants.items():
        m1, m5, m10 = avg(data["1"]), avg(data["5"]), avg(data["10"])
        print(f"{name:<18} {m1['hit']:>8.1%} {m5['hit']:>8.1%} {m5['recall']:>10.1%} {m10['mrr']:>8.3f} {m5['ndcg']:>8.3f}")


if __name__ == "__main__":
    main()
