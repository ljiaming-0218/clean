"""从当前活动知识库生成可复现的检索测评集（JSONL + Markdown）。

用法：
    python D:/work/clean/eval/build_evalset.py

默认读取正式库 config：D:/work/Fly_Agent/rag/knowledge/.env
每条 query 的相关块 = 同章节下同 source_label 的全部块，避免把表格/正文拆块误判为负例。
"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parent
FLY_ROOT = WORKSPACE.parent / "Fly_Agent"
sys.path.insert(0, str(FLY_ROOT))

from rag.knowledge.config import load_settings  # noqa: E402
from rag.knowledge.releases import active_release  # noqa: E402

GENERIC = {
    "功能概述", "概述", "简介", "说明", "接口详细实现", "接口详细说明",
    "交互时序图", "交互时序", "时序图", "时序",
}
SPECIFIC_HINT = re.compile(
    r"接口|设置|配置|获取|支持|控制|状态|任务|指令|日志|证书|token|license|"
    r"ai|matrice|mavic|dock|pilot|app|id|参数|阈值|机制|流程|方案|策略|"
    r"飞行|直播|媒体|航线|上云|下云|告警|识别|跟随|断点|喊话|探照|固件|远程|调试",
    re.I,
)


def specificity(label: str) -> float:
    score = float(len(label))
    if label in GENERIC:
        score -= 100
    if SPECIFIC_HINT.search(label):
        score += 12
    if re.search(r"\d|[A-Z]", label):
        score += 6
    if "接口" in label or "实现" in label:
        score += 4
    return score


def make_query(chapter: str, label: str) -> str:
    clean = label.strip()
    if "接口" in clean:
        return f"{chapter}中{clean}是怎么实现的？"
    if "时序" in clean or "流程" in clean:
        return f"{chapter}的{clean}整体流程是怎样的？"
    if "支持" in clean or "类型" in clean:
        return f"{chapter}中{clean}具体包含哪些？"
    if re.search(r"matrice|mavic|rtk|^\d|AI|Token|License", clean, re.I):
        return f"{clean} 在 DJI Cloud API 的{chapter}中有哪些说明？"
    if "上云" in clean or "下云" in clean:
        return f"{chapter}里{clean}需要怎么操作？"
    return f"请说明{chapter}中的{clean}。"


def main() -> None:
    settings = load_settings()
    _, manifest, records, _ = active_release(settings)

    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for record in records:
        label = (record.get("source_label") or "").strip()
        if not label:
            heading = record.get("heading_path") or []
            label = str(heading[-1]).strip() if heading else ""
        if not label:
            continue
        groups[(record["chapter"], label)].append(record)

    by_chapter: dict[str, list[tuple[str, list[dict]]]] = defaultdict(list)
    for (chapter, label), rows in groups.items():
        by_chapter[chapter].append((label, rows))

    items = []
    for chapter in sorted(by_chapter):
        candidates = sorted(
            by_chapter[chapter],
            key=lambda pair: (-specificity(pair[0]), pair[0]),
        )
        # 每章最多 4 题；优先具体标签，章节块少时保留全部。
        selected = candidates[:4]
        for label, rows in selected:
            items.append({
                "qid": f"q{len(items) + 1:03d}",
                "query": make_query(chapter, label),
                "relevant_chunk_ids": sorted({row["chunk_id"] for row in rows}),
                "chapter": chapter,
                "source_label": label,
                "query_type": "grounded-heading",
            })

    out_jsonl = HERE / "evalset.jsonl"
    with out_jsonl.open("w", encoding="utf-8") as handle:
        for item in items:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")

    out_md = HERE / "evalset.md"
    lines = [
        "# 检索测评集",
        "",
        f"- 来源：正式库活动版本 `{manifest['release_id']}`",
        f"- 语料：{len(records)} 块 / {len(by_chapter)} 章节",
        f"- 题目：{len(items)} 条（每章最多 4 条）",
        "- 相关块：同章节下同 `source_label` 的全部块（表格/正文拆分块都算相关）",
        "",
        "| QID | 章节 | 问题 | 相关块数 |",
        "|---|---|---|---:|",
    ]
    for item in items:
        lines.append(
            f"| {item['qid']} | {item['chapter']} | {item['query']} | "
            f"{len(item['relevant_chunk_ids'])} |"
        )
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"已生成 {len(items)} 条测评题：{out_jsonl}")
    print(f"可读性清单：{out_md}")


if __name__ == "__main__":
    main()
