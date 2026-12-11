"""Content-addressed originals (images, diagram source, snapshot HTML) in private MinIO.

The bucket holds immutable evidence. Mutable state (approval, chunk mapping) stays in
workspace/registry.json. Nothing here touches the knowledge index or the active pointer.
"""

from __future__ import annotations

import io
import json
import os
import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import Request, urlopen

from . import IngestError

FLY_AGENT_ROOT = Path(os.environ.get("FLY_AGENT_ROOT", "D:/work/Fly_Agent"))
CONFIG_PATH = Path(os.environ.get("MINIO_CONFIG", str(FLY_AGENT_ROOT / ".env")))
DEFAULT_BUCKET = os.environ.get("DJI_ASSET_BUCKET", "dji-doc-assets")
PRESIGN_SECONDS = 15 * 60
MAX_ASSET_BYTES = 12 * 1024 * 1024
USER_AGENT = "FlyAgentKnowledgeIngest/1.0"
_SUFFIX = {"png": "png", "jpeg": "jpg", "jpg": "jpg", "gif": "gif",
           "webp": "webp", "svg": "svg", "html": "html", "text": "mmd"}


@dataclass
class AssetRef:
    asset_id: str
    minio_key: str
    kind: str
    media_type: str
    size: int
    source_url: str | None
    extraction_method: str


def load_config(path: Path | None = None) -> dict:
    source = Path(path) if path is not None else CONFIG_PATH
    values: dict[str, str] = {}
    if source.exists():
        for line in source.read_text(encoding="utf-8-sig").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    missing = [key for key in ("MINIO_ENDPOINT", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY")
               if not values.get(key)]
    if missing:
        raise IngestError(f"MinIO 配置缺少 {', '.join(missing)}：{source}")
    return values


def client(config: dict | None = None):
    try:
        from minio import Minio
    except ImportError as exc:
        raise IngestError("缺少 minio 客户端，请先安装 minio。") from exc
    cfg = config or load_config()
    secure = str(cfg.get("MINIO_SECURE", "false")).lower() in {"1", "true", "yes"}
    return Minio(cfg["MINIO_ENDPOINT"], access_key=cfg["MINIO_ACCESS_KEY"],
                 secret_key=cfg["MINIO_SECRET_KEY"], secure=secure)


def ensure_bucket(service, bucket: str = DEFAULT_BUCKET) -> str:
    if not service.bucket_exists(bucket):
        service.make_bucket(bucket)
    return bucket


def store_bytes(service, bucket: str, payload: bytes, kind: str, media_type: str,
                source_url: str | None, extraction_method: str) -> AssetRef:
    if not payload:
        raise IngestError("不能写入空资产。")
    digest = sha256(payload).hexdigest()
    base_type = media_type.split(";", 1)[0].strip().lower()
    suffix = _SUFFIX.get(base_type) or {"mermaid": "mmd", "html": "html",
                                        "image": base_type.split("/")[-1] or "bin"}.get(kind, "bin")
    key = f"{kind}/{digest[:2]}/{digest}.{suffix}"
    try:
        service.stat_object(bucket, key)
    except Exception:
        service.put_object(bucket, key, io.BytesIO(payload), len(payload), content_type=media_type)
    return AssetRef(digest, key, kind, media_type, len(payload), source_url, extraction_method)


def _fetch_image(url: str) -> tuple[bytes | None, str]:
    try:
        request = Request(quote(url, safe=":/?&=#%+@!$'()*+,;"),
                          headers={"User-Agent": USER_AGENT})
        with urlopen(request, timeout=20) as response:
            media = response.headers.get_content_type() or "application/octet-stream"
            payload = response.read(MAX_ASSET_BYTES + 1)
        if len(payload) > MAX_ASSET_BYTES:
            return None, media
        return payload, media
    except Exception:
        return None, "application/octet-stream"


def store_snapshot_assets(snapshot, service, bucket: str = DEFAULT_BUCKET) -> dict[str, dict]:
    """Persist every original once. Keys let the cleaner attach asset_id to each block."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(snapshot.html, "html.parser")
    refs: dict[str, dict] = {}
    failures: list[str] = []

    html_ref = store_bytes(service, bucket, snapshot.html.encode("utf-8"), "html",
                           "text/html; charset=utf-8", snapshot.source_url, "snapshot")
    refs["html:snapshot"] = asdict(html_ref)

    for node in soup.select(".vuepress-mermaid[data-code]"):
        code = node.get("data-code") or ""
        if not code.strip():
            failures.append("Mermaid 图的 data-code 为空，未存源码。")
            continue
        digest = sha256(code.encode("utf-8")).hexdigest()[:16]
        identity = node.get("id") or f"auto-{digest}"
        anchor = f"{snapshot.final_url}#{identity}" if identity else snapshot.final_url
        ref = store_bytes(service, bucket, code.encode("utf-8"), "mermaid",
                          "text/plain; charset=utf-8", anchor, "mermaid_code")
        refs[f"mermaid:{identity}:{digest}"] = asdict(ref)

    for image in soup.find_all("img"):
        src = (image.get("src") or "").strip()
        if not src:
            failures.append("图片缺少 src，未存原件。")
            continue
        url = urljoin(snapshot.final_url, src)
        if urlsplit(url).scheme not in {"http", "https"}:
            failures.append(f"图片地址不是 HTTP/HTTPS，未存原件：{src}")
            continue
        payload, media = _fetch_image(url)
        if payload is None:
            failures.append(f"图片下载失败或超过 {MAX_ASSET_BYTES} 字节，未存原件：{url}")
            continue
        ref = store_bytes(service, bucket, payload, "image", media, url, "ocr")
        refs[f"img:{url}"] = asdict(ref)

    (snapshot.directory / "assets.json").write_text(
        json.dumps({"bucket": bucket, "assets": refs, "failures": failures},
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return refs


def register_assets(workspace: Path, refs: dict[str, dict]) -> None:
    from .artifacts import load_registry, save_registry
    registry = load_registry(workspace)
    registry.setdefault("assets", {}).update(refs)
    save_registry(workspace, registry)


def load_assets(snapshot) -> dict[str, dict]:
    path = Path(snapshot.directory) / "assets.json"
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    assets = payload.get("assets")
    return assets if isinstance(assets, dict) else {}


def asset_keys(workspace: Path, asset_id: str) -> list[str]:
    """Resolve object keys from the registry; never guess or accept a client-supplied key."""
    from .artifacts import load_registry
    assets = load_registry(workspace).get("assets") or {}
    keys = [ref["minio_key"] for ref in assets.values()
            if isinstance(ref, dict) and ref.get("asset_id") == asset_id and ref.get("minio_key")]
    return list(dict.fromkeys(keys))


def signed_url(asset_id: str, workspace: Path, bucket: str = DEFAULT_BUCKET,
               config: Path | None = None) -> str:
    """Short-lived URL generated by the local console; the bucket stays private."""
    if not re.fullmatch(r"[0-9a-f]{64}", asset_id or ""):
        raise IngestError("资产 ID 格式不合法。")
    keys = asset_keys(workspace, asset_id)
    if not keys:
        raise IngestError("该资产未在注册表中登记。")
    service = client(load_config(config))
    ensure_bucket(service, bucket)
    for key in keys:
        try:
            service.stat_object(bucket, key)
        except Exception:
            continue
        return service.presigned_get_object(bucket, key, expires=PRESIGN_SECONDS)
    raise IngestError("该资产在 MinIO 中不存在。")
