# 网页知识清洗 → 核验 → 入库 → 检索工作台

把 DJI 开发者文档等网页内容，经过采集、清洗、人工核验、合并发布，最终沉淀为可检索的知识库，并配有一个本地可视化控制台。

## 目录结构

| 路径 | 说明 |
| --- | --- |
| `dji_ingest/` | 核心流水线：采集（fetch）、清洗分块（clean）、资产登记（assets）、核验稿（artifacts）、发布（publish）、CLI |
| `console/` | 本地 Flask 控制台（server.py + 静态前端），提供核验中心、审批中心、分块浏览、质量检查、检索等接口 |
| `eval/` | 检索效果评估脚本与评测集 |
| `agent.md` | 重构任务书：设计原则、数据模型、接口契约与验收标准 |

> 运行数据（快照、语料、核验稿、发布产物、registry、`sandbox.env`）位于 `workspace/`，含环境与第三方抓取内容，未纳入版本库。

## 环境

- Python：建议使用装有 `bs4` / `flask` / `pymilvus` 等依赖的环境（本机为 `C:/Users/rjgc/anaconda3/envs/flyagent`）
- 外部服务：BGE-M3 向量服务（`127.0.0.1:8000`）、Milvus（`127.0.0.1:19530`，Docker Compose）

## 启动控制台

```bash
PYTHONPATH="D:/work/clean" python console/server.py --port 8765 --host 127.0.0.1
```

浏览器打开 <http://127.0.0.1:8765/>。

## 流水线命令

通过 `dji_ingest` CLI 执行采集、清洗、核验稿生成、审批与发布，例如：

```bash
python -m dji_ingest fetch --help
python -m dji_ingest clean --help
python -m dji_ingest publish --help
```

详细的数据模型与接口契约见 [`agent.md`](agent.md)。
