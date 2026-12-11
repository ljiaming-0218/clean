"""Command line entry: capture, clean, approve, preview, publish, roll back, verify."""

from __future__ import annotations

import argparse
import json
import sys
from hashlib import sha256
from pathlib import Path

from . import IngestError
from .artifacts import load_registry, update_registry, write_review
from .clean import TokenCounter, build_chunks, normalized_text, parse_page
from .fetch import capture, load_snapshot, slug_for

DEFAULT_URL = ("https://developer.dji.com/doc/cloud-api-tutorial/cn/feature-set/"
               "pilot-feature-set/pilot-access-to-cloud.html")
DEFAULT_WORKSPACE = Path(__file__).resolve().parents[1] / "workspace"


def _ensure_assets(snapshot, workspace: Path, *, write: bool = True) -> dict:
    """Store originals in MinIO, then attach their ids to this snapshot.

    Content-addressed ids stay stable for unchanged bytes. When assets.json is
    missing, re-store originals so assets that failed in an older run get another
    chance, then merge any older registry refs for previews and real runs.
    """
    from . import assets as asset_store
    from urllib.parse import urljoin
    from bs4 import BeautifulSoup

    path = snapshot.directory / "assets.json"
    if path.exists():
        stored = asset_store.load_assets(snapshot)
        if stored:
            return stored

    registered = load_registry(workspace).get("assets") or {}
    if write:
        # Re-store originals so assets that failed in an older snapshot get another
        # chance. Content-addressed ids stay stable for unchanged bytes.
        refs = asset_store.store_snapshot_assets(
            snapshot, asset_store.client(), asset_store.DEFAULT_BUCKET)
        for key, reference in registered.items():
            refs.setdefault(key, reference)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"bucket": asset_store.DEFAULT_BUCKET, "assets": refs,
                                    "failures": []}, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
        asset_store.register_assets(workspace, refs)
        return refs

    refs: dict[str, dict] = {}
    soup = BeautifulSoup(snapshot.html, "html.parser")
    if registered.get("html:snapshot"):
        refs["html:snapshot"] = registered["html:snapshot"]
    for node in soup.select(".vuepress-mermaid[data-code]"):
        code = node.get("data-code") or ""
        digest = sha256(code.encode("utf-8")).hexdigest()[:16]
        key = f"mermaid:{node.get('id') or f'auto-{digest}'}:{digest}"
        if registered.get(key):
            refs[key] = registered[key]
    for image in soup.find_all("img"):
        src = (image.get("src") or "").strip()
        if not src:
            continue
        key = f"img:{urljoin(snapshot.final_url, src)}"
        if registered.get(key):
            refs[key] = registered[key]
    return refs


def _clean(snapshot, slug: str, title: str | None, max_tokens: int, hard_limit: int,
           workspace: Path, *, preview_only: bool = False) -> dict:
    from .publish import settings
    from . import assets as asset_store
    counter = TokenCounter(settings().tokenizer_path)
    refs = _ensure_assets(snapshot, workspace, write=not preview_only)
    page = parse_page(snapshot.html, snapshot.final_url, title, refs)
    normalized = normalized_text(page)
    digest = sha256(normalized.encode("utf-8")).hexdigest()
    base = {"slug": slug, "chapter": page.title, "normalized_sha256": digest,
            "sections": len(page.sections), "blocks": len(page.blocks)}
    if preview_only:
        return base
    chunks, warnings = build_chunks(page, slug, counter, max_tokens=max_tokens, hard_limit=hard_limit)
    destination, summary = write_review(chunks, page, snapshot, slug, workspace / "review", warnings)
    (snapshot.directory / "normalized.txt").write_text(normalized, encoding="utf-8")
    capture_path = snapshot.directory / "capture.json"
    metadata = json.loads(capture_path.read_text(encoding="utf-8"))
    metadata["normalized_sha256"] = digest
    capture_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary.update(base)
    summary["chunk_ids"] = [chunk.chunk_id for chunk in chunks]
    return summary


