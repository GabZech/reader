from __future__ import annotations

import ipaddress
import re
import socket
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC
from html.parser import HTMLParser
from itertools import groupby
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import feedparser
import httpx
import trafilatura
from lxml import etree
from lxml.html import fromstring, tostring

from app import diag
from app.db import (
    CAPTURED_SOURCE_ID,
    add_item_to_list,
    delete_youtube_shorts,
    find_item_id,
    newest_items_without_duration,
    newest_published_at,
    rss_sources,
    set_item_duration,
    stored_guids,
    upsert_item,
)

COMMON_FEED_PATHS = (
    "/feed",
    "/rss",
    "/feed.xml",
    "/atom.xml",
    "/index.xml",
    "/rss.xml",
)

ALLOWED_TAGS = {
    "p",
    "a",
    "br",
    "em",
    "strong",
    "code",
    "pre",
    "ul",
    "ol",
    "li",
    "h2",
    "h3",
    "blockquote",
    "img",
    "figure",
    "figcaption",
}

# Layout wrappers, not content. Newsletters (TLDR included) lay each
# section/item out in these instead of <p>/<h2-h3> tags. Dropping them
# outright (as if they were inline) ran every section's text together with
# no paragraph break, so hitting one now flushes any accumulated "loose"
# text (see _Sanitizer._flush_loose) into its own <p> first.
BLOCK_BOUNDARY_TAGS = {
    "div",
    "table",
    "tbody",
    "thead",
    "tfoot",
    "tr",
    "td",
    "th",
    "center",
    "section",
    "article",
    "header",
    "footer",
    "hr",
}

# In a newsletter, table/tr/td are near-always layout scaffolding (see
# BLOCK_BOUNDARY_TAGS above), so flattening them is correct there. A captured
# web article's table is usually real tabular content instead; flattening it
# the same way loses the row/column structure entirely (a comparison table
# reads back as a run of disconnected one-line paragraphs). sanitize_html's
# preserve_tables option moves these tags here instead, so a captured
# article keeps its tables as tables.
TABLE_TAGS = {"table", "thead", "tbody", "tfoot", "tr", "th", "td"}

# Tags whose entire contents are non-visible markup (CSS/JS/metadata) rather
# than article text. HTMLParser still delivers their inner text via
# handle_data even though the tags themselves are dropped, so without this
# the raw CSS/JS text (e.g. a `:root { ... }` reset block) leaks into the
# rendered article body as literal text.
SKIPPED_CONTENT_TAGS = {"style", "script", "head", "title"}

# Spellings that mean the same thing as one of ALLOWED_TAGS. Newsletters
# often use <h1>/<h4-h6> for section headers instead of the two heading
# levels this app supports, and <b>/<i> instead of <strong>/<em>.
TAG_ALIASES = {
    "h1": "h2",
    "h4": "h3",
    "h5": "h3",
    "h6": "h3",
    "b": "strong",
    "i": "em",
}

# Allowed tags that open/close a paragraph-level block of their own, as
# opposed to inline tags (a, br, em, strong, code, img) that live inside one.
BLOCK_TAGS = {"p", "h2", "h3", "li", "blockquote", "pre", "ul", "ol"}

# Newsletter headlines are frequently bolded via an inline style rather than
# a <strong>/<b> tag (e.g. a <span style="font-weight:700"> or a styled
# <a>), which the old sanitizer dropped along with every other attribute.
_BOLD_STYLE_RE = re.compile(r"font-weight\s*:\s*(bold|[6-9]00)", re.IGNORECASE)

# Section headers in table-based email layouts are centered via the
# deprecated `align="center"` attribute (old-school email HTML) or a
# `text-align:center` style, on a wrapper that gets dropped along with every
# other attribute - losing the centering along with it.
_CENTER_STYLE_RE = re.compile(r"text-align\s*:\s*center", re.IGNORECASE)

# Newsletters commonly hide an inbox-preview sentence ("preheader" text) off
# screen with one of these, meant to never actually render. Dropping the
# style attribute without noticing this used to leave that sentence as a
# stray, visible, out-of-place paragraph.
_HIDDEN_STYLE_RE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|mso-hide\s*:\s*all", re.IGNORECASE
)

# A paragraph that holds nothing but images, each optionally wrapped in a link:
# what a single newsletter table cell holding a social/footer icon becomes.
_ICON_PARAGRAPH_RE = re.compile(
    r'<p( style="text-align:center")?>'
    r"((?:\s*(?:<a(?: [^>]*)?>\s*<img [^>]*>\s*</a>|<img [^>]*>))+)"
    r"\s*</p>"
)

# Void elements never get a real closing tag in source, so a starttag call
# for one of these can't be paired with a matching endtag call - excluded
# from _Sanitizer's hidden-subtree depth counter to keep it balanced.
VOID_TAGS = {
    "br", "img", "hr", "meta", "link", "input",
    "area", "base", "col", "embed", "source", "track", "wbr",
}


def _is_bold(attrs: list[tuple[str, str | None]]) -> bool:
    style = _attr(attrs, "style") or ""
    return bool(_BOLD_STYLE_RE.search(style))


def _is_centered(tag: str, attrs: list[tuple[str, str | None]]) -> bool:
    if tag == "center":
        return True
    align = (_attr(attrs, "align") or "").strip().lower()
    if align == "center":
        return True
    style = _attr(attrs, "style") or ""
    return bool(_CENTER_STYLE_RE.search(style))


def _is_hidden(attrs: list[tuple[str, str | None]]) -> bool:
    style = _attr(attrs, "style") or ""
    return bool(_HIDDEN_STYLE_RE.search(style))


