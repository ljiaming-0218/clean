"""Local console for the knowledge ingest pipeline: watch stages, chunks and background jobs."""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dji_ingest.artifacts import metadata_path  # noqa: E402
from dji_ingest.publish import FLY_AGENT_ROOT  # noqa: E402

STATIC = Path(__file__).resolve().parent / "static"
WORKSPACE = ROOT / "workspace"
CONFIGS = {
    "sandbox": ROOT / "workspace" / "sandbox.env",
    "project": FLY_AGENT_ROOT / "rag" / "knowledge" / ".env",
}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'self'")
MAX_BODY = 64 * 1024

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
SERVICES_CACHE: dict = {"at": 0.0, "value": None}
ACTIVE_CACHE: dict = {"at": 0.0, "config": None, "value": None}


def workspace_path(value: str) -> Path:
    raw = Path(value)
    if raw.is_absolute():
        path = raw.resolve()
    elif raw.parts and raw.parts[0] == WORKSPACE.name:
        path = (ROOT / raw).resolve()      # console reports paths relative to the project root
    else:
        path = (WORKSPACE / raw).resolve()
    if WORKSPACE.resolve() not in path.parents:
        raise ValueError("路径必须位于 workspace 目录内。")
    return path


def resolve_config(value: str | None) -> Path:
    """Only named environments or a config file inside workspace may be selected."""
    key = str(value or "sandbox").strip()
    if key in CONFIGS:
        return CONFIGS[key]
    return workspace_path(key)


def read_review(path: Path) -> tuple[list[str], dict]:
    text = path.read_text(encoding="utf-8-sig").strip()
    paragraphs = re.split(r"\n\s*\n", text) if text else []
    meta = json.loads(metadata_path(path).read_text(encoding="utf-8-sig"))
    return paragraphs, meta


def review_files() -> list[Path]:
    candidates = list((WORKSPACE / "review").glob("*.review.md"))
    candidates.extend((WORKSPACE / "review").glob("*.review.candidate-*.md"))
    latest: dict[str, Path] = {}
    for path in candidates:
        name = path.name
        base = (name.split(".review.candidate-")[0] if ".review.candidate-" in name
                else name[:-len(".review.md")])
        current = latest.get(base)
        if current is None or path.stat().st_mtime > current.stat().st_mtime:
            latest[base] = path
    return sorted(latest.values(), key=lambda item: item.stat().st_mtime, reverse=True)


def merged_files() -> list[Path]:
    """List merged corpora, including candidates written by _exclusive()."""
    candidates = list((WORKSPACE / "merged").glob("*.review.md"))
    candidates.extend((WORKSPACE / "merged").glob("*.review.candidate-*.md"))
    latest: dict[str, Path] = {}
    for path in candidates:
        name = path.name
        base = (name.split(".review.candidate-")[0] if ".review.candidate-" in name
                else name[:-len(".review.md")])
        current = latest.get(base)
        if current is None or path.stat().st_mtime > current.stat().st_mtime:
            latest[base] = path
    return sorted(latest.values(), key=lambda item: item.stat().st_mtime, reverse=True)


def snapshot_files() -> list[Path]:
    return sorted((WORKSPACE / "snapshots").glob("*/capture.json"),
                  key=lambda item: item.stat().st_mtime, reverse=True)