def _run_one(url: str, args, slug: str) -> dict:
    snapshot = capture(url, args.workspace / "snapshots", slug,
                       timeout=args.timeout, channel=args.browser_channel,
                       html_file=getattr(args, "html", None))
    preview = _clean(snapshot, slug, args.title, args.max_tokens, args.hard_limit,
                     args.workspace, preview_only=True)
    previous = load_registry(args.workspace).get(slug)
    if (previous and not getattr(args, "force", False)
            and previous.get("normalized_sha256") == preview["normalized_sha256"]
            and Path(previous.get("review_file", "")).exists()):
        return {"status": "unchanged", "url": url, **previous,
                "snapshot_directory": str(snapshot.directory.resolve())}
    summary = _clean(snapshot, slug, args.title, args.max_tokens, args.hard_limit, args.workspace)
    summary["url"] = url
    summary["status"] = "captured"
    update_registry(args.workspace, summary)
    return summary


def cmd_run(args) -> int:
    slug = args.slug or slug_for(args.url)
    print(json.dumps(_run_one(args.url, args, slug), ensure_ascii=False, indent=2))
    return 0


def cmd_batch(args) -> int:
    captured, failed, used = [], [], set()
    for url in args.urls:
        base = slug_for(url)
        slug, index = base, 2
        while slug in used:
            slug, index = f"{base}-{index}", index + 1
        used.add(slug)
        try:
            captured.append(_run_one(url, args, slug))
        except (IngestError, OSError, ValueError, KeyError) as exc:
            failed.append({"url": url, "error": str(exc)})
    print(json.dumps({"captured": captured, "failed": failed}, ensure_ascii=False, indent=2))
    return 1 if failed else 0


