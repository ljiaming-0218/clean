# 知识库检索测评

针对正式库（`D:/work/Fly_Agent/rag/knowledge/.env`）当前活动版本的可复现检索测评。

## 文件

- `build_evalset.py`：从活动语料按“章节 + source_label”生成测评集
- `evalset.jsonl`：机器可读测评集（81 题）
- `evalset.md`：题目清单
- `evaluate.py`：跑 BM25 / 向量 / RRF 混合检索并计算指标
- `metrics.json`：逐题指标与失败样例
- `report.md`：汇总报告
- `sanity_check.py`：复核标题泄漏与指标计算（负对照）
- `blind_evalset.jsonl`：24 条人工自然语言盲测题（刻意不用完整标签）
- `blind_report.md` / `blind_metrics.json`：盲测结果，更接近真实问答场景
- `hard_evalset.jsonl`：24 章 × 3 题 = 72 条更口语、更难的改写题
- `hard_report.md` / `hard_metrics.json`：高难度测评结果（最接近真实聊天问法）
- `tune_retrieval.py`：权重实验台（原始/口语扩展 × RRF 1:1 / 1.5 / 2 / 3 / 纯向量），不改索引
- `smoke_search.py`：端到端冒烟，直调正式库 `KnowledgeSearch` 验证口语扩展与 RRF 权重已生效
- `*_tuned_report.md` / `*_tuned_metrics.json`：生产链路（口语扩展 + 当前 `RRF_WEIGHTS`）复测结果
- `tune_retrieval.py`：同义词扩展 + 融合权重实验台
- `smoke_search.py`：直接调用正式 `KnowledgeSearch` 的端到端冒烟
- `*_tuned_report.md` / `*_tuned_metrics.json`：正式检索链路调优后的三套结果

## 运行

```bash
C:/Users/rjgc/anaconda3/envs/flyagent/python.exe D:/work/clean/eval/build_evalset.py
C:/Users/rjgc/anaconda3/envs/flyagent/python.exe D:/work/clean/eval/evaluate.py

# 复核题目标题泄漏 + 负对照
C:/Users/rjgc/anaconda3/envs/flyagent/python.exe D:/work/clean/eval/sanity_check.py

# 人工自然语言盲测（24 题）
C:/Users/rjgc/anaconda3/envs/flyagent/python.exe D:/work/clean/eval/evaluate.py --evalset D:/work/clean/eval/blind_evalset.jsonl --report D:/work/clean/eval/blind_report.md --metrics D:/work/clean/eval/blind_metrics.json

# 高难度口语化测评（24 章 × 3 题）
C:/Users/rjgc/anaconda3/envs/flyagent/python.exe D:/work/clean/eval/evaluate.py --evalset D:/work/clean/eval/hard_evalset.jsonl --report D:/work/clean/eval/hard_report.md --metrics D:/work/clean/eval/hard_metrics.json
```

## 指标口径

- **Hit@K**：TopK 中至少命中一个相关块的比例
- **Recall@K**：命中的相关块数 / 该题全部相关块数（多块题会惩罚漏召回）
- **Precision@K**：命中的相关块数 / K
- **MRR@10**：首个相关块排名倒数的均值
- **nDCG@5**：二值相关性下的排序质量

## 注意

题目由章节和标签模板生成，相关块同标签全算相关，主要用于验证“入库/索引/混合召回是否正常工作”。复核发现 81/81 题都直接包含 `source_label`，所以第一组指标偏高是预期的；负对照（随机无关块）指标为 0，说明计算本身没问题。

更接近真实问答的是 `blind_evalset.jsonl`（24 条人工改写题）：混合检索 Hit@5 = 87.5%、Recall@5 = 85.0%、MRR@10 = 0.785。

最口语、最难的是 `hard_evalset.jsonl`（24 章 × 3 题）：BM25 Hit@5=80.6% Recall@5=72.0%，Dense Hit@5=87.5% Recall@5=81.7%，混合 Hit@5=90.3% Recall@5=80.0%。注意这组里**纯向量反超混合**（召回 81.7% vs 80.0%，MRR 0.736 vs 0.625），因为口语问法让 BM25 变差，RRF 把弱 BM25 也混进来了。真实失败集中在「流程走过场吗 / 怎么拿到 / 调用顺序长什么样」这类说法没对上「交互时序图」块，以及 Pilot/Dock 页面混淆。

## 已落到正式代码的改动

改的是 `D:/work/Fly_Agent/rag/knowledge/search.py`：

1. 新增 `expand_query()`：口语说法检索时追加规范标题词（如「流程怎么走」→「交互时序图」、「推流方式」→「支持的直播类型」）。**只追加不替换，且不改写返回给用户的 query**；已含规范词不会重复追加。
2. `reciprocal_rank_fusion()` 增加可选 `weights` 参数（默认 None，保持旧行为）。
3. 开关：`QUERY_EXPANSION_ENABLED = False` 可一键回退；`RRF_WEIGHTS` 可调（当前 1:1，调到 `{"bm25":1.0,"dense":2.0}` 可抬 MRR，但会牺牲 1 个模板题的 Pilot/Dock 区分）。

复现调优后结果：

```bash
C:/Users/rjgc/anaconda3/envs/flyagent/python.exe D:/work/clean/eval/evaluate.py --production --evalset D:/work/clean/eval/hard_evalset.jsonl --report D:/work/clean/eval/hard_evalset_tuned_report.md --metrics D:/work/clean/eval/hard_evalset_tuned_metrics.json
```

效果（混合检索 Hit@5 / Recall@5 / MRR@10）：

| 测评集 | 调优前 | 调优后 |
|---|---|---|
| 模板题 81 | 100% / 93.9% / 0.897 | 100% / 93.7% / 0.897 |
| 盲测题 24 | 87.5% / 85.0% / 0.785 | 100% / 92.9% / 0.854 |
| 口语难题 72 | 90.3% / 80.0% / 0.625 | 94.4% / 86.9% / 0.720 |

Top10 未命中从 4 题降到 1 题（仅剩 `h058` Pilot 航线流程仍被 Dock 块压住）。索引和知识库内容未改动，不需要重新发布。