class _Sanitizer(HTMLParser):
    def __init__(self, preserve_tables: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        if preserve_tables:
            self._block_boundary_tags = BLOCK_BOUNDARY_TAGS - TABLE_TAGS
            self._block_tags = BLOCK_TAGS | TABLE_TAGS
        else:
            self._block_boundary_tags = BLOCK_BOUNDARY_TAGS
            self._block_tags = BLOCK_TAGS
        self._out: list[str] = []
        # Text/inline markup seen since the last paragraph boundary that
        # isn't already inside an explicit block tag (p/h2/h3/li/
        # blockquote/pre) - e.g. text sitting directly in a <td> or <div>.
        # Flushed into its own <p> at the next block boundary.
        self._loose: list[str] = []
        self._block_stack: list[str] = []
        self._skip_depth = 0
        # One entry per non-skipped starttag, recording whether it opened a
        # synthetic <strong> (for inline-style bold) that the matching
        # endtag needs to close.
        self._bold_wraps: list[bool] = []
        # One entry per currently-open layout wrapper (a BLOCK_BOUNDARY_TAG:
        # div/table/tr/td/...), recording whether THAT wrapper itself is
        # centered. Only these tags open a new centering scope; a heading or
        # paragraph inherits whichever scope directly encloses it. Without
        # this a newsletter's outermost centered wrapper (there to center
        # the whole email column on the page, not to center its text) would
        # leak into every paragraph anywhere inside it - a nested wrapper
        # that isn't itself centered has to be able to shadow that, not
        # inherit it.
        self._center_scopes: list[bool] = []
        # One entry per non-skipped starttag, recording whether it pushed a
        # scope above, so the matching endtag knows whether to pop one.
        self._center_pushes: list[bool] = []
        # Whether any text/tag emitted into the current loose run happened
        # while centered - carried into the <p> that _flush_loose produces.
        self._loose_centered = False
        # >0 while inside a hidden (display:none/visibility:hidden) subtree.
        # Once triggered, every starttag/endtag pair (except void elements,
        # which never get a matching endtag) adjusts this counter instead of
        # being processed, so nothing in a hidden wrapper - however deeply
        # nested, whatever the tags are - reaches the output.
        self._hidden_depth = 0
        # Layout-table rows only (newsletters; with preserve_tables a row is
        # real content and stays as it is). One entry per open <tr>: the
        # (start, end) span in self._out of each of its cells' output, so a
        # row of image-only cells can be joined into one line at </tr>.
        self._rows: list[list[tuple[int, int]]] = []
        # Start offset in self._out of each open <td>/<th>.
        self._cell_starts: list[int] = []

    def _current_centered(self) -> bool:
        return self._center_scopes[-1] if self._center_scopes else False

    def _emit(self, text: str) -> None:
        if self._block_stack:
            self._out.append(text)
        else:
            if self._current_centered():
                self._loose_centered = True
            self._loose.append(text)

    def _join_icon_cells(self, cells: list[tuple[int, int]]) -> None:
        """Put a row of image-only cells (social icons) on one line.

        Each cell flushes into its own paragraph, which stacks side-by-side
        icons in a column. When every non-empty cell of the row is a single
        image-only paragraph and there are at least two, merge them into one
        paragraph; any text in the row, or a stray gap, leaves it untouched.
        """
        filled = [(start, end) for start, end in cells if end > start]
        if len(filled) < 2:
            return
        lo, hi = filled[0][0], filled[-1][1]
        if hi - lo != len(filled) or any(end - start != 1 for start, end in filled):
            return
        matches = [_ICON_PARAGRAPH_RE.fullmatch(self._out[i]) for i in range(lo, hi)]
        if not all(matches):
            return
        centered = any(m.group(1) for m in matches)
        inner = " ".join(m.group(2).strip() for m in matches)
        open_tag = '<p style="text-align:center">' if centered else "<p>"
        self._out[lo:hi] = [f"{open_tag}{inner}</p>"]

    def _flush_loose(self) -> None:
        text = "".join(self._loose).strip()
        self._loose.clear()
        centered = self._loose_centered
        self._loose_centered = False
        if text:
            open_tag = '<p style="text-align:center">' if centered else "<p>"
            self._out.append(f"{open_tag}{text}</p>")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden_depth:
            if tag not in VOID_TAGS:
                self._hidden_depth += 1
            return
        if tag in SKIPPED_CONTENT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if _is_hidden(attrs):
            if tag not in VOID_TAGS:
                self._hidden_depth = 1
            return
        canonical = TAG_ALIASES.get(tag, tag)
        bold = canonical not in {"strong", "em"} and _is_bold(attrs)
        centers = _is_centered(canonical, attrs)
        pushes_scope = canonical in self._block_boundary_tags
        if pushes_scope:
            self._center_scopes.append(centers)
        self._center_pushes.append(pushes_scope)

        if canonical in self._block_boundary_tags:
            self._flush_loose()
            if canonical == "tr":
                self._rows.append([])
            elif canonical in {"td", "th"}:
                self._cell_starts.append(len(self._out))
        elif canonical in self._block_tags:
            self._flush_loose()
            self._block_stack.append(canonical)
            align = (
                ' style="text-align:center"'
                if self._current_centered() or centers
                else ""
            )
            self._out.append(f"<{canonical}{align}>")
        elif canonical in ALLOWED_TAGS:
            if canonical == "br":
                self._emit("<br>")
            elif canonical == "img":
                src = _attr(attrs, "src")
                alt = _attr(attrs, "alt") or ""
                if src:
                    self._emit(f'<img src="{_esc(src)}" alt="{_esc(alt)}">')
            elif canonical == "a":
                href = _attr(attrs, "href")
                if href and _is_safe_href(href):
                    self._emit(f'<a href="{_esc(href)}" rel="noreferrer">')
                else:
                    self._emit("<a>")
            else:
                self._emit(f"<{canonical}>")
        # else: unknown tag (e.g. span, font) - dropped, contents kept.

        wrapped = False
        if bold:
            self._emit("<strong>")
            wrapped = True
        self._bold_wraps.append(wrapped)

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_depth:
            if tag not in VOID_TAGS:
                self._hidden_depth -= 1
            return
        if tag in SKIPPED_CONTENT_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        canonical = TAG_ALIASES.get(tag, tag)
        if self._bold_wraps and self._bold_wraps.pop():
            self._emit("</strong>")
        if self._center_pushes and self._center_pushes.pop() and self._center_scopes:
            self._center_scopes.pop()

        if canonical in self._block_boundary_tags:
            self._flush_loose()
            if canonical in {"td", "th"} and self._cell_starts:
                start = self._cell_starts.pop()
                if self._rows:
                    self._rows[-1].append((start, len(self._out)))
            elif canonical == "tr" and self._rows:
                self._join_icon_cells(self._rows.pop())
        elif canonical in self._block_tags:
            if self._block_stack and self._block_stack[-1] == canonical:
                self._block_stack.pop()
                self._out.append(f"</{canonical}>")
        elif canonical in ALLOWED_TAGS and canonical not in {"br", "img"}:
            self._emit(f"</{canonical}>")

    def handle_data(self, data: str) -> None:
        if self._hidden_depth or self._skip_depth:
            return
        self._emit(_esc(data))

    def result(self) -> str:
        self._flush_loose()
        while self._block_stack:
            self._out.append(f"</{self._block_stack.pop()}>")
        return "".join(self._out)


_SAFE_LINK_SCHEMES = {"http", "https", "mailto"}
_URL_SCHEME_RE = re.compile(r"^([a-z][a-z0-9+.\-]*):")


def _is_safe_href(href: str) -> bool:
    """Whether a link target may be kept: relative, or http(s)/mailto. Browsers
    ignore leading control characters and spaces and any tab or newline inside
    a URL, so those are removed before the scheme is read; otherwise
    `java\\tscript:` would slip past."""
    cleaned = re.sub(r"[\x00-\x20]", "", href).lower()
    match = _URL_SCHEME_RE.match(cleaned)
    return match is None or match.group(1) in _SAFE_LINK_SCHEMES


def _attr(attrs: list[tuple[str, str | None]], name: str) -> str | None:
    for key, value in attrs:
        if key == name:
            return value
    return None


def _esc(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def sanitize_html(raw: str | None, *, preserve_tables: bool = False) -> str:
    if not raw:
        return ""
    parser = _Sanitizer(preserve_tables=preserve_tables)
    parser.feed(raw)
    parser.close()
    return parser.result()


def word_count(html: str) -> int:
    text = re.sub(r"<[^>]+>", " ", html)
    words = [part for part in text.split() if part]
    return len(words)


def _entry_html(entry) -> str:
    """The fullest body a feed entry carries. Substack (and others) put only a
    subtitle in <description> and the whole post in <content:encoded>, so the
    longest of the two wins rather than the description always."""
    candidates = [block.get("value") or "" for block in entry.get("content") or []]
    candidates.append(entry.get("summary") or entry.get("description") or "")
    return max(candidates, key=len)


def _feed_title(parsed: Any) -> str:
    """A YouTube playlist feed, such as a channel's long-form one, is titled just
    "Videos"; the channel's name is the feed's author."""
    title = parsed.feed.get("title") or "RSS"
    if str(parsed.feed.get("id") or "").startswith("yt:playlist:"):
        return parsed.feed.get("author") or title
    return title


def parse_feed(xml: str, source_id: str) -> list[dict[str, Any]]:
    parsed = feedparser.parse(xml)
    feed_title = _feed_title(parsed)
    entries = []
    for entry in parsed.entries:
        guid = entry.get("id") or entry.get("link") or entry.get("title")
        if not guid or is_youtube_short(entry.get("link")):
            continue
        body = sanitize_html(_entry_html(entry))
        image = _entry_image(entry)
        published = _entry_published(entry)
        author = entry.get("author")
        entries.append(
            {
                "source_id": source_id,
                "guid": str(guid),
                "title": entry.get("title") or "(untitled)",
                "author": author,
                "url": entry.get("link"),
                "published_at": published,
                "body_html": body,
                "image_url": image,
                "word_count": word_count(body),
                "feed_title": feed_title,
            }
        )
    return entries


def _newest_first(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(entry: dict[str, Any]) -> str:
        return entry.get("published_at") or ""

    return sorted(entries, key=key, reverse=True)


class BlockedAddress(httpx.ConnectError):
    """A fetch refused because its address is not on the public internet. A
    kind of connection error, so every caller treats it as unreachable."""


# Swapped in tests only, to answer fetches without a network.
_TRANSPORT: httpx.BaseTransport | None = None
MAX_REDIRECTS = 10


def _addresses(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as error:
        raise httpx.ConnectError(f"{host}: {error}") from error
    return [info[4][0] for info in infos]


def _check_public(url: httpx.URL) -> None:
    """Refuse an address the server alone can reach: itself, Fly's private
    network, a cloud metadata address, a home router. Every address the name
    resolves to must be public. A name that changes its answer between this
    check and the fetch (DNS rebinding) is not caught."""
    if url.scheme not in ("http", "https") or not url.host:
        raise BlockedAddress(f"not a web address: {url}")
    try:
        resolved = [str(ipaddress.ip_address(url.host))]  # an address, not a name
    except ValueError:
        resolved = _addresses(url.host)
    for raw in resolved:
        address = ipaddress.ip_address(raw.split("%", 1)[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if not address.is_global:
            raise BlockedAddress(f"{url.host} is not a public address")


# A page bigger than this is refused while it downloads. Cleaning a page costs
# several times its size in memory, and the host has about 65 MB to spare.
MAX_PAGE_BYTES = 8_000_000


class PageTooLarge(Exception):
    """The page is bigger than the server can safely read."""


def fetch_url(url: str, timeout: float = 8.0) -> tuple[str, str]:
    """Fetch a page from the public internet, following redirects by hand so
    that each hop is checked before it is asked. A page over MAX_PAGE_BYTES is
    refused as soon as it is known to be that big."""
    with httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        transport=_TRANSPORT,
        headers={
            "User-Agent": "reader/0.1",
            # Skips Google's EU cookie-consent redirect page, which otherwise
            # replaces the real page (and its feed link) for a YouTube channel URL.
            "Cookie": "SOCS=CAI",
        },
    ) as client:
        target = httpx.URL(url)
        for _hop in range(MAX_REDIRECTS + 1):
            _check_public(target)
            with client.stream("GET", target) as response:
                if response.has_redirect_location:
                    target = response.url.join(response.headers["location"])
                    last = response.request
                    continue
                response.raise_for_status()
                announced = response.headers.get("content-length", "")
                if announced.isdigit() and int(announced) > MAX_PAGE_BYTES:
                    raise PageTooLarge(f"{announced} bytes")
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > MAX_PAGE_BYTES:
                        raise PageTooLarge(f"over {MAX_PAGE_BYTES} bytes")
                    chunks.append(chunk)
                text = b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
                return str(response.url), text
        raise httpx.TooManyRedirects(f"more than {MAX_REDIRECTS} redirects", request=last)


def _fetch_longform_xml(feed_url: str, timeout: float = 8.0) -> str | None:
    """The long-form feed of a YouTube channel feed, or None when `feed_url` is
    not a channel or that feed is unreachable or empty."""
    longform = longform_feed_url(feed_url)
    if longform is None:
        return None
    try:
        _final_url, text = fetch_url(longform, timeout=timeout)
    except Exception:  # noqa: BLE001 - any failure falls back to the channel feed
        return None
    return text if feedparser.parse(text).entries else None


def fetch_feed_xml(url: str, timeout: float = 8.0) -> str:
    """A YouTube channel is read from its long-form feed, which has no Shorts, so
    the newest few really are videos. If that feed is unreachable or empty, the
    channel's own feed is used instead (parse_feed still drops its Shorts)."""
    text = _fetch_longform_xml(url, timeout)
    if text is not None:
        return text
    _final_url, text = fetch_url(url, timeout=timeout)
    return text


def _nearby_text(element) -> str:
    """The tail end of the nearest preceding element with real text, used as
    a fingerprint to relocate this position in the extracted output later.
    Climbs to the parent's own preceding siblings when this element has none
    of its own (e.g. a table sitting alone inside a <center> wrapper)."""
    node = element
    while node is not None:
        for sibling in node.itersiblings(preceding=True):
            text = " ".join(sibling.text_content().split())
            if len(text) > 20:
                return text[-40:]
        node = node.getparent()
    return ""


_TRACKING_IMAGE_HINTS = ("favicon", "1x1", "pixel", "spacer", "tracker")


def _image_src(img) -> str:
    """The real image URL for an <img>, preferring `data-src` over `src`
    when `src` is a lazy-load placeholder (a data: URI - a blank pixel or an
    empty inline SVG, swapped for the real image by JS after load)."""
    src = img.get("src") or ""
    if not src or src.startswith("data:"):
        return img.get("data-src") or ""
    return src


def _is_content_image(img) -> bool:
    """False for the usual non-article images (tracking pixels, favicons) a
    page carries alongside its real content. A cheap filter, not a precise
    one - it only needs to keep obvious chrome out of the candidate list."""
    src = _image_src(img)
    if not src or src.startswith("data:"):
        return False
    if img.get("width") in ("0", "1") or img.get("height") in ("0", "1"):
        return False
    lowered = src.lower()
    return not any(hint in lowered for hint in _TRACKING_IMAGE_HINTS)


def _find_content_root(tree):
    """Best guess at the element containing the article's real text: the
    parent shared by the most substantial paragraphs. Used to scope which
    images count as "part of the article" for the missing-image check below,
    since the raw page also carries images (nav, header, footer, widgets)
    that are correctly excluded from the captured body and must not be
    flagged as missing.

    Page builders (Squarespace, for one) split an article into many sibling
    blocks, text and images apart, so no single parent holds most of the
    text. When the busiest parent holds under half the paragraphs, climb to
    its nearest ancestor holding most of them: the wrapper around every
    block, image blocks included."""
    long_paragraphs = [
        p for p in tree.iter("p") if len(" ".join(p.text_content().split())) > 40
    ]
    parents = [p.getparent() for p in long_paragraphs if p.getparent() is not None]
    if not parents:
        return None
    root, count = Counter(parents).most_common(1)[0]
    if count * 2 >= len(parents):
        return root
    for ancestor in root.iterancestors():
        held = sum(1 for p in long_paragraphs if ancestor in p.iterancestors())
        if held * 5 >= len(parents) * 4:
            return ancestor
    return root


def _row_key(img) -> str:
    """Identifies which table row (if any) an image belongs to, so images
    that were laid out side by side (e.g. a 3-column image comparison) can
    be recovered the same way instead of stacking as separate blocks.
    Standalone images each get their own unique key.

    Uses getpath() rather than id(): lxml element proxies are recycled, so
    two getparent() calls for the very same underlying node can return
    distinct Python objects whose id() differs (or, once one is garbage
    collected, a later unrelated object can reuse that id and collide).
    getpath() is computed from tree position, not object identity, so it
    stays stable regardless.
    """
    node = img
    while node is not None:
        if node.tag == "tr":
            return node.getroottree().getpath(node)
        node = node.getparent()
    return img.getroottree().getpath(img)


def _image_candidates(tree, url: str) -> list[tuple[str, str, str]]:
    """Every content image within the article's own region, as (absolute
    url, nearby anchor text, row key) - checked after extraction to flag any
    that trafilatura drops, table-nested or not."""
    root = _find_content_root(tree)
    if root is None:
        return []
    candidates = []
    for img in root.iter("img"):
        if not _is_content_image(img):
            continue
        candidates.append((urljoin(url, _image_src(img)), _nearby_text(img), _row_key(img)))
    return candidates


def _hoist_table_images(tree) -> None:
    """Rewrite any <table> that contains an <img> into an equivalent <div>/<p>
    structure (one paragraph per cell, images and captions kept together, row
    order preserved), before trafilatura ever sees it. Mutates the tree.

    Works around a confirmed trafilatura defect: a table that mixes an
    image-only row with a text-only row gets dropped in its entirety -
    images and captions both - even though either row survives extraction
    fine on its own. Tables without images are left untouched, so genuine
    data tables keep their real markup.

    Best-effort, not a guarantee: trafilatura has been found to drop some
    content regardless of tag shape, table or not, for reasons not fully
    identified. `_image_candidates` is the real safety net; this just gives
    it less work to do.
    """
    tables = [t for t in tree.iter("table") if t.find(".//img") is not None]
    for table in tables:
        parent = table.getparent()
        if parent is None:
            continue
        replacement = etree.Element("div")
        for row in table.iter("tr"):
            row_div = etree.SubElement(replacement, "div")
            for cell in row.xpath("./td | ./th"):
                cell_p = etree.SubElement(row_div, "p")
                cell_p.text = cell.text
                for child in list(cell):
                    cell_p.append(child)
        replacement.tail = table.tail
        parent.replace(table, replacement)


# Block tags whose entire text trafilatura is known to un-bold/un-italicize
# when a single emphasis tag spans it completely - it treats full-block
# formatting as noise rather than emphasis. Covers an interview's bold
# question paragraphs, a fully italic editor's note, a bold FAQ list item,
# and a bold pull quote.
_RECOVERABLE_BLOCK_TAGS = ("p", "li", "blockquote")
_WRAP_TAG_GROUPS = (("strong", ("strong", "b")), ("em", ("em", "i")))


def _is_fully_wrapped(block, wrap_tags: tuple[str, ...]) -> bool:
    """True when every bit of a block's direct text sits inside one of
    `wrap_tags` in the original - the shape an interview's bold question
    takes (<p><strong>the whole question</strong></p>), as opposed to a
    block that merely bolds/italicizes one word or phrase inside otherwise
    plain text."""
    if block.text and block.text.strip():
        return False
    children = list(block)
    if not children:
        return False
    for child in children:
        if child.tag not in wrap_tags:
            return False
        if child.tail and child.tail.strip():
            return False
    return True


def _fully_wrapped_block_texts(tree) -> list[tuple[str, str, str]]:
    """(block tag, wrap tag, normalized text) for every <p>/<li>/<blockquote>
    in the original page whose entire text is bold or italic, used to
    recover them after extraction (see `_recover_wrapped_blocks`)."""
    found = []
    for block in tree.iter(*_RECOVERABLE_BLOCK_TAGS):
        for wrap_tag, wrap_tags in _WRAP_TAG_GROUPS:
            if _is_fully_wrapped(block, wrap_tags):
                text = " ".join(block.text_content().split())
                if text:
                    found.append((block.tag, wrap_tag, text))
                break
    return found


def _recover_wrapped_blocks(body: str, blocks: list[tuple[str, str, str]]) -> str:
    """Re-wrap a block in its emphasis tag when its text matches one
    trafilatura stripped whole-block bold/italic from (see
    `_fully_wrapped_block_texts`). Matches whitespace loosely, same as
    `_recover_missing_images`' anchor matching, since extraction can reflow
    the original's line wrapping."""
    for block_tag, wrap_tag, text in blocks:
        words = [re.escape(word) for word in _esc(text).split()]
        if not words:
            continue
        pattern = re.compile(
            rf"<{block_tag}(\s[^>]*)?>\s*" + r"\s+".join(words) + rf"\s*</{block_tag}>"
        )
        match = pattern.search(body)
        if not match or f"<{wrap_tag}>" in match.group(0):
            continue
        attrs = match.group(1) or ""
        open_tag = f"<{block_tag}{attrs}>"
        close_tag = f"</{block_tag}>"
        inner = match.group(0)[len(open_tag) : -len(close_tag)].strip()
        replacement = f"{open_tag}<{wrap_tag}>{inner}</{wrap_tag}>{close_tag}"
        body = body[: match.start()] + replacement + body[match.end() :]
    return body


def _recover_missing_images(body: str, candidates: list[tuple[str, str, str]]) -> str:
    """Embed any article image that didn't make it into the extracted body,
    as close as possible to where it belongs: right after the nearest
    preceding paragraph that did survive, or at the end of the article when
    that paragraph didn't survive either. Sourced directly from the
    original page's own URL, same as every image extraction does keep -
    nothing is downloaded or cached, so this carries the same trust and
    offline profile as the rest of the article, not a new one.

    Images that shared a table row (e.g. a side-by-side comparison) are
    recovered together in one flex row instead of stacking one per line,
    so a 3-column layout still reads as 3 columns.
    """
    missing = [(url, anchor, row) for url, anchor, row in candidates if _esc(url) not in body]
    for _row_key, group_iter in groupby(missing, key=lambda c: c[2]):
        group = list(group_iter)
        imgs_html = "".join(
            f'<img class="recovered-image" src="{_esc(url)}" alt="">' for url, _anchor, _row in group
        )
        notice = f'<div class="recovered-image-row">{imgs_html}</div>' if len(group) > 1 else imgs_html
        anchor = group[0][1]
        insert_at = None
        if anchor:
            # A whitespace run in the anchor may be a single space in the
            # source but a literal newline in the captured body (extraction
            # keeps the original text's own line wrapping inside a <p>), so
            # match whitespace loosely rather than requiring an exact run.
            words = [re.escape(word) for word in _esc(anchor).split()]
            match = re.search(r"\s+".join(words), body) if words else None
            if match is not None:
                close_idx = body.find("</p>", match.end())
                if close_idx != -1:
                    insert_at = close_idx + len("</p>")
        body = body[:insert_at] + notice + body[insert_at:] if insert_at is not None else body + notice
    return body


_X_HOSTS = {"x.com", "twitter.com", "www.x.com", "www.twitter.com"}


def _is_generic_x_title(url: str, title: str) -> bool:
    """Whether an X/Twitter page's title is X's own "Name (@handle) on X"
    boilerplate rather than a real headline. X localizes that wording and
    even its word order to the viewer's language, so it is recognised by
    the post author's handle from the URL instead of by any fixed phrasing."""
    parsed = urlparse(url)
    if parsed.netloc.lower() not in _X_HOSTS:
        return False
    handle = parsed.path.strip("/").split("/")[0]
    if not handle:
        return False
    return re.search(rf"[(（]@{re.escape(handle)}[)）]", title, re.IGNORECASE) is not None


def _synthesized_title(body: str) -> str | None:
    """A title from the article's own opening text, for pages (X/Twitter
    posts) whose page metadata never carries a real title - confirmed
    across several real posts to always be the generic "Name (@handle) on
    X" site boilerplate, not anything about the post's own content."""
    text = " ".join(re.sub(r"<[^>]+>", " ", body).split())
    if not text:
        return None
    match = re.match(r".{1,200}?[.!?](?=\s|$)", text)
    if match:
        return match.group(0).strip()
    truncated = text[:120]
    last_space = truncated.rfind(" ")
    if last_space > 0:
        truncated = truncated[:last_space]
    return truncated.strip() + "…"


def _extract_article(html: str, url: str):
    """Clean a page's HTML into the article view every item uses: the sanitized
    body (None when no text could be pulled out) and the page's metadata."""
    metadata = trafilatura.extract_metadata(html, default_url=url)
    body_source = html
    image_candidates: list[tuple[str, str]] = []
    wrapped_block_texts: list[tuple[str, str, str]] = []
    try:
        tree = fromstring(html)
    except Exception:  # noqa: BLE001 - arbitrary page HTML, any parse failure means skip the rewrite
        tree = None
    if tree is not None:
        image_candidates = _image_candidates(tree, url)
        wrapped_block_texts = _fully_wrapped_block_texts(tree)
        _hoist_table_images(tree)
        body_source = tostring(tree, encoding="unicode")
    # Links and inline bold/italics are dropped unless asked for; with
    # include_links a relative href also comes back absolute against `url`.
    extracted = trafilatura.extract(
        body_source,
        url=url,
        output_format="html",
        favor_recall=True,
        include_images=True,
        include_links=True,
        include_formatting=True,
    )
    body = sanitize_html(extracted, preserve_tables=True) if extracted else None
    if body and image_candidates:
        body = _recover_missing_images(body, image_candidates)
    if body and wrapped_block_texts:
        body = _recover_wrapped_blocks(body, wrapped_block_texts)
    return body, metadata


def capture_article(conn, url: str, html: str | None = None) -> tuple[int, str]:
    """Clean an arbitrary page (fetching it first if the caller has no rendered
    copy already) and file it under Read later. Idempotent per URL."""
    if html is None:
        _final_url, html = fetch_url(url)
    body, metadata = _extract_article(html, url)
    title = (metadata.title if metadata else None) or url
    if _is_generic_x_title(url, title):
        # X sets a real headline in og:description (matching an on-page <h1>)
        # for anything using its long-form Article format - a far more
        # reliable title than guessing from body text when it's there.
        description = ((metadata.description if metadata else None) or "").strip()
        if description:
            title = description
        elif body:
            title = _synthesized_title(body) or title
    upsert_item(
        conn,
        source_id=CAPTURED_SOURCE_ID,
        guid=url,
        title=title,
        author=metadata.author if metadata else None,
        url=url,
        published_at=metadata.date if metadata else None,
        body_html=body,
        image_url=metadata.image if metadata else None,
        word_count=word_count(body) if body else None,
        site_name=(metadata.sitename if metadata else None) or None,
    )
    item_id = find_item_id(conn, CAPTURED_SOURCE_ID, url)
    add_item_to_list(conn, item_id, "later")
    return item_id, title


def ingest_xml(
    conn,
    xml: str,
    source_id: str,
    limit: int | None = None,
) -> dict:
    entries = parse_feed(xml, source_id)
    feed_total = len(entries)
    ranked = _newest_first(entries)
    # First, so a stored Short never counts as the newest item.
    delete_youtube_shorts(conn, source_id)
    newest = newest_published_at(conn, source_id)
    if newest is None:
        # First import: `limit` is how many items to start with.
        kept = ranked if limit is None else ranked[:limit]
    else:
        # Later syncs bring in everything newer than what is stored, however
        # many, and refresh what is already there. No item is dropped to make room.
        known = stored_guids(conn, source_id)
        kept = [
            entry
            for entry in ranked
            if entry["guid"] in known or (entry["published_at"] or "") > newest
        ]
    created = 0
    if entries:
        feed_title = ranked[0]["feed_title"]
        row = conn.execute(
            "SELECT title, auto_title FROM sources WHERE id = ?", (source_id,)
        ).fetchone()
        if row is not None:
            title = feed_title if row["title"] == row["auto_title"] else row["title"]
            conn.execute(
                "UPDATE sources SET title = ?, auto_title = ? WHERE id = ?",
                (title, feed_title, source_id),
            )
    for entry in kept:
        is_new = upsert_item(
            conn,
            source_id=entry["source_id"],
            guid=entry["guid"],
            title=entry["title"],
            author=entry["author"],
            url=entry["url"],
            published_at=entry["published_at"],
            body_html=entry["body_html"],
            image_url=entry["image_url"],
            word_count=entry["word_count"],
            keep_text_if_empty=True,
        )
        if is_new:
            created += 1
    return {
        "created": created,
        "kept": len(kept),
        "feed_total": feed_total,
    }


def ingest_url(
    conn,
    url: str,
    source_id: str,
    limit: int | None = None,
    *,
    release_lock: bool = False,
) -> dict:
    xml = fetch_feed_xml(url)
    result = ingest_xml(conn, xml, source_id, limit=limit)
    if release_lock:
        # A sync commits here so the next download does not hold the write lock.
        conn.commit()
    if source_kind_for(url) != "youtube":
        fill_missing_text(conn, source_id, url, release_lock=release_lock)
    _store_youtube_durations(conn, url, source_id)
    return result


PAGE_TIMEOUT = 5.0


# Pictures written into a page's own HTML as text. They are dropped when the
# page is cleaned, but until then a few of them can make the page cost over
# 100 MB to read, so they are cut out first.
_INLINE_DATA = re.compile(r"data:[a-zA-Z0-9.+/-]*;base64,[A-Za-z0-9+/=\s]*")


def _fetched_text(url: str) -> tuple[str | None, str]:
    """The cleaned text of the page at `url` (None when it is gone, refused or
    has none) and, when there is none, why. A site that cannot be reached at
    all raises, so the caller can stop asking it."""
    try:
        _final_url, html = fetch_url(url, timeout=PAGE_TIMEOUT)
        html = _INLINE_DATA.sub("data:", html)
        body, _metadata = _extract_article(html, url)
    except httpx.TransportError:
        raise
    except httpx.HTTPStatusError as error:
        return None, f"HTTP {error.response.status_code}"
    except Exception as error:  # noqa: BLE001 - HTML that will not parse, or any other fault, skips only its own item
        return None, f"error: {type(error).__name__}"
    return (body, "") if body else (None, "page had no text")


def _report(url: str, outcome: str) -> None:
    """Tell Diagnostics what became of a page fetch. Never raises: a fault in
    reporting must not cost the text or fail the sync."""
    try:
        diag.record_page_fetch(url, outcome)
    except Exception:  # noqa: BLE001 - reporting is best effort
        return


def _on_feed_host(page_url: str, feed_url: str) -> str | None:
    """The same path as `page_url` on the host the feed was served from, when
    that host is a different one (a feed served from one host often links to
    another, and the other can be dead: Vitalik's links point at an apex domain
    with no DNS record), else None."""
    page, feed = urlparse(page_url), urlparse(feed_url)
    if not feed.hostname or not page.hostname or feed.hostname == page.hostname:
        return None
    return page._replace(scheme=feed.scheme, netloc=feed.netloc).geturl()


def fill_missing_text(
    conn, source_id: str, feed_url: str, *, release_lock: bool = False
) -> int:
    """Fetch the linked page for items a feed gave without any text, clean it
    like a Read later page and keep it as the item's body. Every stored item
    with no text is tried, newest first and without a limit (a long wait once
    beats blank articles), and again on each sync until a page gives some. An
    item with any text, however short, is left alone: a deliberately short post
    must not be swapped for its page. Never raises: a page that fails leaves
    its item as it was. A post whose own host cannot be reached is fetched from the
    feed's host instead, and that host is then used first for the rest. Returns
    how many items got text."""
    candidates = conn.execute(
        """
        SELECT guid, url, word_count FROM items
        WHERE source_id = ? AND COALESCE(word_count, 0) = 0
          AND url IS NOT NULL AND url != ''
        ORDER BY published_at DESC, id DESC
        """,
        (source_id,),
    ).fetchall()
    filled = 0
    dead_hosts: set[str] = set()
    for position, row in enumerate(candidates):
        began = time.monotonic()
        own_host = urlparse(row["url"]).hostname or ""
        fallback = _on_feed_host(row["url"], feed_url)
        attempts = [row["url"]]
        if fallback is not None:
            attempts = [fallback] if own_host in dead_hosts else [row["url"], fallback]
        body, why, error, used = None, "", None, row["url"]
        for attempt in attempts:
            # On disk before the download, so a crash names the page it died on.
            diag.trace("page", attempt[:120])
            try:
                body, why = _fetched_text(attempt)
            except httpx.TransportError as raised:
                error = raised
                if attempt == row["url"]:
                    dead_hosts.add(own_host)
                continue
            error, used = None, attempt
            break
        if error is not None:
            # No host answers: one failure per sync, not one per item.
            skipped = len(candidates) - position - 1
            _report(
                row["url"],
                f"unreachable: {type(error).__name__} {error} after "
                f"{time.monotonic() - began:.1f}s, skipped {skipped} more",
            )
            break
        via = ""
        if used != row["url"]:
            via = f", via {urlparse(used).hostname} ({own_host} unreachable)"
        words = word_count(body) if body else 0
        if words == 0:
            _report(row["url"], f"{why or 'page had no text'}{via}")
            continue
        conn.execute(
            "UPDATE items SET body_html = ?, word_count = ?"
            " WHERE source_id = ? AND guid = ?",
            (body, words, source_id, row["guid"]),
        )
        if release_lock:
            conn.commit()
        filled += 1
        _report(
            row["url"],
            f"filled, {words} words, {int((time.monotonic() - began) * 1000)}ms{via}",
        )
    return filled


def _store_youtube_durations(conn, feed_url: str, source_id: str) -> None:
    """Fill in video lengths from the channel's /videos page: one fetch, and
    only while a recent video still lacks its length. Lengths are a nicety, so
    a blocked or changed page leaves them blank and never fails the sync."""
    channel_id = youtube_channel_id(feed_url)
    if channel_id is None:
        return
    missing = newest_items_without_duration(conn, source_id)
    if not missing:
        return
    try:
        _final_url, page = fetch_url(
            f"https://www.youtube.com/channel/{channel_id}/videos"
        )
    except Exception:  # noqa: BLE001 - see docstring
        return
    durations = parse_youtube_durations(page)
    for row in missing:
        seconds = durations.get(youtube_video_id(row["url"]) or "")
        if seconds is not None:
            set_item_duration(conn, row["id"], seconds)


def ingest_all_sources(conn) -> dict:
    created = 0
    kept = 0
    failed = 0
    sources = rss_sources(conn)
    for source in sources:
        # On disk before the fetch, so a crash names the feed it died on.
        diag.trace("feed", f"{source['id']} {source['feed_url'][:80]}")
        try:
            result = ingest_url(
                conn,
                source["feed_url"],
                source["id"],
                limit=source["backfill"],
                release_lock=True,
            )
        except Exception:  # noqa: BLE001 - one dead feed must not stop the sync
            conn.rollback()
            failed += 1
            continue
        # One source at a time, so pages opened mid-sync never wait for the whole run.
        conn.commit()
        created += result["created"]
        kept += result["kept"]
    return {
        "created": created,
        "kept": kept,
        "sources": len(sources),
        "failed": failed,
    }


@dataclass(frozen=True)
class DiscoveredFeed:
    feed_url: str
    title: str
    item_count: int


def source_kind_for(feed_url: str) -> str:
    return "youtube" if "youtube.com/feeds/videos.xml" in feed_url else "rss"


YOUTUBE_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{6,20}")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}


YOUTUBE_CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")


def is_youtube_short(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    return (
        (parsed.hostname or "").lower() in YOUTUBE_HOSTS
        and parsed.path.startswith("/shorts/")
    )


def youtube_channel_id(feed_url: str) -> str | None:
    """The `UC...` channel ID of a YouTube channel feed URL, else None."""
    parsed = urlparse(feed_url)
    if (parsed.hostname or "").lower() not in YOUTUBE_HOSTS:
        return None
    if parsed.path != "/feeds/videos.xml":
        return None
    channel_id = (parse_qs(parsed.query).get("channel_id") or [""])[0]
    return channel_id if YOUTUBE_CHANNEL_ID.fullmatch(channel_id) else None


def longform_feed_url(feed_url: str) -> str | None:
    """The feed of a channel's regular videos, without Shorts: YouTube keeps a
    hidden playlist per channel, its ID the channel's own with `UC` swapped for
    `UULF`. None for anything that is not a channel feed."""
    channel_id = youtube_channel_id(feed_url)
    if channel_id is None:
        return None
    parsed = urlparse(feed_url)
    return (
        f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        f"?playlist_id=UULF{channel_id[2:]}"
    )


def youtube_video_id(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "youtu.be":
        candidate = parsed.path.lstrip("/")
    elif host in YOUTUBE_HOSTS and parsed.path == "/watch":
        candidate = (parse_qs(parsed.query).get("v") or [""])[0]
    else:
        return None
    return candidate if YOUTUBE_VIDEO_ID.fullmatch(candidate) else None


def normalize_user_url(raw: str) -> str | None:
    text = raw.strip()
    if not text:
        return None
    if not re.match(r"^https?://", text, re.IGNORECASE):
        text = "https://" + text
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return text


def discover_feed(url: str) -> DiscoveredFeed | None:
    tried: set[str] = set()
    candidates = [url]
    first = True
    while candidates:
        candidate = candidates.pop(0)
        key = candidate.rstrip("/").lower()
        if key in tried:
            continue
        tried.add(key)
        try:
            final_url, body = fetch_url(candidate)
        except httpx.HTTPError:
            continue
        parsed = feedparser.parse(body)
        if _looks_like_feed(parsed):
            title = parsed.feed.get("title") or "RSS"
            return DiscoveredFeed(
                feed_url=final_url,
                title=str(title),
                item_count=_feed_item_count(final_url, body, parsed),
            )
        if first:
            first = False
            candidates.extend(_feed_links(body, final_url))
            origin = f"{urlparse(final_url).scheme}://{urlparse(final_url).netloc}"
            for path in COMMON_FEED_PATHS:
                candidates.append(urljoin(origin, path))
    return None


def _feed_item_count(feed_url: str, body: str, parsed: Any) -> int:
    """How many items adding this feed can bring in. For a YouTube channel that
    is its regular videos, counted from the feed ingestion will read."""
    if longform_feed_url(feed_url) is None:
        return len(parsed.entries)
    return len(parse_feed(_fetch_longform_xml(feed_url) or body, ""))


def _looks_like_feed(parsed: Any) -> bool:
    return bool(parsed.get("version"))


class _FeedLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "link":
            return
        data = {key.lower(): (value or "") for key, value in attrs}
        rel = data.get("rel", "").lower()
        typ = data.get("type", "").lower()
        href = data.get("href")
        if not href or "alternate" not in rel:
            return
        if "rss" in typ or "atom" in typ or typ in {"application/xml", "text/xml"}:
            self.hrefs.append(href)


def _feed_links(html: str, base_url: str) -> list[str]:
    parser = _FeedLinkParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - arbitrary page HTML, any parse failure means no links
        return []
    return [urljoin(base_url, href) for href in parser.hrefs]


def _entry_published(entry: Any) -> str | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    from datetime import datetime

    try:
        stamp = datetime(*parsed[:6], tzinfo=UTC)
    except (TypeError, ValueError):
        return None
    return stamp.isoformat()


def _entry_image(entry: Any) -> str | None:
    media = entry.get("media_thumbnail") or entry.get("media_content")
    if media and isinstance(media, list) and media[0].get("url"):
        return media[0]["url"]
    for enclosure in entry.get("enclosures") or []:
        href = enclosure.get("href")
        typ = enclosure.get("type") or ""
        if href and typ.startswith("image/"):
            return href
    return None


_DURATION_BADGE = re.compile(
    r'"thumbnailBadgeViewModel":\{"text":"(?P<text>[^"]+)",'
    r'"badgeStyle":"[^"]+","animationActivationTargetId":"(?P<id>[\w-]{11})"'
)
_CLOCK_TIME = re.compile(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})")


def parse_youtube_durations(html: str) -> dict[str, int]:
    """Each video's length in seconds from a channel's /videos page. A badge
    names its own video, so pair by that ID, never by position. Badges that are
    not a clock time (LIVE, UPCOMING) are skipped."""
    durations: dict[str, int] = {}
    for badge in _DURATION_BADGE.finditer(html):
        clock = _CLOCK_TIME.fullmatch(badge["text"])
        if clock:
            hours, minutes, seconds = clock.groups()
            durations[badge["id"]] = (
                int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
            )
    return durations
