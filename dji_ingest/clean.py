"""Turn one rendered documentation page into reviewable, self-contained chunks."""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup, NavigableString, Tag

from . import IngestError

CONTENT_SELECTORS = (".theme-default-content", "article", "main", ".markdown-body", "[role=main]")
DROP_SELECTORS = (".header-anchor", ".external-link-icon-sr-only", "svg", "script", "style",
                  "nav", "aside", "footer", "header", "button", ".medium-zoom-overlay")
# Keep inline Mermaid SVGs in the page soup; node_lines() still drops them to avoid duplication.
PAGE_DROP_SELECTORS = tuple(selector for selector in DROP_SELECTORS if selector != "svg")
SKIP_TAGS = {"script", "style", "nav", "aside", "footer", "header", "svg", "button", "noscript", "br", "hr"}
BLOCK_TAGS = {"p", "li", "ul", "ol", "dl", "dd", "dt", "blockquote", "pre", "table", "center",
              "figure", "div", "section", "article", "main", "h1", "h2", "h3", "h4", "h5", "h6"}
HEADING = re.compile(r"h([1-6])")
SENTENCE_END = re.compile(r"(?<=[。；;！!？?])")
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")
ALIAS_RULES = (
    ("gb/t 28181", ("gb28181", "gb/t 28181", "28181")),
    ("28181", ("28181",)),
    ("webrtc", ("webrtc",)),
    ("whip", ("whip",)),
    ("声网", ("agora", "声网")),
    ("agora", ("agora", "声网")),
    ("rtmp", ("rtmp",)),
    ("hls", ("hls",)),
    ("http-flv", ("flv", "http-flv")),
    ("jsbridge", ("jsbridge",)),
    ("mqtt", ("mqtt",)),
    ("video_quality", ("video_quality",)),
    ("live_start_push", ("live_start_push",)),
    ("live_capacity", ("live_capacity",)),
    ("live_url", ("live_url",)),
    ("live_type", ("live_type",)),
)


@dataclass
class Block:
    kind: str                      # text | item | code | table_row | diagram | figure
    anchor: str | None
    heading_path: list[str]
    lines: list[str] = field(default_factory=list)
    links: list[dict] = field(default_factory=list)
    figures: list[dict] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    table_no: int | None = None
    row_start: int | None = None
    row_end: int | None = None
    asset_id: str | None = None
    extraction_method: str | None = None


@dataclass
class Chunk:
    chunk_id: str
    source_key: str
    kind: str                      # prose_section | table_row | image
    chapter: str
    heading_path: list[str]
    anchor: str | None
    content: str
    raw_lines: list[str]
    links: list[dict]
    figures: list[dict]
    issues: list[str]
    token_estimate: int
    aliases: list[str] = field(default_factory=list)
    table_no: int | None = None
    row_start: int | None = None
    row_end: int | None = None
    asset_id: str | None = None
    extraction_method: str | None = None


@dataclass
class ParsedPage:
    title: str
    blocks: list[Block]
    sections: list[dict]           # [{level, title, anchor, path}]
    warnings: list[str]


class TokenCounter:
    """Count exactly what the BGE service will see, so a build never fails on length."""

    def __init__(self, tokenizer_path: Path):
        try:
            from tokenizers import Tokenizer
            data = tokenizer_path.read_bytes()
            self.tokenizer = Tokenizer.from_str(data.decode("utf-8"))
        except (OSError, ValueError, ImportError) as exc:
            raise IngestError(f"无法加载 BGE tokenizer：{tokenizer_path}") from exc
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()

    def count(self, text: str) -> int:
        return len(self.tokenizer.encode(text, add_special_tokens=True).ids)


def collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def derive_aliases(text: str) -> list[str]:
    """Deterministic aliases from known DJI terms and code identifiers in the block."""
    lowered = collapse(text).lower()
    aliases: list[str] = []
    for needle, values in ALIAS_RULES:
        if needle in lowered:
            aliases.extend(values)
    aliases.extend(match.group() for match in IDENTIFIER.finditer(text)
                   if "_" in match.group() or match.group().lower() in {"jsbridge", "mqtt", "agora", "whip"})
    return sorted(dict.fromkeys(aliases))


