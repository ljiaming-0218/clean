# 网页知识「清洗 → 核验 → 入库 → 检索」重构任务书

> 本文是给实现 agent 的自包含任务书：目标、已核实的代码事实、新设计、接口契约、实施顺序与验收。
> 目标项目：`D:/work/Fly_Agent`（核心模块 `rag/knowledge/`）。本文产物：`D:/work/clean/agent.md`。
> 本次只写设计文档，不改项目代码、不跑采集/入库流程。

## 0. 一句话目标

把现在「只认表格行 + 命令行 + 单份 review.md + 单指针发布」的流水线，重构成「多页面 → 统一内容块 → 可视化核验 → 多页合并发布 → 可按章节过滤检索」的工作台，并配一个**本地前端控制台**把每个阶段和结果展示出来。

## 1. 现状与已核实的代码事实（实现前请重新确认行号）

现有链路：`prepare_web.py`（采集）→ `capture.py`（快照）→ `parsing.py`（解析）→ `review.py`（生成核验稿）→ `build_index.py approve/build`（批准/发布）→ `search.py` + `citations.py`（检索与来源）→ `knowledge_agent` 的 `search_knowledge` 工具。

必须正视的约束：

| 位置 | 事实 | 对重构的影响 |
| --- | --- | --- |
| `capture.py:80-84`、`:87-99` | 等待「>1 行 table」，稳定性检测也只比较 table 的 outerHTML | 纯正文页的 readiness 判定要参数化 |
| `capture.py:147`、`:157-158` | 两处额外的 table 门槛（是否渲染、渲染后仍无表直接失败） | 改 readiness 时必须一并处理，否则仍失败 |
| `parsing.py:104-114` | `content_root()` 只返回**含 table** 的容器，否则 None | 正文页解析会抛错，不能直接复用 |
| `parsing.py:249-250` | `parse_page()` 结尾要求至少一个有数据行的 Table | 同上 |
| `parsing.py:55-65` | `plain()` 用 `get_text()`，图片 `alt/src` 会丢失 | 图片必须显式提取并登记，不能指望现有逻辑 |
| `review.py:207-217` | `build_chunks()` 只遍历 `Table`，`Prose` 仅进 `source_notes` | 正文块需要新的分块器 |
| `review.py:224-261` | `read_previous()` 要求正文段落与 metadata 条目严格 1:1 | 块文本内不能出现空行，否则破坏人工编辑保护 |
| `review.py:264-284` | `assign_ids()` 用 `slug-####`；按 `source_key` 复用 ID | `source_key` 必须是与正文无关的稳定身份 |
| `review.py:287-311` | `review_metadata()` 用 `tables[chunk.table_no]` 取原字段 | 正文块进入 metadata 会 KeyError |
| `corpus.py:101-125` | `approved_records()` 固定字段集合，含 `table_no/row_start/row_end` | 新块类型要补齐或允许 None |
| `corpus.py:128-129` | `corpus_version()` 是 records 的哈希，**顺序敏感** | 合并必须稳定排序 |
| `corpus.py:140`、`:133` | `read_records()` 全局查重；`write_records()` 独占创建 | 合并阶段必须全局校验 |
| `releases.py:54-60`、`:36-51` | `build_release()` 只接单个 review；`active.json` 单指针 | 需要合并入口与显式回退命令 |
| `search.py:130`、`:145-150` | chapter 是**精确相等**，且在全库召回**之后**才过滤 | 细粒度章节过滤会被 top-20 召回挤掉 |
| `config.py:21` | `recall_limit=20` | 同上，必须把过滤下沉 |
| `prompts/knowledge_tool.json:27-30` | `chapter` 参数已在工具 schema 中暴露 | 不需要新增工具字段，只需修语义 |
| `embeddings.py:38-45` | token > 512 在构建时整批拒绝 | 分块器要自检，避免整批失败 |
| `citations.py:40-41`、`:69-77` | `:~:text=` 定位来自 `raw_fields` 原文行 | 每个正文块都要带 `raw_lines` |
| `rag/knowledge/.gitignore` | `review/*.md`、`data/` 被忽略；当前 review 目录为空 | 增量方案不能依赖现存的 review 文件，需重建基线 |

项目运行环境（来自 `.workbuddy/memory`）：BGE-M3 服务 `127.0.0.1:8000`、Milvus `127.0.0.1:19530`（Docker Compose knowledge profile，外部 etcd）、前端参考 `chatui/`（原生 HTML + `.mjs` + Python `http.server`，无构建步骤，严格 CSP）。

## 2. 设计原则

1. **不另起炉灶**：保留 `citations.py` 的来源定位、`corpus.py` 的批准哈希校验、`releases.py` 的原子发布与双索引校验。
2. **内容单元统一**：表行、正文小节、图片登记都是 `Chunk`，共用一套核验队列、ID 规则与元数据。
3. **可审计**：每个块保留原文行 `raw_lines`、快照哈希、批准证据；正文改一个字就必须重新批准。
4. **增量但不牺牲一致性**：增量判定用**归一化正文哈希**，不用渲染 HTML 哈希（避免时间戳/随机 token 造成假变更）。
5. **本地优先**：前端只绑 `127.0.0.1`，无外部 CDN，写入操作需显式确认，不在日志里记录密钥。