def chunks_payload(review: str | None = None) -> dict:
    reviews = review_files()
    if not reviews:
        return {"reviews": [], "chunks": []}
    path = reviews[0]
    if review:
        wanted = workspace_path(review).resolve()
        path = next((item for item in reviews if item.resolve() == wanted), None)
        if path is None:
            raise ValueError("核验文档不存在。")
    paragraphs, meta = read_review(path)
    chunks = []
    for paragraph, entry in zip(paragraphs, meta["chunks"]):
        chunks.append({
            "chunk_id": entry["chunk_id"],
            "kind": entry.get("kind"),
            "chapter": entry.get("chapter"),
            "heading_path": entry.get("heading_path"),
            "anchor": entry.get("source_anchor"),
            "token_estimate": entry.get("token_estimate"),
            "issues": entry.get("issues") or [],
            "figures": entry.get("figures") or [],
            "links": entry.get("links") or [],
            "asset_id": entry.get("asset_id"),
            "extraction_method": entry.get("extraction_method"),
            "source_label": entry.get("source_label"),
            "source_url": entry.get("source_url"),
            "raw_lines": [line for field in entry.get("raw_fields", [])
                          for line in (field.get("value") or "").splitlines() if line.strip()],
            "review_status": entry.get("review_status"),
            "approval_evidence": entry.get("approval_evidence"),
            "aliases": entry.get("aliases") or [],
            "edit_log": entry.get("edit_log") or [],
            "content": paragraph,
        })
    return {
        "review": str(path.relative_to(ROOT)).replace("\\", "/"),
        "metadata": str(metadata_path(path).relative_to(ROOT)).replace("\\", "/"),
        "title": meta.get("title"),
        "source_url": meta.get("source_url"),
        "captured_at": meta.get("captured_at"),
        "capture_method": meta.get("capture_method"),
        "snapshot_directory": meta.get("snapshot_directory"),
        "warnings": meta.get("warnings") or [],
        "approval": meta.get("approval"),
        "paragraphs": len(paragraphs),
        "chunks": chunks,
        "reviews": [str(item.relative_to(ROOT)).replace("\\", "/") for item in reviews],
    }


def reviews_payload() -> list[dict]:
    items = []
    for path in review_files():
        _, meta = read_review(path)
        entries = meta.get("chunks", [])
        items.append({
            "file": str(path.relative_to(ROOT)).replace("\\", "/"),
            "title": meta.get("title"),
            "source_url": meta.get("source_url"),
            "captured_at": meta.get("captured_at"),
            "chunks": len(entries),
            "chunk_ids": [entry.get("chunk_id") for entry in entries if entry.get("chunk_id")],
            "approved": sum(entry.get("review_status") == "approved" for entry in entries),
            "approved_at": (meta.get("approval") or {}).get("approved_at"),
            "issues": sum(bool(entry.get("issues")) for entry in entries),
            "max_tokens": max((entry.get("token_estimate") or 0 for entry in entries), default=0),
            "warnings": len(meta.get("warnings") or []),
        })
    return _with_title_labels(items)


QUALITY_CACHE: dict = {"at": 0.0, "value": None}


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _canon_url(value) -> str:
    text = str(value or "").split("#", 1)[0].split("?", 1)[0].rstrip("/")
    return text[:-11] if text.endswith("/index.html") else text


CATEGORY_LABELS = {
    "api-reference": "API 参考",
    "feature-set": "功能集合",
    "quick-start": "快速开始",
    "overview": "概览",
    "debug": "调试工具",
}
GROUP_LABELS = {
    "dock-to-cloud": "机场上云",
    "pilot-to-cloud": "Pilot 上云",
    "dji-wpml": "WPML",
    "pilot-feature-set": "Pilot 功能集",
    "dock-feature-set": "机场功能集",
    "basic-concept": "基础概念",
}
VARIANT_LABELS = {
    "dock1": "机场 1",
    "dock2": "机场 2",
    "dock3": "机场 3",
    "dock4": "机场 4",
    "ground-station": "地面站",
    "o4": "O4",
    "rc-pro": "RC Pro",
    "dji-rc-plus-2": "RC Plus 2",
    "dji-rc-plus-3": "RC Plus 3",
    "m3-series": "M3 系列",
    "matrice-5t": "Matrice 5T",
    "others": "其他",
    "aircraft": "飞行器",
    "rc": "遥控器",
    "mqtt": "MQTT",
    "https": "HTTPS",
    "websocket": "WebSocket",
    "media-management": "媒体管理",
    "waypoint-management": "航点管理",
    "map-elements": "地图元素",
    "situation-awareness": "态势感知",
}
SKIP_VARIANT_PARTS = {"dock", "mqtt", "https", "websocket"}


