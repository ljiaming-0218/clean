"""Human corrections to a review chunk, with approval invalidation and audit.

A review document is the only human-editable layer. Editing a paragraph must
never change its identity (chunk_id / source_key / provenance), and must always
invalidate the approval that was based on the old text.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import IngestError
from .artifacts import hash_text, metadata_path

IMMUTABLE = ("chunk_id", "source_key", "source_url", "source_snapshot_sha256")


def _atomic_json(path: Path, value: dict) -> None:
    temporary = path.with_name(path.name + ".tmp-" + uuid4().hex)
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_text(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp-" + uuid4().hex)
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _validate_paragraph(text: str) -> None:
    if not text or not text.strip():
        raise IngestError("块正文不能为空。")
    if "\n\n" in text or text != text.strip():
        raise IngestError("块正文不能包含空行或首尾空白，否则会破坏核验文档的段落对应。")
    if len(text.encode("utf-8")) > 60000:
        raise IngestError("块正文超过 Milvus 单字段长度上限。")


def _normalize_aliases(values) -> list[str]:
    if not isinstance(values, (list, tuple)):
        raise IngestError("别名必须是字符串列表。")
    result = []
    for value in values:
        text = str(value).strip()
        if text and text not in result:
            result.append(text)
    return result


def edit_chunk(review: Path, chunk_id: str, *, content: str | None = None,
               aliases=None, note: str = "", hard_limit: int = 512,
               tokenizer_path: Path | None = None) -> dict:
    """Edit one chunk in place, reset its approval and append an audit record."""
    from .publish import _modules
    corpus = _modules()[0]
    paragraphs, meta = corpus.read_review(review)  # strict 1:1 + identity checks
    index = next((number for number, entry in enumerate(meta["chunks"], 1)
                  if entry["chunk_id"] == chunk_id), None)
    if index is None:
        raise IngestError(f"核验文档中没有块 {chunk_id}。")

    entry = meta["chunks"][index - 1]
    old_text = paragraphs[index - 1]
    old_hash = hash_text(old_text)
    changed: list[str] = []
    new_text = old_text
    if content is not None:
        _validate_paragraph(content)
        if tokenizer_path is not None:
            from .clean import TokenCounter
            tokens = TokenCounter(Path(tokenizer_path)).count(content)
            if tokens > hard_limit:
                raise IngestError(f"修改后正文长度 {tokens} token，超过上限 {hard_limit}。")
        new_text = content
        changed.append("content")
    if aliases is not None:
        values = _normalize_aliases(aliases)
        if values != (entry.get("aliases") or []):
            entry["aliases"] = values
            entry["alias_source"] = "人工编辑"
            changed.append("aliases")
    if not changed:
        raise IngestError("没有需要保存的改动。")

    paragraphs[index - 1] = new_text
    entry["review_status"] = "pending"
    for field in ("approved_content_sha256", "approved_at", "approval_evidence"):
        entry.pop(field, None)
    if "content" in changed:
        entry["token_estimate"] = (TokenCounter(Path(tokenizer_path)).count(new_text)
                                   if tokenizer_path is not None else None)
        for field in entry.get("raw_fields") or []:
            if field.get("name") == "正文":
                field["value"] = "\n".join(line for line in new_text.splitlines() if line.strip())
    log = entry.setdefault("edit_log", [])
    log.append({
        "edited_at": datetime.now(timezone.utc).isoformat(),
        "fields": changed,
        "old_content_sha256": old_hash,
        "new_content_sha256": hash_text(new_text),
        "note": str(note or "").strip(),
    })
    meta.pop("approval", None)  # whole-document approval no longer matches this review
    meta["last_edited_at"] = datetime.now(timezone.utc).isoformat()
    for number, item in enumerate(meta["chunks"], 1):
        item["paragraph_number"] = number

    # Stage both files before replacing either, then verify with the same reader
    # the publish path uses. Any inconsistency is reported, never silently kept.
    text_path = review.with_name(review.name + ".tmp-" + uuid4().hex)
    meta_path = review.with_name(metadata_path(review).name + ".tmp-" + uuid4().hex)
    try:
        with text_path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write("\n\n".join(paragraphs) + "\n")
        with meta_path.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        os.replace(text_path, review)
        os.replace(meta_path, metadata_path(review))
    finally:
        text_path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
    corpus.read_review(review)
    return {
        "review": str(review.resolve()),
        "chunk_id": chunk_id,
        "fields": changed,
        "review_status": "pending",
        "edit_count": len(log),
        "note": str(note or "").strip(),
    }