## 3. 统一数据模型

```text
Source  { slug, url, chapter, last_content_hash, last_captured_at, state, method }
Snapshot{ directory, http_sha256, content_sha256, normalized_sha256, captured_at, readiness }
Chunk   {
  chunk_id,          # <slug>-<kind>-<seq>，稳定、全局唯一
  source_key,        # slug + anchor + kind + 小节内序号；禁止包含正文
  kind,              # table_row | prose_section | figure
  chapter,           # 页面标题（沿用现有 chapter 字段）
  section_path,      # ["直播", "交互时序图", "推流开始"]
  anchor,            # 页面内锚点，用于深链
  content,           # 人工核验后的入库正文
  raw_lines,         # 原文行，供 :~:text= 定位与 diff
  aliases,           # 检索别名
  figures,           # [{src, alt, caption}]，只登记不编造
  token_estimate,
  issues,            # 需人工确认的问题
  review_status,     # pending | approved | rejected
  approved_content_sha256, approved_at, approval_evidence
}
Release { release_id, corpus_version, chunks, created_at, active }
```

`source_key` 的稳定性是重点：插入一个新小节不能让后续所有块换 ID。用「标题锚点 + 块类型 + 该小节内序号」组合，不用正文文本、不用全局序号。

## 4. 六阶段流水线

```mermaid
flowchart LR
  A[目录发现<br/>sources 注册表] --> B[采集<br/>快照 + 归一化哈希]
  B --> C[解析<br/>Table / Prose / Figure]
  C --> D[分块<br/>表行 | 正文小节 | 图片登记]
  D --> E[核验台<br/>逐块确认 + 批准证据]
  E --> F[合并发布<br/>排序 → 去重 → 双索引 → 单指针]
  F --> G[检索验收<br/>召回前 chapter 过滤 + RRF]
```

| 阶段 | 输入 → 输出 | 关键改动 |
| --- | --- | --- |
| 0 发现 | 目录页 URL → `sources` 列表 | 抓侧栏 `.html` 链接；去 `#`、去重、限同域同路径前缀；记录上一轮哈希；新增页 state=`new` |
| 1 采集 | source → 快照目录 | readiness 改为「`.theme-default-content` 文本长度达标且连续 3 次(200ms)不变」；把 `has_tables` 换成可注入的 `has_content`；同时改 `capture.py` 三处门槛；哈希取归一化正文 |
| 2 解析 | content.html → Page(items) | `content_root` 支持无表页面；`semantic_nodes` 支持 `img/figure`；去掉「必须有 Table」校验；图片写入 `figures` |
| 3 分块 | Page → Chunk[] | 表行走现有 `make_table_chunk`；正文按 H2/H3 聚合，超 ~400 token 按段落/编号步骤切；空正文但含图 → 只生成 figure 登记块并标 issue；正文为空且无图 → 不建块，写 warning；token 自检 < 480 |
| 4 核验 | Chunk[] → approved | 前端逐块编辑/批准；批准必须填 `evidence`；批准后正文被改 → 自动回退为 pending（沿用现有哈希防篡改） |
| 5 合并发布 | 多份 approved → 单一 release | `assemble_corpus.py` 按 `chunk_id` 排序（corpus_version 顺序敏感）、全局查重、校验 token；`build_release --corpus` 复用现有双索引校验与原子切换；新增 `rollback --to <release_id>` |
| 6 检索 | 查询 + chapter → 结果 | chapter 过滤下沉：BM25 只对允许的 chunk 计分、dense 用 Milvus 标量 filter；RRF 参数不动；来源链接保留 `:~:text=` |

## 5. 前端工作台

**技术栈**：沿用 `chatui/` 的形态——单页原生 HTML + `.mjs` + Python 标准库 `http.server`，无 npm/构建；严格 CSP（`default-src 'self'`）；只监听 `127.0.0.1`。

六个视图：

1. **来源与发现**：来源表（URL / 状态 `new|changed|unchanged|published` / 内容哈希 / 上次采集 / 块构成）；目录发现器（域名与前缀校验说明、去重结果）。
2. **采集快照**：选中页面的快照目录、采集方式、HTTP 与正文哈希、归一化哈希、readiness 判定过程、与上一轮的正文 diff 摘要。
3. **分块核验**：按类型/状态/章节筛选的块列表；详情含原文行、来源链接预览、正文编辑、别名、图片登记、token 估算、issue；单块与批量批准（批准依据必填）；覆盖率校验面板（每个 H2/H3 有块或明确 warning）。
4. **合并发布**：勾选来源、排序后的块 ID 预览、全局查重与 token 分布、两阶段操作（生成候选 → 切换活动指针）、release 列表与回退。
5. **检索验收**：查询输入、route（bm25/dense/hybrid）、chapter 选择；结果展示两路 rank、RRF 分数、来源链接；同时显示「过滤前召回 / 过滤后命中」，直观验证第 6 阶段的修正。
6. **接口契约**：展示后端 REST 契约与当前数据版本，便于联调。