_OCR_ENGINE = None
_OCR_CACHE: dict[str, list[str]] = {}
OCR_MAX_BYTES = 8 * 1024 * 1024


def _ocr_engine():
    global _OCR_ENGINE
    if _OCR_ENGINE is False:
        return None
    if _OCR_ENGINE is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
            _OCR_ENGINE = RapidOCR()
        except Exception:
            _OCR_ENGINE = False
    return _OCR_ENGINE


def ocr_image(url: str) -> list[str]:
    """Best-effort OCR for raster figures; returns [] when unavailable or unreadable."""
    if url in _OCR_CACHE:
        return _OCR_CACHE[url]
    engine = _ocr_engine()
    if engine is None:
        return []
    lines: list[str] = []
    descriptor, path = tempfile.mkstemp(suffix=".png")
    try:
        request = Request(url, headers={"User-Agent": "FlyAgentKnowledgeIngest/1.0"})
        with urlopen(request, timeout=20) as response:
            payload = response.read(OCR_MAX_BYTES + 1)
        if len(payload) > OCR_MAX_BYTES:
            return []
        os.write(descriptor, payload)
        os.close(descriptor)
        descriptor = -1
        result, _ = engine(path)
        lines = [collapse(item[1]) for item in (result or [])
                 if len(item) > 2 and item[1] and float(item[2]) >= 0.6]
        lines = list(dict.fromkeys(lines))
    except Exception:
        lines = []
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        Path(path).unlink(missing_ok=True)
    _OCR_CACHE[url] = lines
    return lines


def node_lines(node: Tag) -> list[str]:
    """Visible text of one block, one entry per visual line, never empty."""
    clone = BeautifulSoup(str(node), "html.parser")
    for tag in clone.select(", ".join(DROP_SELECTORS)):
        tag.decompose()
    for br in clone.find_all("br"):
        br.replace_with("\n")
    for img in clone.find_all("img"):
        img.replace_with(" ")
    for block in clone.find_all(["p", "div", "li", "pre", "tr", "td", "th"]):
        block.insert_before("\n")
        block.insert_after("\n")
    return [line for line in (collapse(raw) for raw in clone.get_text().splitlines()) if line]


def figures_in(node: Tag, base_url: str, assets: dict[str, dict] | None = None) -> tuple[list[dict], list[str]]:
    figures, issues = [], []
    assets = assets or {}
    for img in node.find_all("img"):
        src = (img.get("src") or "").strip()
        if not src:
            issues.append("图片缺少 src，未登记。")
            continue
        url = urljoin(base_url, src)
        if urlsplit(url).scheme not in {"http", "https"}:
            issues.append(f"图片地址不是 HTTP/HTTPS，未登记：{src}")
            continue
        alt = collapse(img.get("alt") or "")
        caption = None
        figure = img.find_parent("figure")
        if figure and figure.find("figcaption"):
            caption = collapse(figure.find("figcaption").get_text(" "))
        entry = {"src": url, "alt": alt or None, "caption": caption}
        reference = assets.get(f"img:{url}")
        if reference:
            entry["asset_id"] = reference.get("asset_id")
            entry["extraction_method"] = reference.get("extraction_method")
        recognized = ocr_image(url)
        if recognized:
            entry["ocr_lines"] = recognized
        figures.append(entry)
        if not alt:
            issues.append(f"配图缺少 alt 文本，图片内容需人工确认：{url}")
    return figures, issues


def diagram_text(node: Tag) -> list[str]:
    """Read labels from an inline Mermaid/SVG diagram; arrows and layout stay in the image."""
    labels: list[str] = []
    for child in node.select("svg text, svg tspan, svg title"):
        value = collapse(child.get_text(" "))
        if value and value not in labels:
            labels.append(value)
    return labels


