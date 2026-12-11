"""Render one documentation page with a real browser and keep the evidence on disk."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from . import IngestError

READY_SELECTOR = ".theme-default-content"
FALLBACK_SELECTORS = ("article", "main", ".markdown-body", "[role=main]")
USER_AGENT = "FlyAgentKnowledgeIngest/1.0"

# The page is client rendered, so a fixed sleep is not evidence of a complete DOM.
STABILITY_SCRIPT = """(selector) => new Promise((resolve, reject) => {
    const root = document.querySelector(selector);
    if (!root) { reject(new Error('content root missing')); return; }
    let elapsed = 0, stable = 0, last = '';
    const timer = setInterval(() => {
        const now = root.textContent.length + '|' + root.querySelectorAll('img').length;
        stable = now === last ? stable + 1 : 0;
        last = now; elapsed += 200;
        if (stable >= 3) { clearInterval(timer); resolve(); }
        else if (elapsed >= 15000) { clearInterval(timer); reject(new Error('正文持续变化，无法确认快照完整性')); }
    }, 200);
})"""


@dataclass
class Snapshot:
    source_url: str
    final_url: str
    captured_at: str
    directory: Path
    html: str
    sha256: str
    method: str


def slug_for(url: str) -> str:
    stem = Path(urlsplit(url).path).stem
    return re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-") or "web-document"


def validate_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise IngestError("请提供完整的 HTTP/HTTPS 网页 URL，且不要包含账号密码。")


def _launch(playwright, channel: str):
    channels = [channel] if channel != "auto" else ["msedge", "chrome", "chromium"]
    failures = []
    for candidate in channels:
        try:
            return playwright.chromium.launch(
                headless=True, **({"channel": candidate} if candidate != "chromium" else {}))
        except Exception as exc:
            failures.append(f"{candidate}: {str(exc).splitlines()[0]}")
    raise IngestError("没有可用浏览器。可安装 Edge/Chrome，或运行 python -m playwright install chromium。\n"
                      + "\n".join(failures))


def _wait_ready(page, timeout: float) -> str:
    for selector in (READY_SELECTOR, *FALLBACK_SELECTORS):
        try:
            page.wait_for_selector(selector, timeout=timeout * 1000)
            return selector
        except Exception:
            continue
    raise IngestError("页面渲染后没有找到正文容器（.theme-default-content / article / main）。")


def render_page(url: str, timeout: float, channel: str) -> tuple[str, str, str]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise IngestError("网页需要浏览器渲染。请先安装 playwright。") from exc
    with sync_playwright() as playwright:
        browser = _launch(playwright, channel)
        try:
            page = browser.new_page(locale="zh-CN", user_agent=USER_AGENT)
            page.set_default_timeout(timeout * 1000)
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            if response is not None and response.status >= 400:
                raise IngestError(f"浏览器访问返回 HTTP {response.status}。")
            selector = _wait_ready(page, timeout)
            page.evaluate(STABILITY_SCRIPT, selector)
            return page.content(), page.url, selector
        finally:
            browser.close()


def capture(url: str, root: Path, slug: str, *, timeout: float = 60, channel: str = "auto",
            html_file: Path | None = None) -> Snapshot:
    validate_url(url)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = root / f"{slug}-{stamp}-{uuid4().hex[:8]}"
    directory.mkdir(parents=True, exist_ok=False)
    metadata = {"source_url": url, "captured_at": datetime.now(timezone.utc).isoformat(), "status": "capturing"}
    try:
        if html_file is not None:
            raw = html_file.read_bytes()
            html = raw.decode("utf-8-sig")
            method, final_url, selector = "local_html", url, None
            metadata["input_file"] = str(html_file.resolve())
            metadata["input_sha256"] = sha256(raw).hexdigest()
        else:
            html, final_url, selector = render_page(url, timeout, channel)
            method = "browser_rendered"
        (directory / "content.html").write_text(html, encoding="utf-8")
        digest = sha256((directory / "content.html").read_bytes()).hexdigest()
        metadata.update(status="captured", method=method, final_url=final_url,
                        content_selector=selector, content_sha256=digest)
        (directory / "capture.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return Snapshot(url, final_url, metadata["captured_at"], directory, html, digest, method)
    except Exception as exc:
        metadata.update(status="failed", error=str(exc))
        (directory / "capture.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if isinstance(exc, IngestError):
            raise IngestError(f"{exc}\n诊断目录：{directory.resolve()}") from exc
        raise IngestError(f"采集失败：{exc}\n诊断目录：{directory.resolve()}") from exc


def load_snapshot(directory: Path) -> Snapshot:
    metadata = json.loads((directory / "capture.json").read_text(encoding="utf-8"))
    if metadata.get("status") != "captured":
        raise IngestError(f"快照目录状态不是 captured：{directory}")
    html = (directory / "content.html").read_text(encoding="utf-8")
    digest = sha256((directory / "content.html").read_bytes()).hexdigest()
    if digest != metadata.get("content_sha256"):
        raise IngestError(f"快照文件与记录哈希不一致：{directory}")
    return Snapshot(metadata["source_url"], metadata["final_url"], metadata["captured_at"],
                    directory, html, digest, metadata["method"])