def cmd_links(args) -> int:
    from .clean import discover_links
    if args.source.is_dir():
        snapshot = load_snapshot(args.source)
    else:
        snapshot = capture(str(args.source), args.workspace / "snapshots", slug_for(str(args.source)),
                           timeout=args.timeout, channel=args.browser_channel)
    print(json.dumps(discover_links(snapshot.html, snapshot.final_url, args.prefix),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_clean(args) -> int:
    snapshot = load_snapshot(args.snapshot)
    slug = args.slug or slug_for(snapshot.source_url)
    summary = _clean(snapshot, slug, args.title, args.max_tokens, args.hard_limit, args.workspace)
    summary["url"] = snapshot.source_url
    summary["status"] = "rechunked"
    update_registry(args.workspace, summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_approve(args) -> int:
    from .publish import approve
    print(json.dumps(approve(args.review, args.evidence, args.config), ensure_ascii=False, indent=2))
    return 0


def cmd_edit(args) -> int:
    from .publish import settings
    from .editing import edit_chunk
    config = settings(args.config)
    content = args.content
    if content is not None:
        from pathlib import Path as _Path
        if args.content_file:
            content = _Path(args.content_file).read_text(encoding="utf-8")
    result = edit_chunk(
        args.review, args.chunk_id, content=content, aliases=args.aliases,
        note=args.note, hard_limit=args.hard_limit,
        tokenizer_path=config.tokenizer_path)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_preview(args) -> int:
    from .publish import preview
    output = args.merged or args.workspace / "merged" / "corpus.review.md"
    result = preview(args.review, output, args.title, args.config)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_publish(args) -> int:
    from .publish import publish
    if not args.confirm:
        raise IngestError("发布会切换活动索引指针，请加 --confirm 明确确认。")
    print(json.dumps(publish(args.merged, args.config), ensure_ascii=False, indent=2))
    return 0


def cmd_rollback(args) -> int:
    from .publish import rollback
    if not args.confirm:
        raise IngestError("回退会切换活动索引指针，请加 --confirm 明确确认。")
    print(json.dumps(rollback(args.release_id, args.config), ensure_ascii=False, indent=2))
    return 0


def cmd_verify(args) -> int:
    from .publish import verify
    print(json.dumps(verify(args.query, args.chapter, args.limit, args.config),
                     ensure_ascii=False, indent=2))
    return 0


def cmd_status(args) -> int:
    from .publish import status
    print(json.dumps(status(args.config), ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="清洗 DJI 上云 API 网页并合并发布到 Fly_Agent 网页知识库。")
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE, help="快照与核验文档目录")
    parser.add_argument("--config", type=Path, help="Fly_Agent 知识库 .env 路径")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="渲染网页、清洗分块并写出待核验文档")
    run.add_argument("url", nargs="?", default=DEFAULT_URL)
    run.add_argument("--slug", help="块 ID 前缀，默认取 URL 文件名")
    run.add_argument("--title", help="覆盖页面标题（chapter）")
    run.add_argument("--html", type=Path, help="改用本地 HTML 快照，跳过浏览器")
    run.add_argument("--timeout", type=float, default=60)
    run.add_argument("--browser-channel", choices=["auto", "msedge", "chrome", "chromium"], default="auto")
    run.add_argument("--max-tokens", type=int, default=380, help="分块目标 token 上限")
    run.add_argument("--hard-limit", type=int, default=512, help="BGE 硬上限，超过即失败")
    run.add_argument("--force", action="store_true", help="正文未变化也强制重新分块")
    run.set_defaults(func=cmd_run)

    clean = commands.add_parser("clean", help="对已有快照重新分块")
    clean.add_argument("snapshot", type=Path)
    clean.add_argument("--slug")
    clean.add_argument("--title")
    clean.add_argument("--max-tokens", type=int, default=380)
    clean.add_argument("--hard-limit", type=int, default=512)
    clean.set_defaults(func=cmd_clean)

    batch = commands.add_parser("batch", help="批量渲染多个网页，每个页面生成一份核验文档")
    batch.add_argument("urls", nargs="+")
    batch.add_argument("--title", help="覆盖页面标题（chapter）")
    batch.add_argument("--timeout", type=float, default=60)
    batch.add_argument("--browser-channel", choices=["auto", "msedge", "chrome", "chromium"], default="auto")
    batch.add_argument("--max-tokens", type=int, default=380)
    batch.add_argument("--hard-limit", type=int, default=512)
    batch.add_argument("--force", action="store_true", help="正文未变化也强制重新分块")
    batch.set_defaults(func=cmd_batch)

    links = commands.add_parser("links", help="列出页面内同站章节链接，用于多章节采集")
    links.add_argument("source", type=Path, help="快照目录或网页 URL")
    links.add_argument("--prefix", help="只保留该路径前缀下的链接")
    links.add_argument("--timeout", type=float, default=60)
    links.add_argument("--browser-channel", choices=["auto", "msedge", "chrome", "chromium"], default="auto")
    links.set_defaults(func=cmd_links)

    approve = commands.add_parser("approve", help="记录人工批准（必须给出依据）")
    approve.add_argument("--review", type=Path, required=True)
    approve.add_argument("--evidence", required=True)
    approve.set_defaults(func=cmd_approve)

    edit = commands.add_parser("edit", help="人工修正一个块，并使其审批失效")
    edit.add_argument("--review", type=Path, required=True)
    edit.add_argument("--chunk-id", required=True)
    edit.add_argument("--content", help="新正文；单行传入，用 --content-file 传多行")
    edit.add_argument("--content-file", type=Path, help="从文件读取新正文")
    edit.add_argument("--aliases", nargs="*", help="新别名列表，留空数组可清空")
    edit.add_argument("--note", default="", help="修改说明，写入审计记录")
    edit.add_argument("--hard-limit", type=int, default=512)
    edit.set_defaults(func=cmd_edit)

    preview = commands.add_parser("preview", help="合并已批准文档并校验，不触碰 Milvus 与活动指针")
    preview.add_argument("--review", type=Path, action="append", required=True)
    preview.add_argument("--merged", type=Path, help="合并语料输出路径")
    preview.add_argument("--title", default="合并语料")
    preview.set_defaults(func=cmd_preview)

    publish = commands.add_parser("publish", help="构建两路索引并原子切换活动版本")
    publish.add_argument("--merged", type=Path, required=True)
    publish.add_argument("--confirm", action="store_true")
    publish.set_defaults(func=cmd_publish)

    rollback = commands.add_parser("rollback", help="回退到指定 release_id")
    rollback.add_argument("--to", dest="release_id", required=True)
    rollback.add_argument("--confirm", action="store_true")
    rollback.set_defaults(func=cmd_rollback)

    verify = commands.add_parser("verify", help="用真实检索验证新知识可被召回")
    verify.add_argument("query")
    verify.add_argument("--chapter")
    verify.add_argument("--limit", type=int, default=5)
    verify.set_defaults(func=cmd_verify)

    status = commands.add_parser("status", help="查看活动版本与各章节块数")
    status.set_defaults(func=cmd_status)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (IngestError, OSError, ValueError, KeyError) as exc:
        print(f"知识入库失败：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"知识入库失败（{type(exc).__name__}）：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