def _path_labels(url) -> dict:
    """Derive a stable category / product line / device branch from the docs URL."""
    parts = [part for part in urlparse(str(url or "")).path.split("/") if part]
    if "cn" in parts:
        parts = parts[parts.index("cn") + 1:]
    if not parts:
        return {"category": "其他", "group": "文档首页", "variant": "", "path": ""}
    top = parts[0]
    if top.endswith(".html"):
        return {"category": "文档首页", "group": top[:-5] or "首页",
                "variant": "", "path": top}
    category = CATEGORY_LABELS.get(top, top)
    group_raw = parts[1] if len(parts) > 1 else ""
    group = GROUP_LABELS.get(group_raw, group_raw) or category
    variants = []
    for part in parts[2:]:
        if part.endswith(".html") or part in SKIP_VARIANT_PARTS:
            continue
        label = VARIANT_LABELS.get(part, part)
        if label and label not in variants:
            variants.append(label)
    variant = " / ".join(variants)
    if group_raw == "dji-wpml" and not variant:
        variant = "通用"
    return {"category": category, "group": group, "variant": variant,
            "path": "/".join(parts)}


def _with_title_labels(items: list[dict]) -> list[dict]:
    """Disambiguate duplicate titles with their category / group / variant."""
    titles = [str(item.get("title") or item.get("slug") or "未命名") for item in items]
    counts = Counter(titles)
    for item, title in zip(items, titles):
        item.update(_path_labels(item.get("url") or item.get("source_url")))
        duplicate = counts[title] > 1
        item["duplicate_title"] = duplicate
        parts = [item.get("category"), item.get("group"), item.get("variant")]
        detail = " / ".join(str(part) for part in parts if part)
        item["label"] = f"{title}（{detail}）" if duplicate and detail else title
    return items


def _path_repr(value) -> str:
    raw = Path(str(value or ""))
    if not raw.is_absolute():
        raw = ROOT / raw
    try:
        return str(raw.resolve().relative_to(ROOT)).replace("\\", "/")
    except (OSError, ValueError):
        return str(raw)


def _chunk_text(entry: dict) -> str:
    return "\n".join(
        str(field.get("value") or "")
        for field in (entry.get("raw_fields") or [])
        if isinstance(field, dict) and str(field.get("value") or "").strip()
    )