_MERMAID_PARTICIPANT = re.compile(r"^participant\s+(\S+)(?:\s+as\s+(.+))?$", re.I)
_MERMAID_MESSAGE = re.compile(r"^(\S+)\s*(-->>|->>|-->|->|--x|-x|--\)|-\))\s*(\S+)\s*:\s*(.+)$")
_MERMAID_NOTE = re.compile(r"^note\s+(?:over|right\s+of|left\s+of)\s+(.+?)\s*:\s*(.+)$", re.I)
_MERMAID_SKIP = re.compile(r"^(sequenceDiagram|participant|actor|activate|deactivate|autonumber|"
                           r"alt|else|end|loop|par|and|opt|rect|linkStyle|%%|\{)", re.I)


def parse_mermaid_code(code: str) -> list[str]:
    """Turn Mermaid sequence source into fact lines that keep direction and payload.

    This is the highest-fidelity extraction: arrows, participants, Topic and Method are
    all original source text, not OCR guesses. Control keywords are dropped because they
    carry no domain fact.
    """
    lines: list[str] = []
    names: dict[str, str] = {}

    def label(key: str) -> str:
        return names.get(key, key)

    for raw in code.splitlines():
        line = collapse(raw.replace("<br/>", " ").replace("<br>", " ").replace("<br />", " "))
        if not line:
            continue
        participant = _MERMAID_PARTICIPANT.match(line)
        if participant:
            key = participant.group(1)
            names[key] = collapse(participant.group(2)) if participant.group(2) else key
            continue
        message = _MERMAID_MESSAGE.match(line)
        if message:
            source, arrow, target, text = message.groups()
            relation = {"-->>": "发送", "->>": "发送", "-->": "发送", "->": "发送",
                        "--x": "终止", "-x": "终止", "--)": "通知", "-)": "通知"}[arrow]
            text = collapse(text)
            lines.append(f"{label(source)} {relation} {label(target)}：{text}")
            continue
        note = _MERMAID_NOTE.match(line)
        if note:
            lines.append(f"注：{collapse(note.group(1))} {collapse(note.group(2))}")
            continue
        if _MERMAID_SKIP.match(line):
            continue
        lines.append(line)
    return list(dict.fromkeys(lines))


def links_in(node: Tag, base_url: str) -> tuple[list[dict], list[str]]:
    links, issues = [], []
    for link in node.find_all("a"):
        if "header-anchor" in (link.get("class") or []):
            continue
        label = " ".join(node_lines(link))
        href = (link.get("href") or "").strip()
        if not href:
            issues.append(f"链接“{label or '链接'}”地址为空，未补造官网地址。")
            continue
        url = urljoin(base_url, href)
        if urlsplit(url).scheme not in {"http", "https"}:
            issues.append(f"链接“{label}”不是 HTTP/HTTPS 地址，已仅保留文字。")
            continue
        item = {"text": label, "url": url}
        if item not in links:
            links.append(item)
    return links, issues


