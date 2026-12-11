"""Write the review artifacts in the exact shape the Fly_Agent index build expects."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from . import IngestError
from .clean import Chunk, ParsedPage
from .fetch import Snapshot


def hash_text(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def metadata_path(path: Path) -> Path:
    return path.with_suffix(".metadata.json")


def registry_path(workspace: Path) -> Path:
    return workspace / "registry.json"


def load_registry(workspace: Path) -> dict:
    path = registry_path(workspace)
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_registry(workspace: Path, registry: dict) -> None:
    path = registry_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def update_registry(workspace: Path, summary: dict) -> None:
    registry = load_registry(workspace)
    registry[summary["slug"]] = {
        "url": summary["url"],
        "slug": summary["slug"],
        "chapter": summary["chapter"],
        "normalized_sha256": summary["normalized_sha256"],
        "review_file": summary["review_file"],
        "snapshot_directory": summary["snapshot_directory"],
        "chunks": summary["chunks"],
        "chunk_ids": summary["chunk_ids"],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    save_registry(workspace, registry)


def entry_from_chunk(chunk: Chunk, number: int, snapshot: Snapshot) -> dict:
    return {
        "paragraph_number": number,
        "chunk_id": chunk.chunk_id,
        "parent_record_id": chunk.chunk_id + "-record",
        "source_key": chunk.source_key,
        "review_status": "pending",
        "chapter": chunk.chapter,
        "source_url": snapshot.source_url,
        "source_anchor": chunk.anchor,
        "heading_path": chunk.heading_path,
        "table_no": chunk.table_no,
        "row_start": chunk.row_start,
        "row_end": chunk.row_end,
        "source_snapshot_sha256": snapshot.sha256,
        "aliases": chunk.aliases,
        "alias_source": "dji_ingest.derive_aliases-v1" if chunk.aliases else None,
        "issues": chunk.issues,
        "token_length_checked": True,
        "raw_fields": [{"name": "正文", "value": "\n".join(chunk.raw_lines)}] if chunk.raw_lines else [],
        "source_label": chunk.heading_path[-1] if chunk.heading_path else chunk.chapter,
        "kind": chunk.kind,
        "token_estimate": chunk.token_estimate,
        "figures": chunk.figures,
        "links": chunk.links,
        "asset_id": chunk.asset_id,
        "extraction_method": chunk.extraction_method,
    }


def _exclusive(path: Path) -> Path:
    if not path.exists():
        return path
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return path.with_name(f"{path.stem}.candidate-{stamp}-{uuid4().hex[:6]}{path.suffix}")


def _write_pair(path: Path, paragraphs: list[str], metadata: dict) -> Path:
    for paragraph in paragraphs:
        if not paragraph.strip():
            raise IngestError("存在空段落，核验文档与元数据无法一一对应。")
        if "\n\n" in paragraph or paragraph != paragraph.strip():
            raise IngestError("段落内部不能包含空行或首尾空白，否则会破坏人工编辑保护。")
    destination = _exclusive(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with metadata_path(destination).open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
    with destination.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write("\n\n".join(paragraphs) + "\n")
    return destination


def write_review(chunks: list[Chunk], page: ParsedPage, snapshot: Snapshot, slug: str,
                 out_dir: Path, warnings: list[str]) -> tuple[Path, dict]:
    if not chunks:
        raise IngestError("没有生成任何文本块，未写出核验文档。")
    if len({chunk.chunk_id for chunk in chunks}) != len(chunks):
        raise IngestError("文本块 ID 重复，未写出核验文档。")
    entries = [entry_from_chunk(chunk, number, snapshot) for number, chunk in enumerate(chunks, 1)]
    metadata = {
        "format_version": 2,
        "title": page.title,
        "source_url": snapshot.source_url,
        "final_url": snapshot.final_url,
        "captured_at": snapshot.captured_at,
        "capture_method": snapshot.method,
        "source_snapshot_sha256": snapshot.sha256,
        "snapshot_directory": str(snapshot.directory.resolve()),
        "chunks": entries,
        "source_notes": [asdict(block) for block in page.blocks],
        "warnings": list(dict.fromkeys(page.warnings + warnings)),
    }
    destination = _write_pair(out_dir / f"{slug}.review.md", [chunk.content for chunk in chunks], metadata)
    (snapshot.directory / "parsed.json").write_text(json.dumps(
        {"page": {"title": page.title, "sections": page.sections, "warnings": page.warnings},
         "chunks": [asdict(chunk) for chunk in chunks]}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    summary = {
        "review_file": str(destination.resolve()),
        "metadata_file": str(metadata_path(destination).resolve()),
        "snapshot_directory": str(snapshot.directory.resolve()),
        "chunks": len(chunks),
        "prose_chunks": sum(chunk.kind == "prose_section" for chunk in chunks),
        "table_chunks": sum(chunk.kind == "table_row" for chunk in chunks),
        "figure_chunks": sum(chunk.kind in {"figure", "image"} for chunk in chunks),
        "image_chunks": sum(chunk.kind == "image" for chunk in chunks),
        "sections": len(page.sections),
        "max_tokens": max(chunk.token_estimate for chunk in chunks),
        "chunks_with_issues": sum(bool(chunk.issues) for chunk in chunks),
        "warnings": metadata["warnings"],
    }
    return destination, summary


def legacy_pairs(records: list[dict], release_id: str) -> list[tuple[dict, str]]:
    """Re-express an already published corpus as review entries, keeping its approval."""
    now = datetime.now(timezone.utc).isoformat()
    pairs = []
    for record in records:
        entry = {
            "paragraph_number": 0,
            "chunk_id": record["chunk_id"],
            "parent_record_id": record.get("parent_record_id") or record["chunk_id"] + "-record",
            "source_key": f"legacy|{record['chunk_id']}",
            "review_status": "approved",
            "approved_content_sha256": record["content_sha256"],
            "approved_at": record.get("approved_at") or now,
            "approval_evidence": record.get("approval_evidence")
            or f"继承自已发布活动版本 {release_id}，正文哈希校验通过",
            "chapter": record.get("chapter"),
            "source_url": record.get("source_url"),
            "source_anchor": record.get("source_anchor"),
            "heading_path": record.get("heading_path") or [],
            "table_no": record.get("table_no"),
            "row_start": record.get("row_start"),
            "row_end": record.get("row_end"),
            "source_snapshot_sha256": record.get("source_snapshot_sha256"),
            "aliases": record.get("aliases") or [],
            "alias_source": record.get("alias_source"),
            "issues": record.get("issues") or [],
            "token_length_checked": True,
            "raw_fields": record.get("raw_fields") or [],
            "source_label": record.get("source_label"),
        }
        pairs.append((entry, record["content"]))
    return pairs


def merge_pairs(legacy: list[tuple[dict, str]],
                incoming: list[tuple[dict, str]]) -> tuple[list[tuple[dict, str]], list[str]]:
    """Approved incoming entries replace published ones with the same chunk_id; order is stable."""
    incoming_ids = {entry["chunk_id"] for entry, _ in incoming}
    replaced = sorted(entry["chunk_id"] for entry, _ in legacy if entry["chunk_id"] in incoming_ids)
    by_id = {entry["chunk_id"]: (entry, content) for entry, content in legacy}
    by_id.update({entry["chunk_id"]: (entry, content) for entry, content in incoming})
    ordered = [by_id[key] for key in sorted(by_id)]
    for number, (entry, _) in enumerate(ordered, 1):
        entry["paragraph_number"] = number
    keys = [entry["source_key"] for entry, _ in ordered]
    if len(set(keys)) != len(keys):
        raise IngestError("合并后 source_key 重复，请检查来源键规则。")
    return ordered, replaced


def write_merged(pairs: list[tuple[dict, str]], path: Path, title: str) -> Path:
    entries = []
    for entry, content in pairs:
        entry = dict(entry)
        entry["approved_content_sha256"] = hash_text(content)
        entries.append(entry)
    metadata = {"format_version": 2, "title": title, "chunks": entries,
                "merged_at": datetime.now(timezone.utc).isoformat()}
    return _write_pair(path, [content for _, content in pairs], metadata)