**API 契约（建议）**：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/state` | 活动版本、来源清单、块统计、release 列表 |
| POST | `/api/discover` | `{url}` → 发现的页面列表 |
| POST | `/api/capture` | `{slug}` → 快照与 diff |
| POST | `/api/parse` | `{slug}` → 解析结果与 warning |
| POST | `/api/chunk` | `{slug}` → 块列表与覆盖率校验 |
| GET | `/api/chunks?slug=&status=&kind=` | 核验队列 |
| PATCH | `/api/chunks/{id}` | `{content, aliases, status, evidence}`；已批准块改正文自动回退 pending |
| POST | `/api/assemble` | `{slugs[]}` → 合并预览与校验 |
| POST | `/api/publish` | `{preview_id, confirm:true}` → 原子发布 |
| POST | `/api/rollback` | `{release_id, confirm:true}` → 校验后只改 `active.json` |
| GET | `/api/search?q=&route=&chapter=` | 检索结果与召回诊断 |

前端在 `/api/state` 不可用时回退到内置示例数据，并在界面标注「示例数据」，避免把原型误认为已接真实索引。原型数据要覆盖：表行块、正文块、仅图片块、待确认 issue、空小节 warning、章节过滤前后对比。

## 6. 后端改动清单（按文件）

- `capture.py`：readiness 与三处 table 门槛参数化；新增归一化正文哈希。
- `parsing.py`：`content_root`、`parse_page` 支持无表页面；`Page` 增 `figures/warnings`；`semantic_nodes` 纳入图片。
- `prose_chunks.py`（新）：H2/H3 聚合、段落/编号步骤切分、token 自检、raw_lines 与稳定 source_key。
- `review.py`：`Chunk` 扩字段；去掉 `tables[chunk.table_no]` 硬索引；覆盖率改按块类型计算；保留段落 1:1 与 ID 复用语义。
- `assemble_corpus.py`（新）：多份 approved 合并、稳定排序、全局查重、token/来源校验。
- `build_index.py`：`build --corpus` 与 `rollback --to`，保持 `--review` 向后兼容。
- `corpus.py` / `releases.py`：`approved_records` 兼容新块类型；`build_release` 接受 records 列表；新增 rollback 校验路径。
- `search.py` / `bm25.py` / `milvus.py`：chapter 过滤下沉到召回；工具 schema 无需改（已有 chapter）。
- `console/`（新）：前端静态文件与 `server.py`（参考 `chatui/server.py` 的独占端口与 CSP）。

## 7. 实施顺序（每个里程碑可独立验收）

- **M1 打通单页**：改 readiness 与解析无表页面；先实测渲染后 DOM，再决定是否真需要改等待条件。产出：pilot-livestream 单页生成表行块 + 正文块 + 图片登记块。
- **M2 核验台**：`Chunk` 模型扩展 + 前端来源/采集/核验三视图；可编辑、可批准、覆盖率校验通过。
- **M3 多页与发布**：目录发现器 + `assemble_corpus` + `build --corpus` + rollback；两页合并后 single active pointer 正常。
- **M4 检索修正**：chapter 过滤下沉；用「直播清晰度怎么设置」「GB28181 怎么接入」「live_start_push 主题」验收；RRF 参数不变。
- **M5 前端收尾**：合并发布与检索验收视图接真实 API，示例数据回退保留。

## 8. 验收标准

- 每个 H2/H3 要么有块、要么有明确 warning；空小节不建块。
- 块数 = 表行数 + 分块器输出的小节/步骤块数 + 图片登记块数（不再写死「非空小节数」）。
- 所有块 token < 512（分块器目标 < 480），`build_index.py validate` 通过。
- 正文改动后批准哈希失效，必须重新批准；`source_key` 与 `chunk_id` 稳定。
- 每个块的 `raw_lines` 能生成可点击来源（含 `:~:text=`），无法唯一定位时降级为锚点并显式标注。
- 合并语料按 `chunk_id` 排序后版本稳定；重复 ID 为零；发布失败保留旧活动版本，回退命令可用。
- chapter 过滤在召回前生效：过滤后仍有结果，且结果全部属于所选章节。
- 前端只监听本地、无外部资源、无密钥入日志；示例数据状态有明显标注。

## 9. 明确不做

- 不重写 BM25、BGE、Milvus 与 RRF 融合逻辑。
- 不做图片 OCR 或从图内推断文字；图片只登记 `src/alt/caption` 并标记待人工确认。
- 不改主聊天网关的鉴权与路由模型，前端工作台独立部署在 `127.0.0.1`。
- 不在本次实现里切换真实活动索引；发布与回退必须经前端显式确认。