class PageParser:
    def __init__(self, base_url: str, title: str, assets: dict[str, dict] | None = None):
        self.base_url = base_url
        self.title = title
        self.assets = assets or {}
        self.headings: list[tuple[int, str]] = [(1, title)]
        self.anchor: str | None = None
        self.blocks: list[Block] = []
        self.sections: list[dict] = []
        self.warnings: list[str] = []
        self.table_no = 0

    def path(self) -> list[str]:
        return [label for _, label in self.headings]

    def add(self, kind: str, lines: list[str], node: Tag | None, *, figures=None,
            links=None, extra_issues=(), table_no=None, row_start=None, row_end=None,
            asset_id=None, extraction_method=None) -> None:
        block = Block(kind, self.anchor, self.path(), list(lines), table_no=table_no,
                      row_start=row_start, row_end=row_end,
                      asset_id=asset_id, extraction_method=extraction_method)
        if node is not None:
            block.figures, figure_issues = figures_in(node, self.base_url, self.assets)
            block.links, link_issues = links_in(node, self.base_url)
            block.issues.extend(figure_issues + link_issues)
        if figures:
            block.figures.extend(figures)
        if links:
            block.links.extend(links)
        if kind != "image":
            ocr_lines = [line for figure in block.figures for line in figure.get("ocr_lines", [])]
            for line in ocr_lines:
                if line not in block.lines:
                    block.lines.append(line)
            if ocr_lines:
                block.issues.append("图片已 OCR 提取文字；布局与箭头关系未索引，需人工核对。")
        block.issues.extend(extra_issues)
        self.warnings.extend(block.issues)
        if lines or block.figures:
            self.blocks.append(block)

    def add_heading(self, node: Tag) -> None:
        level = int(HEADING.fullmatch(node.name).group(1))
        label = " ".join(node_lines(node))
        if not label:
            return
        while self.headings and self.headings[-1][0] >= level:
            self.headings.pop()
        self.headings.append((level, label))
        self.anchor = node.get("id") or None
        self.sections.append({"level": level, "title": label, "anchor": self.anchor, "path": self.path()})

    def add_leaf(self, node: Tag) -> None:
        self.add("text", node_lines(node), node)

    def add_figure(self, node: Tag) -> None:
        figures, issues = figures_in(node, self.base_url, self.assets)
        ocr_lines = [line for figure in figures for line in figure.get("ocr_lines", [])]
        reference = next((figure for figure in figures if figure.get("asset_id")), None)
        self.add("image", ocr_lines, None, figures=figures, extra_issues=issues,
                 asset_id=reference.get("asset_id") if reference else None,
                 extraction_method="ocr" if ocr_lines else None)

    def add_diagram(self, node: Tag) -> None:
        """Three-tier waterfall: source code > SVG labels > skip, never invent a caption."""
        code = (node.get("data-code") or "").strip()
        identity = node.get("id") or None
        reference = self.assets.get(f"mermaid:{identity}") if identity else None
        asset_id = reference.get("asset_id") if reference else None
        if code:
            lines = parse_mermaid_code(code)
            method = "mermaid_code"
            issues = ["已从 Mermaid 源码提取参与者、箭头方向与 Topic/Method；图形样式未索引。"]
        else:
            lines = diagram_text(node)
            method = "svg_text" if lines else None
            issues = ["仅从 SVG 文本节点提取标签；箭头与布局关系未索引，需结合原文核对。"]
        if not lines:
            self.warnings.append("内嵌 Mermaid 图未提取到文字，已跳过。")
            return
        self.add("image", lines, None, extra_issues=issues,
                 asset_id=asset_id, extraction_method=method)

    def add_media(self, node: Tag) -> None:
        """A video/audio element carries no retrievable text; register its address only.

        Without this a page that is nothing but <video> tags produced zero blocks and the
        whole page failed with "没有生成任何文本块".
        """
        sources = [node.get("src")] + [item.get("src") for item in node.find_all("source")]
        urls = [urljoin(self.base_url, src.strip()) for src in sources if src and src.strip()]
        if not urls:
            self.warnings.append("视频缺少 src，未登记。")
            return
        label = collapse(node.get("title") or node.get("aria-label") or "")
        prefix = f"{label} " if label else ""
        self.add("text", [f"{prefix}视频地址：{url}" for url in urls], None,
                 extra_issues=["该处仅含视频，已登记视频地址，未提取画面内容。"])

    def add_table(self, node: Tag) -> None:
        rows = []
        for row in node.find_all("tr"):
            cells = [" ".join(node_lines(cell)) for cell in row.find_all(["td", "th"], recursive=False)]
            cells = [cell for cell in cells if cell]
            if cells:
                rows.append(cells)
        if not rows:
            self.warnings.append("表格没有可解析的行，未生成文本块。")
            return
        self.table_no += 1
        headers = rows[0]
        figures, figure_issues = figures_in(node, self.base_url, self.assets)
        links, link_issues = links_in(node, self.base_url)
        data_rows = rows[1:] if len(rows) > 1 else rows
        for offset, cells in enumerate(data_rows, 1):
            line = ("；".join(f"{name}：{value}" for name, value in zip(headers, cells))
                    if len(cells) == len(headers) and len(rows) > 1
                    else "；".join(cells))
            self.add("table_row", [line], None, figures=figures if offset == 1 else None,
                     links=links if offset == 1 else None,
                     extra_issues=(figure_issues + link_issues) if offset == 1 else (),
                     table_no=self.table_no, row_start=offset, row_end=offset)

    def walk_item(self, node: Tag) -> None:
        own = BeautifulSoup(str(node), "html.parser").li
        for nested in own.find_all(["ul", "ol"]):
            nested.decompose()
        self.add("item", node_lines(own), own)
        for nested in node.find_all(["ul", "ol"], recursive=False):
            self.walk_list(nested)

    def walk_list(self, node: Tag) -> None:
        for child in node.children:
            if isinstance(child, Tag) and child.name == "li":
                self.walk_item(child)
            elif isinstance(child, Tag) and child.name not in SKIP_TAGS:
                self.walk(child)

    def walk(self, node: Tag) -> None:
        for child in node.children:
            if isinstance(child, NavigableString):
                text = collapse(str(child))
                if text:
                    self.add("text", [text], None)
                continue
            if not isinstance(child, Tag) or child.name in SKIP_TAGS:
                continue
            if "header-anchor" in (child.get("class") or []):
                continue
            if HEADING.fullmatch(child.name):
                self.add_heading(child)
            elif child.name == "table":
                self.add_table(child)
            elif child.name == "pre":
                self.add("code", node_lines(child), child)
            elif child.name == "img":
                self.add_figure(child)
            elif child.name in {"video", "audio"}:
                self.add_media(child)
            elif "vuepress-mermaid" in (child.get("class") or []):
                self.add_diagram(child)
            elif child.name == "li":
                self.walk_item(child)
            elif child.name in {"ul", "ol"}:
                self.walk_list(child)
            elif child.find(BLOCK_TAGS):
                self.walk(child)
            else:
                self.add_leaf(child)