def quality_payload() -> dict:
    """Cross-page review status: what is wrong, where, and what still needs approval."""
    now = time.time()
    if now - QUALITY_CACHE["at"] < 5 and QUALITY_CACHE["value"]:
        return QUALITY_CACHE["value"]

    registry = json.loads((WORKSPACE / "registry.json").read_text(encoding="utf-8-sig"))
    assets = registry.get("assets") or {}
    asset_ids = {item.get("asset_id") for item in assets.values()
                 if isinstance(item, dict) and item.get("asset_id")}

    reviews = review_files()
    indexed: dict[str, list[Path]] = {}
    for path in reviews:
        try:
            _, meta = read_review(path)
        except Exception:
            continue
        url = _canon_url(meta.get("source_url") or meta.get("final_url"))
        if url:
            indexed.setdefault(url, []).append(path)

    used_paths: set[Path] = set()
    pages = []
    for slug, record in registry.items():
        if slug == "assets" or not isinstance(record, dict):
            continue
        # registry 明确记录的 review_file 是权威来源。同名设备页的 url 字段
        # 历史上与 review 的 source_url 存在错位，按 URL 猜文件会串页；
        # 因此优先用 review_file，只有它缺失时才回退到 URL 匹配。
        chosen = None
        direct = Path(str(record.get("review_file") or ""))
        if not direct.is_absolute():
            direct = ROOT / direct
        if str(record.get("review_file") or "") and direct.exists():
            chosen = direct
        if chosen is None:
            candidates = indexed.get(_canon_url(record.get("url")), [])
            chosen = max(candidates, key=lambda item: item.stat().st_mtime) if candidates else None
        if chosen is None:
            pages.append({"slug": slug, "title": record.get("chapter") or slug,
                          "url": record.get("url"), "priority": "must",
                          "read_error": "未找到对应核验文档", "score": 99,
                          "chunks": _as_int(record.get("chunks")), "approved": 0})
            continue
        used_paths.add(chosen.resolve())
        try:
            _, meta = read_review(chosen)
        except Exception as exc:
            pages.append({"slug": slug, "title": record.get("chapter") or slug,
                          "url": record.get("url"), "priority": "must",
                          "read_error": f"{type(exc).__name__}: {exc}", "score": 99,
                          "file": _path_repr(chosen), "chunks": _as_int(record.get("chunks")),
                          "approved": 0})
            continue
        entries = meta.get("chunks") or []
        texts: dict[str, int] = {}
        over = empty = fig_missing = bad_asset = brace = issue_chunks = issue_count = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if _as_int(entry.get("token_estimate")) > 380:
                over += 1
            text = _chunk_text(entry)
            if not text.strip():
                empty += 1
            if "{" in text and text.count("{") != text.count("}"):
                brace += 1
            key = re.sub(r"\s+", "", text).strip()
            if key:
                texts[key] = texts.get(key, 0) + 1
            issues = entry.get("issues") or []
            if issues:
                issue_chunks += 1
                issue_count += len(issues)
            for figure in entry.get("figures") or []:
                if isinstance(figure, dict) and not figure.get("asset_id"):
                    fig_missing += 1
            ids = []
            if entry.get("asset_id"):
                ids.append(entry.get("asset_id"))
            ids.extend(figure.get("asset_id") for figure in (entry.get("figures") or [])
                       if isinstance(figure, dict) and figure.get("asset_id"))
            bad_asset += sum(1 for aid in ids if aid not in asset_ids)
        dup = sum(count - 1 for count in texts.values() if count > 1)
        approved = sum(1 for entry in entries if isinstance(entry, dict)
                       and entry.get("review_status") == "approved")
        chunk_ids = [entry.get("chunk_id") for entry in entries if isinstance(entry, dict)]
        count_mismatch = len(entries) != _as_int(record.get("chunks"))
        ids_mismatch = chunk_ids != list(record.get("chunk_ids") or [])
        stale_path = _path_repr(record.get("review_file")) != _path_repr(chosen)
        blocking = sum((over, empty, fig_missing, bad_asset, stale_path,
                        count_mismatch, ids_mismatch))
        advisory = issue_count + brace + dup
        priority = "must" if blocking else ("review" if advisory or approved < len(entries) else "ok")
        pages.append({
            "slug": slug,
            "title": meta.get("title") or record.get("chapter") or slug,
            "url": meta.get("source_url") or record.get("url"),
            "file": _path_repr(chosen),
            "registry_file": _path_repr(record.get("review_file")),
            "chunks": len(entries),
            "approved": approved,
            "pending": max(0, len(entries) - approved),
            "max_tokens": max((_as_int(entry.get("token_estimate")) for entry in entries
                               if isinstance(entry, dict)), default=0),
            "over_tokens": over,
            "empty_chunks": empty,
            "issue_chunks": issue_chunks,
            "issue_count": issue_count,
            "figures_missing": fig_missing,
            "bad_assets": bad_asset,
            "brace_unbalanced": brace,
            "duplicate_text": dup,
            "stale_path": stale_path,
            "count_mismatch": count_mismatch,
            "ids_mismatch": ids_mismatch,
            "priority": priority,
            "score": blocking * 10 + advisory,
        })

    pages = _with_title_labels(pages)
    unregistered = [{"file": _path_repr(path), "title": path.name}
                    for path in reviews if path.resolve() not in used_paths]
    rank = {"must": 0, "review": 1, "ok": 2}
    pages.sort(key=lambda item: (rank.get(item.get("priority"), 3),
                                 -_as_int(item.get("score")), item.get("slug") or ""))
    summary = {
        "pages": len(pages),
        "must": sum(1 for item in pages if item.get("priority") == "must"),
        "review": sum(1 for item in pages if item.get("priority") == "review"),
        "pending_approval": sum(_as_int(item.get("pending")) for item in pages),
        "pages_pending": sum(1 for item in pages if _as_int(item.get("pending")) > 0),
        "over_tokens": sum(_as_int(item.get("over_tokens")) for item in pages),
        "empty_chunks": sum(_as_int(item.get("empty_chunks")) for item in pages),
        "figures_missing": sum(_as_int(item.get("figures_missing")) for item in pages),
        "bad_assets": sum(_as_int(item.get("bad_assets")) for item in pages),
        "stale_paths": sum(1 for item in pages if item.get("stale_path")),
        "issues": sum(_as_int(item.get("issue_count")) for item in pages),
        "unregistered": len(unregistered),
    }
    value = {"pages": pages, "summary": summary, "unregistered": unregistered}
    QUALITY_CACHE.update({"at": now, "value": value})
    return value


