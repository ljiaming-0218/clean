"""端到端冒烟：直接调用正式库 KnowledgeSearch，验证扩展与加权 RRF 已生效。"""
import asyncio
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "Fly_Agent"))

from rag.knowledge.config import load_settings  # noqa: E402
from rag.knowledge.search import KnowledgeSearch, expand_query  # noqa: E402

QUERIES = [
    "机场上的设备怎么从云端管起来？流程走过场吗？",
    "机场上的照片视频怎么从云端拿到？流程是啥？",
    "Pilot 态势感知的调用顺序长什么样？",
    "Pilot 航线任务从下发到执行流程是啥？",
    "请说明设备管理的交互时序图。",
]


async def main():
    searcher = KnowledgeSearch(load_settings())
    for query in QUERIES:
        result = await searcher.search(query)
        print(f"\nQ: {query}")
        print(f"扩展: {expand_query(query)}")
        print(f"Top3: {[(row['chunk_id'], row.get('source_label')) for row in result['results'][:3]]}")


if __name__ == "__main__":
    asyncio.run(main())