def content_root(soup: BeautifulSoup) -> Tag:
    for selector in CONTENT_SELECTORS:
        candidate = soup.select_one(selector)
        if candidate is not None:
            return candidate
    if soup.body is not None:
        return soup.body
    raise IngestError("没有找到正文容器，请检查快照或改用浏览器渲染。")


def page_title(soup: BeautifulSoup, override: str | None) -> str:
    if override:
        return override
    for selector in (".page-top h1", "h1"):
        heading = soup.select_one(selector)
        if heading and collapse(heading.get_text(" ")):
            return collapse(heading.get_text(" "))
    return collapse(soup.title.get_text()) if soup.title else "网页文档"


def parse_page(html: str, base_url: str, title: str | None = None,
               assets: dict[str, dict] | None = None) -> ParsedPage:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.select(", ".join(PAGE_DROP_SELECTORS)):
        tag.decompose()
    parser = PageParser(base_url, page_title(soup, title), assets)
    parser.walk(content_root(soup))
    return ParsedPage(parser.title, parser.blocks, parser.sections,
                      list(dict.fromkeys(parser.warnings)))


def discover_links(html: str, base_url: str, prefix: str | None = None) -> dict:
    """Same-site documentation links on the page, sidebar included, for multi-chapter capture."""
    soup = BeautifulSoup(html, "html.parser")
    base = urlsplit(base_url)
    root = prefix or base.path.rsplit("/", 1)[0] + "/"
    seen, links = {urlunsplit((base.scheme, base.netloc, base.path, "", ""))}, []
    for anchor in soup.find_all("a"):
        href = (anchor.get("href") or "").strip()
        if not href or href.startswith("#"):
            continue
        parts = urlsplit(urljoin(base_url, href))
        if parts.scheme not in {"http", "https"} or parts.hostname != base.hostname:
            continue
        name = parts.path.rsplit("/", 1)[-1]
        if not parts.path.startswith(root) or ("." in name and not name.endswith((".html", ".htm"))):
            continue
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        if url in seen:
            continue
        seen.add(url)
        links.append({"url": url, "text": collapse(anchor.get_text(" "))})
    return {"base_url": base_url, "prefix": root, "links": links}


SOFT_BREAK = re.compile(r"[，,；;、。！？!?\s]")