def links_payload(url: str, prefix: str | None) -> dict:
    from dji_ingest.clean import discover_links
    from dji_ingest.fetch import capture, load_snapshot, slug_for, validate_url
    validate_url(url)
    cached = next((item.parent for item in snapshot_files()
                   if json.loads(item.read_text(encoding="utf-8")).get("source_url") == url), None)
    snapshot = load_snapshot(cached) if cached else capture(
        url, WORKSPACE / "snapshots", slug_for(url))
    return discover_links(snapshot.html, snapshot.final_url, prefix or None)


def workspace_payload() -> dict:
    snapshots = []
    for item in snapshot_files()[:5]:
        data = json.loads(item.read_text(encoding="utf-8"))
        snapshots.append({"directory": item.parent.name, "status": data.get("status"),
                          "method": data.get("method"), "captured_at": data.get("captured_at"),
                          "source_url": data.get("source_url"),
                          "content_sha256": data.get("content_sha256"),
                          "normalized_sha256": data.get("normalized_sha256"),
                          "content_selector": data.get("content_selector")})
    merged = []
    for item in merged_files()[:5]:
        data = json.loads(metadata_path(item).read_text(encoding="utf-8"))
        chapters: dict[str, int] = {}
        for entry in data.get("chunks", []):
            chapters[entry.get("chapter") or ""] = chapters.get(entry.get("chapter") or "", 0) + 1
        merged.append({"file": str(item.relative_to(ROOT)).replace("\\", "/"),
                       "merged_at": data.get("merged_at"), "chunks": len(data.get("chunks", [])),
                       "chapters": chapters})
    return {"snapshots": snapshots, "merged": merged}


def service_status() -> dict:
    if time.time() - SERVICES_CACHE["at"] < 5 and SERVICES_CACHE["value"]:
        return SERVICES_CACHE["value"]
    bge = {"ok": False, "detail": "未响应"}
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=2) as response:
            body = json.loads(response.read().decode("utf-8"))
            bge = {"ok": body.get("status") == "ok", "detail": body.get("model", "")}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        bge["detail"] = str(exc)
    milvus = {"ok": False, "detail": "端口不可达"}
    try:
        with socket.create_connection(("127.0.0.1", 19530), timeout=2):
            milvus = {"ok": True, "detail": "127.0.0.1:19530"}
    except OSError as exc:
        milvus["detail"] = str(exc)
    containers = []
    try:
        output = subprocess.run(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"],
                                capture_output=True, text=True, timeout=6)
        containers = [line.split("\t", 1) for line in output.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError):
        containers = []
    value = {"bge": bge, "milvus": milvus,
             "containers": [{"name": name, "status": status} for name, status in containers]}
    SERVICES_CACHE.update({"at": time.time(), "value": value})
    return value


def active_payload(config: str | None = None) -> dict:
    target = resolve_config(config)
    if (time.time() - ACTIVE_CACHE["at"] < 5 and ACTIVE_CACHE["value"]
            and ACTIVE_CACHE["config"] == str(target)):
        return ACTIVE_CACHE["value"]
    from dji_ingest.publish import status
    try:
        value = status(target)
    except Exception as exc:  # noqa: BLE001 - the console must stay usable when the index is down
        value = {"error": f"{type(exc).__name__}: {exc}"}
    # Expose the chunk ids actually stored in the active release, so the UI can tell
    # whether an approved page is already published instead of comparing timestamps only.
    try:
        from dji_ingest.publish import _modules
        releases = _modules()[3]
        _, _, _, records, _ = _read_release(target, releases)
        value["chunk_ids"] = [record.get("chunk_id") for record in records
                              if record.get("chunk_id")]
    except Exception:  # noqa: BLE001 - keep active status usable even if local records are absent
        value["chunk_ids"] = []
    ACTIVE_CACHE.update({"at": time.time(), "config": str(target), "value": value})
    return value


