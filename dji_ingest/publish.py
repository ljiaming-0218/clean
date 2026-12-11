"""Bridge to the Fly_Agent knowledge index: preview, publish, roll back and verify."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from . import IngestError
from .artifacts import hash_text, legacy_pairs, merge_pairs, write_merged

FLY_AGENT_ROOT = Path(os.environ.get("FLY_AGENT_ROOT", "D:/work/Fly_Agent"))


def _modules():
    if str(FLY_AGENT_ROOT) not in sys.path:
        sys.path.insert(0, str(FLY_AGENT_ROOT))
    try:
        from rag.knowledge import corpus, embeddings, milvus, releases
        from rag.knowledge.config import load_settings
    except ImportError as exc:
        raise IngestError(f"无法导入 Fly_Agent 知识库模块，请检查 FLY_AGENT_ROOT：{FLY_AGENT_ROOT}") from exc
    return corpus, embeddings, milvus, releases, load_settings


def settings(config: Path | None = None):
    return _modules()[4](config)


def approved_pairs(review: Path) -> tuple[list[tuple[dict, str]], dict]:
    """Read one approved review document; refuse anything that is not fully approved."""
    corpus = _modules()[0]
    paragraphs, meta = corpus.read_review(review)
    pairs = []
    for text, entry in zip(paragraphs, meta["chunks"]):
        if entry.get("review_status") != "approved":
            raise IngestError(f"{entry['chunk_id']} 尚未批准，不能合并发布。")
        if entry.get("approved_content_sha256") != hash_text(text):
            raise IngestError(f"{entry['chunk_id']} 正文在批准后被修改，请重新批准。")
        if not entry.get("approval_evidence"):
            raise IngestError(f"{entry['chunk_id']} 缺少批准依据。")
        pairs.append((entry, text))
    if not pairs:
        raise IngestError(f"核验文档没有已批准的块：{review}")
    return pairs, meta


def build_merged(reviews: list[Path], output: Path, title: str,
                 config: Path | None = None) -> tuple[Path, dict]:
    corpus, _, _, releases, load_settings = _modules()
    incoming: list[tuple[dict, str]] = []
    sources = []
    for review in reviews:
        pairs, meta = approved_pairs(review)
        incoming.extend(pairs)
        sources.append({"review": str(review.resolve()), "title": meta.get("title"),
                        "chunks": len(pairs)})
    _, manifest, records, _ = releases.active_release(load_settings(config))
    legacy = legacy_pairs(records, manifest["release_id"])
    merged, replaced = merge_pairs(legacy, incoming)
    destination = write_merged(merged, output, title)
    return destination, {"sources": sources, "replaced": replaced,
                         "legacy_chunks": len(legacy), "incoming_chunks": len(incoming)}


def approve(review: Path, evidence: str, config: Path | None = None) -> dict:
    """Record the human approval that the index build requires."""
    corpus, _, _, _, load_settings = _modules()
    current = load_settings(config)
    with corpus.build_lock(current.data_dir):
        return corpus.approve_review(review, evidence)


def preview(reviews: list[Path], output: Path, title: str, config: Path | None = None) -> dict:
    """Validate everything the publish step would do, without touching Milvus or the pointer."""
    corpus, embeddings, _, releases, load_settings = _modules()
    merged_path, detail = build_merged(reviews, output, title, config)
    current = load_settings(config)
    records = corpus.approved_records(merged_path)
    embedder = embeddings.BGEClient(current)
    try:
        lengths = embedder.token_lengths([record["content"] for record in records])
    finally:
        embedder.close()
    version = corpus.corpus_version(records)
    _, manifest, active_records, _ = releases.active_release(current)
    active_by_id = {record["chunk_id"]: record for record in active_records}
    moved = [record["chunk_id"] for record in records
             if record["chunk_id"] in active_by_id
             and active_by_id[record["chunk_id"]].get("source_text") != record.get("source_text")]
    return {
        **detail,
        "merged_file": str(merged_path.resolve()),
        "total_chunks": len(records),
        "corpus_version": version,
        "active_corpus_version": manifest["corpus_version"],
        "active_release_id": manifest["release_id"],
        "will_publish": version != manifest["corpus_version"],
        "max_tokens": max(lengths),
        "tokens_over_480": [record["chunk_id"] for record, count in zip(records, lengths) if count > 480],
        "source_text_changed": moved,
        "chapters": sorted({record.get("chapter") or "" for record in records}),
    }


def publish(merged: Path, config: Path | None = None) -> dict:
    corpus, embeddings, milvus, releases, load_settings = _modules()
    current = load_settings(config)
    embedder = dense = None
    try:
        embedder = embeddings.BGEClient(current)
        dense = milvus.MilvusIndex(current)
        return releases.build_release(current, merged, embedder, dense)
    finally:
        for resource in (dense, embedder):
            if resource is not None:
                resource.close()


def rollback(release_id: str, config: Path | None = None) -> dict:
    corpus, _, milvus, releases, load_settings = _modules()
    current = load_settings(config)
    dense = milvus.MilvusIndex(current)
    try:
        with corpus.build_lock(current.data_dir):
            candidates = []
            for directory in sorted((current.data_dir / "releases").iterdir()):
                manifest_path = directory / "manifest.json"
                if not manifest_path.exists():
                    continue
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest.get("release_id") == release_id:
                    candidates.append((directory, manifest))
            if not candidates:
                raise IngestError(f"没有找到 release_id 为 {release_id} 的发布版本。")
            directory, manifest = candidates[-1]
            if manifest.get("status") != "ready" or manifest.get("milvus_uri") != current.milvus_uri:
                raise IngestError("目标版本未就绪或 Milvus 地址与配置不一致，未切换。")
            records, _ = releases.validate_local(directory, manifest)
            dense.validate(manifest["collection"], records, manifest["corpus_version"],
                           manifest["embedding_version"])
            pointer = {"directory": directory.name, "release_id": release_id,
                       "manifest_sha256": releases.file_hash(directory / "manifest.json")}
            corpus.atomic_json(current.data_dir / "active.json", pointer)
            return {"release_id": release_id, "directory": directory.name,
                    "chunks": len(records), "corpus_version": manifest["corpus_version"]}
    finally:
        dense.close()


def verify(query: str, chapter: str | None = None, limit: int = 5, config: Path | None = None) -> dict:
    _, _, _, _, load_settings = _modules()
    from rag.knowledge.search import KnowledgeSearch
    current = load_settings(config)
    current.result_limit = min(max(limit, 1), 20)
    return asyncio.run(KnowledgeSearch(current).search(query, "search", chapter, 0))


def status(config: Path | None = None) -> dict:
    _, _, _, releases, load_settings = _modules()
    current = load_settings(config)
    directory, manifest, records, _ = releases.active_release(current)
    chapters: dict[str, int] = {}
    for record in records:
        chapters[record.get("chapter") or ""] = chapters.get(record.get("chapter") or "", 0) + 1
    releases_list = []
    for candidate in sorted((current.data_dir / "releases").iterdir()):
        manifest_path = candidate / "manifest.json"
        if manifest_path.exists():
            item = json.loads(manifest_path.read_text(encoding="utf-8"))
            releases_list.append({"directory": candidate.name, "release_id": item.get("release_id"),
                                  "status": item.get("status"), "chunks": item.get("chunks"),
                                  "published_at": item.get("published_at")})
    return {"active_directory": directory.name, "release_id": manifest["release_id"],
            "corpus_version": manifest["corpus_version"], "chunks": len(records),
            "collection": manifest["collection"], "chapters": chapters, "releases": releases_list}