def _split_long(text: str, budget: int, counter: TokenCounter) -> list[str]:
    """Cut one oversized line near the token budget, preferring punctuation boundaries.

    The previous implementation stepped through the text by a fixed character count,
    which shredded long single-line content (e.g. a JSON enum in one table cell) into
    2-3 character fragments and left trailing spaces on the pieces.
    """
    pieces, start, size = [], 0, len(text)
    while start < size:
        low, high, end = start + 1, size, start + 1
        while low <= high:
            middle = (low + high) // 2
            if counter.count(text[start:middle]) <= budget:
                end, low = middle, middle + 1
            else:
                high = middle - 1
        cut = end
        if end < size:
            for match in reversed(list(SOFT_BREAK.finditer(text, start, end))):
                if match.end() > start:
                    cut = match.end()
                    break
        piece = text[start:cut].strip()
        if piece:
            pieces.append(piece)
        start = cut
    return pieces


def _split_lines(lines: list[str], budget: int, counter: TokenCounter) -> list[list[str]]:
    """Split one oversized block into pieces that each fit the token budget."""
    pieces, current = [], []
    for line in lines:
        for sentence in filter(None, (part.strip() for part in SENTENCE_END.split(line))):
            if not sentence:
                continue
            if counter.count(sentence) > budget:
                if current:
                    pieces.append(current)
                    current = []
                for fragment in _split_long(sentence, budget, counter):
                    pieces.append([fragment])
                continue
            if current and counter.count("\n".join(current + [sentence])) > budget:
                pieces.append(current)
                current = []
            current.append(sentence)
    if current:
        pieces.append(current)
    fallback = [line.strip() for line in lines if line.strip()]
    return pieces or [fallback]


def _prefix(heading_path: list[str]) -> str:
    parts: list[str] = []
    for label in heading_path:
        if not parts or parts[-1] != label:
            parts.append(label)
    return " > ".join(parts) + "："


def _render(prefix: str, blocks: list[Block], links: list[dict] | None = None) -> tuple[str, list[dict]]:
    """Chunk text keeps the original wording and appends the links the page itself gave."""
    body = "\n".join(line.strip() for block in blocks if block.kind != "figure"
                     for line in block.lines if line.strip())
    if links is None:
        links = []
        for block in blocks:
            for link in block.links:
                if link not in links:
                    links.append(link)
    content = prefix + body
    if links:
        content += "\n参考链接：" + "；".join(f"[{link['text']}]({link['url']})" for link in links)
    return content, links