def index_payload(config: str | None) -> dict:
    """Show what is actually stored in the active release, without guessing."""
    from dji_ingest.publish import _modules, settings
    releases = _modules()[3]
    target = resolve_config(config)
    _, directory, manifest, records, _ = _read_release(target, releases)
    local = {name: (directory / name).stat().st_size
             for name in ("chunks.jsonl", "bm25.json", "manifest.json") if (directory / name).exists()}
    return {
        "config": config or "sandbox",
        "release_id": manifest.get("release_id"),
        "corpus_version": manifest.get("corpus_version"),
        "embedding_version": manifest.get("embedding_version"),
        "schema_version": manifest.get("schema_version"),
        "collection": manifest.get("collection"),
        "milvus_uri": manifest.get("milvus_uri"),
        "dimension": (manifest.get("embedding") or {}).get("dimension"),
        "model": (manifest.get("embedding") or {}).get("model"),
        "metric": "COSINE",
        "chunks": len(records),
        "max_tokens_observed": manifest.get("max_tokens_observed"),
        "published_at": manifest.get("published_at"),
        "local_files": local,
        "settings": {"tokenizer": str(settings(target).tokenizer_path),
                     "data_dir": str(settings(target).data_dir)},
    }


def _read_release(target: Path, releases):
    from dji_ingest.publish import settings
    current = settings(target)
    directory, manifest, records, bm25 = releases.active_release(current)
    return current, directory, manifest, records, bm25


def vector_check(config: str | None) -> dict:
    """Count real vectors in the active Milvus collection using the project's own reader."""
    from dji_ingest.publish import _modules
    corpus, embeddings, milvus, releases, load_settings = _modules()
    current, directory, manifest, records, _ = _read_release(resolve_config(config), releases)
    dense = milvus.MilvusIndex(current)
    try:
        dense.validate(manifest["collection"], records, manifest["corpus_version"],
                       manifest["embedding_version"])
        vectors = dense.read_vectors(manifest["collection"], records, manifest["corpus_version"],
                                     manifest["embedding_version"])
        dims = {len(vector) for vector in vectors}
        return {"ok": len(vectors) == len(records) and dims == {current.bge_dimension},
                "vectors": len(vectors), "chunks": len(records),
                "dimensions": sorted(dims), "collection": manifest["collection"]}
    finally:
        dense.close()


def job_summary(job: dict) -> dict:
    return {key: value for key, value in job.items() if key != "log_path"}