def build_chunks(page: ParsedPage, slug: str, counter: TokenCounter, *, max_tokens: int = 380,
                 hard_limit: int = 512) -> tuple[list[Chunk], list[str]]:
    """Group blocks per section, keep every chunk self-contained and under the token ceiling."""
    groups: list[tuple[tuple, list[Block]]] = []
    for block in page.blocks:
        key = (block.anchor, tuple(block.heading_path))
        separate = block.kind in {"image"}
        if block.kind == "table_row":
            # 相邻且属于同一张表的行归入一组，由下方预算逻辑合并成块，
            # 避免每个表格行都生成一个只有十几个 token 的碎片块。
            merged = (groups and groups[-1][0] == key
                      and groups[-1][1][0].kind == "table_row"
                      and groups[-1][1][0].table_no == block.table_no)
            if merged:
                groups[-1][1].append(block)
            else:
                groups.append((key, [block]))
            continue
        if (groups and groups[-1][0] == key and not separate
                and groups[-1][1][0].kind not in {"table_row", "image"}):
            groups[-1][1].append(block)
        else:
            groups.append((key, [block]))

    chunks: list[Chunk] = []
    warnings: list[str] = []
    sequences: dict[tuple, int] = {}
    for (anchor, path), blocks in groups:
        prefix = _prefix(list(path))
        budget = max_tokens - counter.count(prefix)
        if budget < 60:
            raise IngestError(f"小节标题过长，无法在 {max_tokens} token 内生成块：{path}")

        pieces: list[list[Block]] = []
        current: list[Block] = []
        pending: list[Block] = []

        def flush() -> None:
            nonlocal current, pending
            if current:
                pieces.append(current + pending)
            elif pending:
                pieces.append(list(pending))
            current, pending = [], []

        for block in blocks:
            if block.kind == "image":
                flush()
                for index, part in enumerate(_split_lines(block.lines, max(60, budget - 40), counter)):
                    piece = Block("image", block.anchor, block.heading_path, part,
                                  [], [], block.issues,
                                  asset_id=block.asset_id,
                                  extraction_method=block.extraction_method)
                    if index:
                        piece.figures = []
                    pieces.append([piece])
                continue
            lines = block.lines
            if counter.count("\n".join(lines)) > budget:
                parts = _split_lines(lines, max(60, budget - 40), counter)
                for index, part in enumerate(parts):
                    piece = Block(block.kind, block.anchor, block.heading_path, part,
                                  block.links if index == 0 else [],
                                  block.figures if index == 0 else [],
                                  block.issues)
                    if current and counter.count(_render(prefix, current + [piece])[0]) > max_tokens:
                        flush()
                    current.append(piece)
                continue
            if current and counter.count(_render(prefix, current + [block])[0]) > max_tokens:
                flush()
            current.append(block)
        flush()

        for group in pieces:
            image_blocks = [block for block in group if block.kind == "image"]
            text_blocks = [block for block in group if block.kind not in {"figure", "image"}]
            figures = [figure for block in group for figure in block.figures]
            issues = list(dict.fromkeys(issue for block in group for issue in block.issues))
            table_blocks = [block for block in group if block.kind == "table_row"]
            method = next((block.extraction_method for block in image_blocks if block.extraction_method), None)
            asset_id = next((block.asset_id for block in image_blocks if block.asset_id), None)
            kind = ("image" if image_blocks else
                    "table_row" if table_blocks else
                    "prose_section" if text_blocks else "figure")
            if kind in {"image", "figure"}:
                body = "\n".join(line.strip() for block in image_blocks for line in block.lines
                                 if line.strip())
                if body:
                    content = prefix + body
                    raw_lines = body.splitlines()
                else:
                    issues.append("图片未提取到文字，仅登记资产，内容需人工确认。")
                    names = "、".join(figure["alt"] or "未命名配图" for figure in figures)
                    content = f"{prefix}图片资产（{names or '无说明'}）未提取到文字，需人工确认。"
                    raw_lines = []
                links = []
            else:
                content, links = _render(prefix, group)
                if counter.count(content) > max_tokens and links:
                    # Reference links can push an otherwise valid chunk over the size
                    # target. Keep them in metadata, but first try rendering the body
                    # alone; if the body itself is still too large, retain only links
                    # actually mentioned in it.
                    body = _render(prefix, group, [])[0]
                    if counter.count(body) <= max_tokens:
                        content = body
                    else:
                        referenced = [link for link in links if link["text"] in body]
                        content, links = _render(prefix, group, referenced)
                raw_lines = [line for block in text_blocks for line in block.lines]
            sequence_key = (anchor, kind)
            sequences[sequence_key] = sequences.get(sequence_key, 0) + 1
            sequence = sequences[sequence_key]
            anchor_id = anchor or "root"
            label = {"table_row": "row", "prose_section": "prose", "image": "img", "figure": "fig"}[kind]
            chunk_id = f"{slug}-{anchor_id}-{label}-{sequence:02d}"
            source_key = f"{slug}|{anchor_id}|{kind}|{sequence:02d}"
            tokens = counter.count(content)
            if tokens > hard_limit:
                raise IngestError(f"块 {chunk_id} 长度 {tokens} token，超过上限 {hard_limit}。")
            chunks.append(Chunk(chunk_id, source_key, kind, page.title, list(path), anchor, content,
                                raw_lines, links, figures, issues, tokens,
                                aliases=derive_aliases(content),
                                table_no=next((block.table_no for block in table_blocks
                                               if block.table_no is not None), None),
                                row_start=min((block.row_start for block in table_blocks
                                               if block.row_start is not None), default=None),
                                row_end=max((block.row_end for block in table_blocks
                                             if block.row_end is not None), default=None),
                                asset_id=asset_id, extraction_method=method))

    covered = {chunk.anchor for chunk in chunks}
    for section in page.sections:
        if section["anchor"] not in covered:
            warnings.append(f"小节“{section['title']}”没有可入库的正文或配图，未生成块。")
    return chunks, warnings


def normalized_text(page: ParsedPage) -> str:
    return "\n".join(line for block in page.blocks for line in block.lines)