def build_argv(payload: dict) -> tuple[str, list[str]]:
    command = payload.get("command")
    argv = [sys.executable, "-m", "dji_ingest"]
    argv += ["--config", str(resolve_config(payload.get("config")))]
    if command == "run":
        argv += ["run", payload["url"]] if payload.get("url") else ["run"]
        if payload.get("max_tokens"):
            argv += ["--max-tokens", str(int(payload["max_tokens"]))]
        return "采集并清洗网页", argv
    if command == "clean":
        argv += ["clean", str(workspace_path(payload["snapshot"]))]
        return "重新分块", argv
    if command == "batch":
        urls = [str(item).strip() for item in (payload.get("urls") or []) if str(item).strip()]
        if not urls:
            raise ValueError("缺少要解析的网页链接。")
        if len(urls) > 200:
            raise ValueError("一次最多解析 200 个链接。")
        argv += ["batch", *urls]
        return f"批量解析 {len(urls)} 个网页", argv
    if command == "approve":
        if not str(payload.get("evidence", "")).strip():
            raise ValueError("批准必须填写依据。")
        argv += ["approve", "--review", str(workspace_path(payload["review"])),
                 "--evidence", str(payload["evidence"]).strip()]
        return "记录人工批准", argv
    if command == "edit":
        if not str(payload.get("chunk_id", "")).strip():
            raise ValueError("缺少要编辑的块 ID。")
        argv += ["edit", "--review", str(workspace_path(payload["review"])),
                 "--chunk-id", str(payload["chunk_id"]).strip()]
        content = payload.get("content")
        if content is None or not str(content).strip():
            raise ValueError("修改后的正文不能为空。")
        argv += ["--content", str(content)]
        aliases = payload.get("aliases")
        if isinstance(aliases, list):
            argv += ["--aliases", *[str(item).strip() for item in aliases if str(item).strip()]]
        note = str(payload.get("note", "")).strip()
        if note:
            argv += ["--note", note]
        return "人工修正块", argv
    if command == "preview":
        reviews = [item for item in (payload.get("reviews") or [payload.get("review")]) if item]
        if not reviews:
            raise ValueError("缺少核验文档路径。")
        argv += ["preview"]
        for review in reviews:
            argv += ["--review", str(workspace_path(review))]
        if payload.get("merged"):
            argv += ["--merged", str(workspace_path(payload["merged"]))]
        return "合并预览校验", argv
    if command == "publish":
        if payload.get("confirm") is not True:
            raise ValueError("发布必须显式确认。")
        argv += ["publish", "--merged", str(workspace_path(payload["merged"])), "--confirm"]
        return "发布新版本", argv
    if command == "rollback":
        if payload.get("confirm") is not True:
            raise ValueError("回退必须显式确认。")
        argv += ["rollback", "--to", str(payload["release_id"]), "--confirm"]
        return "回退活动版本", argv
    if command == "verify":
        if not str(payload.get("query", "")).strip():
            raise ValueError("检索词不能为空。")
        argv += ["verify", str(payload["query"]).strip()]
        if payload.get("chapter"):
            argv += ["--chapter", str(payload["chapter"])]
        return "检索验证", argv
    if command == "status":
        argv += ["status"]
        return "查询活动版本", argv
    raise ValueError(f"不支持的命令：{command}")


def start_job(payload: dict) -> dict:
    name, argv = build_argv(payload)
    identifier = uuid4().hex[:12]
    log_dir = WORKSPACE / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{identifier}.log"
    environment = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
    job = {"id": identifier, "name": name, "command": payload.get("command"),
           "argv": " ".join(argv[2:]), "status": "running", "started_at": time.time(),
           "finished_at": None, "returncode": None, "log_path": str(log_path)}
    with JOBS_LOCK:
        JOBS[identifier] = job
    with log_path.open("w", encoding="utf-8") as stream:
        stream.write(f"$ {' '.join(argv)}\n\n")
        stream.flush()
        process = subprocess.Popen(argv, cwd=str(ROOT), stdout=stream, stderr=subprocess.STDOUT,
                                   env=environment)

    def wait() -> None:
        code = process.wait()
        with JOBS_LOCK:
            job.update(status="done" if code == 0 else "failed", returncode=code,
                       finished_at=time.time())

    threading.Thread(target=wait, daemon=True).start()
    return job_summary(job)


def job_detail(identifier: str, limit: int = 400) -> dict:
    with JOBS_LOCK:
        job = JOBS.get(identifier)
    if job is None:
        raise ValueError("任务不存在。")
    lines = []
    try:
        lines = Path(job["log_path"]).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    return {**job_summary(job), "log": "\n".join(lines[-limit:]), "log_lines": len(lines)}


class Handler(BaseHTTPRequestHandler):
    server_version = "KnowledgeConsole/1.0"

    def log_message(self, *args) -> None:  # keep the terminal readable
        pass

    def _send(self, status: int, body, content_type: str = "application/json; charset=utf-8") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _asset(self, asset_id: str) -> None:
        """Proxy a private MinIO object; the browser never sees MinIO credentials or bucket."""
        from dji_ingest import assets as asset_store
        keys = asset_store.asset_keys(WORKSPACE, asset_id)
        if not keys:
            self._send(404, {"error": "资产未登记。"})
            return
        service = asset_store.client()
        for key in keys:
            try:
                response = service.get_object(asset_store.DEFAULT_BUCKET, key)
            except Exception:
                continue
            try:
                payload = response.read()
                media = response.headers.get("Content-Type", "application/octet-stream")
            finally:
                response.close()
                response.release_conn()
            self._send(200, payload, media)
            return
        self._send(404, {"error": "资产在 MinIO 中不存在。"})

    def _static(self, relative: str) -> None:
        target = (STATIC / relative).resolve()
        if STATIC.resolve() not in target.parents:
            self._send(403, {"error": "forbidden"})
            return
        types = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
        if not target.is_file():
            self._send(404, {"error": "not found"})
            return
        self._send(200, target.read_bytes(), types.get(target.suffix, "application/octet-stream"))

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path in ("/", "/index.html"):
                self._static("index.html")
            elif parsed.path.startswith("/assets/"):
                self._static(parsed.path[len("/assets/"):])
            elif parsed.path == "/api/state":
                with JOBS_LOCK:
                    jobs = [job_summary(job) for job in
                            sorted(JOBS.values(), key=lambda item: item["started_at"], reverse=True)]
                config = query.get("config", ["sandbox"])[0]
                self._send(200, {"config": config,
                                 "services": service_status(), "active": active_payload(config),
                                 "workspace": workspace_payload(), "jobs": jobs,
                                 "server_time": time.time()})
            elif parsed.path == "/api/chunks":
                self._send(200, chunks_payload(query.get("review", [None])[0]))
            elif parsed.path == "/api/asset":
                self._asset(query.get("id", [""])[0])
            elif parsed.path == "/api/reviews":
                self._send(200, {"reviews": reviews_payload()})
            elif parsed.path == "/api/quality":
                self._send(200, quality_payload())
            elif parsed.path == "/api/index":
                self._send(200, index_payload(query.get("config", ["sandbox"])[0]))
            elif parsed.path == "/api/index/vectors":
                self._send(200, vector_check(query.get("config", ["sandbox"])[0]))
            elif parsed.path == "/api/links":
                url = (query.get("url", [""])[0] or "").strip()
                if not url:
                    self._send(400, {"error": "缺少网页 URL。"})
                    return
                self._send(200, links_payload(url, query.get("prefix", [""])[0]))
            elif parsed.path == "/api/jobs":
                with JOBS_LOCK:
                    jobs = [job_summary(job) for job in
                            sorted(JOBS.values(), key=lambda item: item["started_at"], reverse=True)]
                self._send(200, {"jobs": jobs})
            elif parsed.path.startswith("/api/jobs/"):
                self._send(200, job_detail(parsed.path.rsplit("/", 1)[-1]))
            elif parsed.path == "/api/search":
                from dji_ingest.publish import verify
                text = (query.get("q", [""])[0] or "").strip()
                if not text:
                    self._send(400, {"error": "检索词不能为空。"})
                    return
                chapter = query.get("chapter", [""])[0] or None
                limit = min(max(int(query.get("limit", ["5"])[0] or 5), 1), 20)
                config = query.get("config", ["sandbox"])[0]
                self._send(200, verify(text, chapter, limit, resolve_config(config)))
            else:
                self._send(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001 - report, never crash the console
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler
        parsed = urlparse(self.path)
        if parsed.path != "/api/jobs":
            self._send(404, {"error": "not found"})
            return
        try:
            length = min(int(self.headers.get("Content-Length") or 0), MAX_BODY)
            payload = json.loads(self.rfile.read(length) or b"{}")
            self._send(200, start_job(payload))
        except (ValueError, json.JSONDecodeError) as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="知识入库本地控制台（仅监听 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args(argv)
    if args.host != "127.0.0.1":
        parser.error("控制台只允许监听 127.0.0.1。")
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"控制台已启动：http://{args.host}:{args.port}/  （Ctrl+C 退出）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
