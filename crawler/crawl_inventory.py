#!/usr/bin/env python3
"""
crawl_inventory.py - build the document inventory for RAGAllowances.

Made with AI: drafted with Claude (Anthropic) in this conversation:
https://claude.ai/code/session_011r3FUrg3UpfgQi7tmZ2UBD
Reviewed, run and maintained by Robin.

What it does
------------
1. Starts at the Zorgtoeslag and Huurtoeslag pages on belastingdienst.nl
   (depth 0) and reads only the links in their "Snel naar" blocks.
2. Opens every one of those pages (depth 1) and reads the links in their
   main content (menus, ReadSpeaker buttons, video blocks and feedback
   widgets are skipped).
3. Opens those pages too (depth 2). Links found there are listed as
   candidates (depth 3) but not opened.

The whole run is one harvest: every page is fetched in the same run and
saved in one timestamped folder, so the knowledge base is a frozen snapshot
of the site on that day.

Documents and duplicates
------------------------
Every unique URL (after following redirects) is one document. Two URLs whose
extracted text is exactly the same are both listed, and the later one gets
"duplicate_of" filled in.

Copyright
---------
The text on belastingdienst.nl is CC0. Images, video and other visual
material are not. This script never downloads images or video: image links
are ignored, responses that are not HTML are closed without reading them,
and <img>, <svg>, <video> and similar tags are removed before anything is
saved.

Output (in <out>/<timestamp>/)
------------------------------
  inventory.csv  one row per unique page or candidate link
  links.csv      every link found: from page -> to URL (the link graph)
  pages/*.md     extracted text per crawled page, with source metadata
  html/*.html    page HTML with images/video removed (skip with --no-html)
  run.json       settings and summary of this harvest

Usage
-----
  pip install -r requirements.txt
  python crawl_inventory.py --limit 5       # quick test run (5 pages)
  python crawl_inventory.py                 # full harvest, depth 2
"""
from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import platform
import re
import sys
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

VERSION = "0.1.0"

SITE = "https://www.belastingdienst.nl"
SEEDS = [
    ("Zorg", SITE + "/wps/wcm/connect/nl/zorgtoeslag/"),
    ("Huur", SITE + "/wps/wcm/connect/nl/huurtoeslag/"),
]
ALLOWED_HOSTS = {"www.belastingdienst.nl", "belastingdienst.nl"}

# Pages that also talk about these allowances get flagged (not removed).
OFFTOPIC_TERMS = ["kinderopvangtoeslag", "kindgebonden budget"]

DEFAULT_USER_AGENT = (
    f"RAGAllowances-inventory/{VERSION} "
    "(student research project, Applied GenAI; python-requests)"
)

# Parts of a page we never read text or links from.
EXCLUDE_SELECTORS = [
    "script", "style", "noscript", "template",
    # images and video: outside the CC0 licence, never touched
    "img", "picture", "svg", "video", "audio", "iframe", "source",
    "object", "embed", "canvas",
    # navigation
    "nav", ".bld-subnavigatie", "#bld-backbutton-drop",
    # ReadSpeaker "Lees voor" buttons
    ".rs_skip", ".rsbtn",
    # video blocks, feedback widget, news feed (loaded by JavaScript),
    # interactive calculator widget
    ".bld-layer-video", ".bld-feedback", ".bld-news-items", ".bld-layer-iah",
]
MEDIA_TAGS = ["img", "picture", "svg", "video", "audio", "iframe", "source",
              "object", "embed", "canvas"]

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico",
             ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".webm", ".mov", ".avi", ".m4v", ".mkv", ".mp3", ".wav"}
FILE_EXT = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt",
            ".ods", ".csv", ".zip", ".txt", ".xml"}

HEADING_RE = re.compile(r"^h[1-6]$")
YEAR_RE = re.compile(r"\b(20[1-3]\d)\b")
BLOCK_TAGS = ["p", "div", "section", "article", "header", "footer", "main",
              "ul", "ol", "table", "dl", "dt", "dd", "blockquote", "hr",
              "form", "fieldset", "details", "summary", "aside", "caption",
              "figure", "figcaption"]
PARAGRAPH_TAGS = {"p", "ul", "ol", "table", "dl", "blockquote"}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def now_iso() -> str:
    """Local time with UTC offset, e.g. 2026-12-07T11:30:12+01:00."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def squash(s: str) -> str:
    """Collapse all whitespace (including non-breaking spaces) to one space."""
    return re.sub(r"\s+", " ", s or "").strip()


def normalize_url(url: str) -> str:
    """https, lower-case host, no fragment, no trailing slash."""
    p = urlsplit(url.strip())
    scheme = (p.scheme or "https").lower()
    if scheme == "http":
        scheme = "https"
    host = p.netloc.lower()
    if host == "belastingdienst.nl":
        host = "www.belastingdienst.nl"
    path = re.sub(r"/{2,}", "/", p.path) or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit((scheme, host, path, p.query, ""))


def url_key(url: str) -> str:
    """Key used to recognise the same URL. The site mixes upper and lower
    case in paths, so the key is case-insensitive."""
    return normalize_url(url).lower()


def strip_fragment(url: str) -> str:
    return urlunsplit(urlsplit(url)._replace(fragment=""))


def classify_link(url: str) -> str:
    """page | external | file | media | other"""
    p = urlsplit(url)
    ext = PurePosixPath(p.path).suffix.lower()
    if ext in IMAGE_EXT or ext in VIDEO_EXT:
        return "media"
    if p.scheme.lower() not in ("http", "https"):
        return "other"
    if p.netloc.lower() not in ALLOWED_HOSTS:
        return "external"
    if ext in FILE_EXT:
        return "file"
    return "page"


def slugify(url: str, max_len: int = 60) -> str:
    parts = [x for x in urlsplit(url).path.split("/") if x]
    last = parts[-1] if parts else "page"
    slug = re.sub(r"[^a-z0-9]+", "-", last.lower()).strip("-")
    return (slug or "page")[:max_len]


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Parsing one page
# --------------------------------------------------------------------------

@dataclass
class Link:
    url: str     # absolute, without #fragment
    text: str    # link text
    block: str   # heading above the link (the card title in "Snel naar")


@dataclass
class ParsedPage:
    title: str
    h1: str
    canonical: str
    meta: dict
    page_type: str          # article | hub | tool
    text: str               # markdown-like text of the main content
    links: list
    n_images: int           # counted in the HTML, never downloaded
    has_video: bool
    snel_naar_found: bool | None
    clean_html: str


def clean_copy(el: Tag) -> Tag:
    """Deep copy of el without the EXCLUDE_SELECTORS parts and comments."""
    c = copy.copy(el)
    for sel in EXCLUDE_SELECTORS:
        for x in c.select(sel):
            if not x.decomposed:      # may be gone already (nested matches)
                x.decompose()
    for x in c.find_all(string=lambda s: isinstance(s, Comment)):
        x.extract()
    return c


def find_main(soup: BeautifulSoup) -> Tag:
    return (soup.find("main") or soup.find(id="mainContentSkip")
            or soup.body or soup)


def find_snel_naar(main: Tag) -> Tag | None:
    """The <section> that holds the 'Snel naar' heading."""
    for h in main.find_all(["h2", "h3"]):
        if squash(h.get_text(" ")).lower() == "snel naar":
            return h.find_parent("section") or h.parent
    return None


def extract_links(root: Tag, base_url: str) -> list[Link]:
    links = []
    for a in root.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#"):
            continue
        if urlsplit(href).scheme.lower() in ("mailto", "tel", "javascript", "data"):
            continue
        absolute = strip_fragment(urljoin(base_url, href))
        heading = a.find_previous(HEADING_RE)
        links.append(Link(
            url=absolute,
            text=squash(a.get_text(" "))[:200],
            block=squash(heading.get_text(" ")) if heading else "",
        ))
    return links


def to_markdown(root: Tag) -> str:
    """Readable text with '#' headings, '- ' list items and '| a | b |'
    table rows. Keeps the structure that chunking will need later."""
    r = copy.copy(root)
    for s in list(r.find_all(string=True)):
        if isinstance(s, Comment):
            s.extract()
        else:
            s.replace_with(NavigableString(re.sub(r"\s+", " ", str(s))))
    for tr in r.find_all("tr"):
        cells = [squash(c.get_text(" ")) for c in tr.find_all(["th", "td"])]
        tr.replace_with(NavigableString("\n| " + " | ".join(cells) + " |\n"))
    for h in r.find_all(HEADING_RE):
        level = int(h.name[1])
        h.replace_with(NavigableString(
            f"\n\n{'#' * level} {squash(h.get_text(' '))}\n\n"))
    for br in r.find_all("br"):
        br.replace_with(NavigableString("\n"))
    for li in r.find_all("li"):
        li.insert(0, NavigableString("\n- "))
        li.append(NavigableString("\n"))
    for tag in r.find_all(BLOCK_TAGS):
        sep = "\n\n" if tag.name in PARAGRAPH_TAGS else "\n"
        tag.insert_before(NavigableString(sep))
        tag.insert_after(NavigableString(sep))

    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in r.get_text("").split("\n")]
    out: list[str] = []
    for ln in lines:                      # at most one blank line in a row
        if ln or (out and out[-1]):
            out.append(ln)
    tidy: list[str] = []                  # no blank lines inside lists/tables
    for i, ln in enumerate(out):
        if not ln and 0 < i < len(out) - 1:
            prev, nxt = out[i - 1], out[i + 1]
            if (prev.startswith("- ") and nxt.startswith("- ")) or \
               (prev.startswith("|") and nxt.startswith("|")):
                continue
        tidy.append(ln)
    return "\n".join(tidy).strip()


def strip_media(soup: BeautifulSoup) -> str:
    """HTML for the snapshot, with every image/video tag removed."""
    c = copy.copy(soup)
    for x in c.find_all(MEDIA_TAGS):
        if not x.decomposed:
            x.decompose()
    return str(c)


def parse_page(html: bytes | str, url: str, snel_naar_only: bool = False) -> ParsedPage:
    soup = BeautifulSoup(html, "html.parser")
    title = squash(soup.title.get_text()) if soup.title else ""
    canon = soup.find("link", rel="canonical")
    canonical = urljoin(url, canon["href"]) if canon and canon.get("href") else ""
    meta = {m["name"]: m.get("content", "")
            for m in soup.find_all("meta", attrs={"name": re.compile(r"^DCTERMS\.", re.I)})}

    main = find_main(soup)
    n_images = len(main.find_all(["img", "picture"]))
    has_video = bool(main.select(".bld-layer-video, video, iframe"))
    content = clean_copy(main)

    h1_tag = content.find("h1") or soup.find("h1")
    h1 = squash(h1_tag.get_text(" ")) if h1_tag else ""

    snel_naar_found = None
    link_root = content
    if snel_naar_only:
        sec = find_snel_naar(main)
        snel_naar_found = sec is not None
        if sec is not None:
            link_root = clean_copy(sec)

    path = urlsplit(url).path
    if soup.select_one(".bld-layer-iah") or re.search(r"proefberekening|rekenhulp", path, re.I):
        page_type = "tool"
    elif soup.select_one(".content_main"):
        page_type = "article"
    else:
        page_type = "hub"

    return ParsedPage(
        title=title, h1=h1, canonical=canonical, meta=meta, page_type=page_type,
        text=to_markdown(content), links=extract_links(link_root, url),
        n_images=n_images, has_video=has_video, snel_naar_found=snel_naar_found,
        clean_html=strip_media(soup),
    )


def offtopic_report(text: str, terms: list[str]) -> tuple[dict, list[str]]:
    """How often each off-topic term occurs, and under which headings."""
    counts: dict[str, int] = {}
    sections: list[str] = []
    heading = "(top of page)"
    for line in text.splitlines():
        if line.startswith("#"):
            heading = line.lstrip("#").strip()
        low = line.lower()
        for t in terms:
            n = low.count(t.lower())
            if n:
                counts[t] = counts.get(t, 0) + n
                if heading not in sections:
                    sections.append(heading)
    return counts, sections


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

@dataclass
class FetchResult:
    requested_url: str
    final_url: str = ""
    status: int | None = None
    content_type: str = ""
    body: bytes | None = None
    error: str = ""
    fetched_at: str = ""


class Fetcher:
    """requests.Session with a fixed delay between requests, retries for
    temporary errors, and a robots.txt check."""

    def __init__(self, user_agent: str, delay: float, timeout: float = 30, retries: int = 2):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "nl-NL,nl;q=0.9",
        })
        self.user_agent = user_agent
        self.delay = delay
        self.timeout = timeout
        self.retries = retries
        self.robots: RobotFileParser | None = None
        self.robots_status = "not checked"
        self._last = 0.0

    def _wait(self) -> None:
        gap = time.monotonic() - self._last
        if gap < self.delay:
            time.sleep(self.delay - gap)
        self._last = time.monotonic()

    def load_robots(self, site: str) -> None:
        url = site.rstrip("/") + "/robots.txt"
        rp = RobotFileParser(url)
        try:
            self._wait()
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code == 200:
                rp.parse(r.text.splitlines())
                self.robots_status = "loaded"
            else:
                rp.parse([])
                self.robots_status = f"HTTP {r.status_code}, no rules applied"
        except requests.RequestException as e:
            rp.parse([])
            self.robots_status = f"could not load ({type(e).__name__}), no rules applied"
        self.robots = rp

    def allowed(self, url: str) -> bool:
        return self.robots is None or self.robots.can_fetch(self.user_agent, url)

    def get(self, url: str) -> FetchResult:
        res = FetchResult(requested_url=url)
        for attempt in range(self.retries + 1):
            self._wait()
            res.fetched_at = now_iso()
            try:
                with self.session.get(url, timeout=self.timeout, stream=True,
                                      allow_redirects=True) as r:
                    res.final_url = r.url
                    res.status = r.status_code
                    res.content_type = r.headers.get("Content-Type", "")
                    if r.status_code == 429 or r.status_code >= 500:
                        if attempt < self.retries:
                            time.sleep(_retry_wait(r, attempt))
                            continue
                        res.error = f"HTTP {r.status_code}"
                        return res
                    if r.status_code != 200:
                        res.error = f"HTTP {r.status_code}"
                        return res
                    if "html" not in res.content_type.lower():
                        # Body is never read: images and files are not downloaded.
                        res.error = f"not HTML ({res.content_type or 'unknown type'})"
                        return res
                    res.body = r.content
                    return res
            except requests.RequestException as e:
                res.error = f"{type(e).__name__}: {e}"
                if attempt < self.retries:
                    time.sleep(2 * (attempt + 1))
                    continue
                return res
        return res


def _retry_wait(resp: requests.Response, attempt: int) -> float:
    ra = resp.headers.get("Retry-After", "")
    if ra.isdigit():
        return min(int(ra), 60)
    return 2 ** (attempt + 1)


# --------------------------------------------------------------------------
# Crawling (breadth-first, so every page gets its lowest depth)
# --------------------------------------------------------------------------

@dataclass
class PageRecord:
    id: str
    url: str
    depth: int
    requested_as: list = field(default_factory=list)
    status: str = "crawled"
    http_status: int | None = None
    harvested_at: str = ""
    parsed: ParsedPage | None = None


@dataclass
class CrawlResult:
    pages: dict           # page id -> PageRecord
    alias: dict           # url key -> page id
    edges: list           # dicts: from_id, from_url, to_url, to_key, link_text, block, kind
    seed_labels: dict     # page id -> "Zorg" / "Huur"
    skipped: dict         # url key -> {url, depth, reason}


def crawl(fetcher, seeds, max_depth: int = 2, limit: int = 0, log=print) -> CrawlResult:
    pages: dict[str, PageRecord] = {}
    alias: dict[str, str] = {}
    edges: list[dict] = []
    seed_labels: dict[str, str] = {}
    skipped: dict[str, dict] = {}
    queue: deque = deque()
    queued: set[str] = set()
    fetched = 0

    for label, url in seeds:
        queue.append((url, 0, label))
        queued.add(url_key(url))

    while queue:
        url, depth, label = queue.popleft()
        k = url_key(url)
        if k in alias:
            continue
        if limit and fetched >= limit:
            skipped.setdefault(k, {"url": url, "depth": depth,
                                   "reason": "not crawled: --limit reached"})
            continue
        if not fetcher.allowed(url):
            skipped.setdefault(k, {"url": url, "depth": depth,
                                   "reason": "not crawled: disallowed by robots.txt"})
            continue

        res = fetcher.get(url)
        fetched += 1
        final_key = url_key(res.final_url) if res.final_url else k
        if final_key in alias:          # redirect to a page we already have
            pid = alias[final_key]
            alias[k] = pid
            pages[pid].requested_as.append(url)
            log(f"  = {url} redirects to {pid}, already harvested")
            continue

        pid = f"P{len(pages) + 1:03d}"
        rec = PageRecord(id=pid, url=strip_fragment(res.final_url or url), depth=depth,
                         requested_as=[url], http_status=res.status,
                         harvested_at=res.fetched_at)
        pages[pid] = rec
        alias[k] = pid
        alias[final_key] = pid
        if label:
            seed_labels[pid] = label

        if res.error or res.body is None:
            rec.status = f"error: {res.error}"
            log(f"[{pid}] depth {depth}  {res.error}  {url}")
            continue

        rec.parsed = parse_page(res.body, res.final_url or url, snel_naar_only=(depth == 0))
        if depth == 0 and not rec.parsed.snel_naar_found:
            log(f"  ! no 'Snel naar' block found on {url}; used all main-content links")
        log(f"[{pid}] depth {depth}  {rec.parsed.h1 or rec.parsed.title}  "
            f"({len(rec.parsed.links)} links)")

        for ln in rec.parsed.links:
            kind = classify_link(ln.url)
            if kind in ("media", "other"):
                continue                  # images/video are never touched
            lk = url_key(ln.url)
            edges.append({"from_id": pid, "from_url": rec.url, "to_url": ln.url,
                          "to_key": lk, "link_text": ln.text, "block": ln.block,
                          "kind": kind})
            if kind == "page" and depth + 1 <= max_depth \
                    and lk not in queued and lk not in alias:
                queue.append((ln.url, depth + 1, None))
                queued.add(lk)

    return CrawlResult(pages, alias, edges, seed_labels, skipped)


# --------------------------------------------------------------------------
# Inventory
# --------------------------------------------------------------------------

INVENTORY_COLUMNS = [
    "id", "status", "url", "title", "depth", "page_type", "url_style",
    "snel_naar", "snel_naar_blocks", "reached_from", "found_on", "n_found_on",
    "link_texts", "requested_as", "http_status", "canonical",
    "source_modified", "source_temporal", "section", "scope",
    "mentions_zorgtoeslag", "mentions_huurtoeslag",
    "offtopic_terms", "offtopic_sections", "years_mentioned",
    "n_images", "has_video", "n_links_out", "text_chars", "text_sha256",
    "duplicate_of", "text_file", "harvested_at",
    "include", "reason",            # left empty: Robin's decisions
]


def _branch_label(labels: set) -> str:
    if {"Zorg", "Huur"} <= labels:
        return "Both"
    return next(iter(labels)) if labels else ""


def _section(path: str) -> str:
    parts = [p for p in path.split("/") if p]
    for anchor in ("nl", "toeslagen", "prive"):
        if anchor in parts:
            i = parts.index(anchor)
            if i + 1 < len(parts):
                return parts[i + 1]
    return parts[-1] if parts else ""


def build_inventory(cr: CrawlResult, max_depth: int, offtopic_terms: list[str],
                    text_files: dict | None = None) -> list[dict]:
    text_files = text_files or {}

    # 1. Link targets we did not crawl become candidate rows (C001, ...).
    candidates: dict[str, dict] = {}
    for e in cr.edges:
        e["to_id"] = cr.alias.get(e["to_key"], "")
        if e["to_id"]:
            continue
        depth = cr.pages[e["from_id"]].depth + 1
        c = candidates.get(e["to_key"])
        if c is None:
            ext = PurePosixPath(urlsplit(e["to_url"]).path).suffix.lower()
            if e["kind"] == "external":
                reason = "not crawled: external site"
            elif e["kind"] == "file":
                reason = f"not crawled: {ext or 'file'} file (not downloaded)"
            elif e["to_key"] in cr.skipped:
                reason = cr.skipped[e["to_key"]]["reason"]
            else:
                reason = f"not crawled: beyond depth {max_depth}"
            c = {"id": f"C{len(candidates) + 1:03d}", "url": e["to_url"],
                 "depth": depth, "status": reason}
            candidates[e["to_key"]] = c
        else:
            c["depth"] = min(c["depth"], depth)
        e["to_id"] = c["id"]
    for k, s in cr.skipped.items():       # e.g. a seed blocked by robots.txt
        if k not in candidates and k not in cr.alias:
            candidates[k] = {"id": f"C{len(candidates) + 1:03d}", "url": s["url"],
                             "depth": s["depth"], "status": s["reason"]}

    # 2. Incoming links per target.
    parents = defaultdict(set)
    texts = defaultdict(list)
    snel = defaultdict(set)
    blocks = defaultdict(list)
    for e in cr.edges:
        t = e["to_id"]
        parents[t].add(e["from_id"])
        if e["link_text"] and e["link_text"] not in texts[t]:
            texts[t].append(e["link_text"])
        if e["from_id"] in cr.seed_labels:
            lab = cr.seed_labels[e["from_id"]]
            snel[t].add(lab)
            b = f"{lab}: {e['block']}"
            if b not in blocks[t]:
                blocks[t].append(b)

    # 3. Which seed (Zorg / Huur / Both) each page can be reached from.
    reach = defaultdict(set)
    for pid, lab in cr.seed_labels.items():
        reach[pid].add(lab)
    changed = True
    while changed:
        changed = False
        for e in cr.edges:
            src = reach.get(e["from_id"])
            if src and not src <= reach[e["to_id"]]:
                reach[e["to_id"]] |= src
                changed = True

    # 4. Exact-text duplicates (first page with that text is the original).
    first_with_hash: dict[str, str] = {}
    duplicate_of: dict[str, str] = {}
    for pid, rec in cr.pages.items():
        if rec.parsed and rec.parsed.text:
            h = sha256(rec.parsed.text)
            if h in first_with_hash:
                duplicate_of[pid] = first_with_hash[h]
            else:
                first_with_hash[h] = pid

    def common(row_id: str) -> dict:
        return {
            "snel_naar": _branch_label(snel[row_id]),
            "snel_naar_blocks": "; ".join(blocks[row_id]),
            "reached_from": _branch_label(reach[row_id]),
            "found_on": "; ".join(sorted(parents[row_id])),
            "n_found_on": len(parents[row_id]),
            "link_texts": " | ".join(texts[row_id]),
        }

    rows: list[dict] = []
    for pid, rec in cr.pages.items():
        p = rec.parsed
        path = urlsplit(rec.url).path
        row = {c: "" for c in INVENTORY_COLUMNS}
        row.update(common(pid))
        row.update({
            "id": pid, "status": rec.status, "url": rec.url, "depth": rec.depth,
            "url_style": "legacy (bldcontentnl)" if "/bldcontentnl/" in path else "current",
            "requested_as": " | ".join(u for u in rec.requested_as
                                       if url_key(u) != url_key(rec.url)),
            "http_status": rec.http_status or "",
            "harvested_at": rec.harvested_at,
            "section": _section(path),
            "scope": ("zorg" if "zorgtoeslag" in path.lower() else
                      "huur" if "huurtoeslag" in path.lower() else "general"),
        })
        if p is not None:
            counts, sections = offtopic_report(p.text, offtopic_terms)
            low = p.text.lower()
            row.update({
                "title": p.h1 or p.title,
                "page_type": p.page_type,
                "canonical": p.canonical,
                "source_modified": p.meta.get("DCTERMS.modified", ""),
                "source_temporal": p.meta.get("DCTERMS.temporal", ""),
                "mentions_zorgtoeslag": low.count("zorgtoeslag"),
                "mentions_huurtoeslag": low.count("huurtoeslag"),
                "offtopic_terms": "; ".join(f"{t} ({n})" for t, n in counts.items()),
                "offtopic_sections": " | ".join(sections),
                "years_mentioned": " ".join(sorted(set(YEAR_RE.findall(p.text)))),
                "n_images": p.n_images,
                "has_video": "yes" if p.has_video else "",
                "n_links_out": len(p.links),
                "text_chars": len(p.text),
                "text_sha256": sha256(p.text)[:16] if p.text else "",
                "duplicate_of": duplicate_of.get(pid, ""),
                "text_file": text_files.get(pid, ""),
            })
        rows.append(row)

    for c in candidates.values():
        row = {col: "" for col in INVENTORY_COLUMNS}
        row.update(common(c["id"]))
        row.update({"id": c["id"], "status": c["status"], "url": c["url"],
                    "depth": c["depth"]})
        rows.append(row)
    return rows


# --------------------------------------------------------------------------
# Writing the harvest folder
# --------------------------------------------------------------------------

def write_page_files(cr: CrawlResult, out_dir: Path, save_html: bool) -> dict:
    """Write pages/*.md (and html/*.html). Returns page id -> relative path."""
    (out_dir / "pages").mkdir(parents=True, exist_ok=True)
    if save_html:
        (out_dir / "html").mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {}
    for pid, rec in cr.pages.items():
        p = rec.parsed
        if p is None:
            continue
        name = f"{pid}_{slugify(rec.url)}"
        front = [
            "---",
            f"id: {pid}",
            f"title: {json.dumps(p.h1 or p.title, ensure_ascii=False)}",
            f"url: {rec.url}",
            f"harvested_at: {rec.harvested_at}",
            f"source_modified: {p.meta.get('DCTERMS.modified', '')}",
            "licence: CC0 (text only; images and video not included)",
            "---",
            "",
        ]
        md_path = out_dir / "pages" / f"{name}.md"
        md_path.write_text("\n".join(front) + p.text + "\n", encoding="utf-8")
        files[pid] = f"pages/{name}.md"
        if save_html:
            (out_dir / "html" / f"{name}.html").write_text(p.clean_html, encoding="utf-8")
    return files


def write_csv(path: Path, rows: list[dict], columns: list[str], sep: str) -> None:
    # utf-8-sig so Excel shows é, ë and € correctly
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=columns, delimiter=sep, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def summarize(rows: list[dict]) -> dict:
    crawled = [r for r in rows if r["status"] == "crawled"]
    errors = [r for r in rows if r["status"].startswith("error")]
    not_crawled = defaultdict(int)
    for r in rows:
        if r["status"].startswith("not crawled"):
            not_crawled[r["status"]] += 1
    by_depth = defaultdict(int)
    for r in crawled:
        by_depth[str(r["depth"])] += 1
    snel = defaultdict(int)
    for r in rows:
        if r["snel_naar"]:
            snel[r["snel_naar"]] += 1
    return {
        "pages_crawled": len(crawled),
        "pages_crawled_by_depth": dict(sorted(by_depth.items())),
        "errors": len(errors),
        "exact_text_duplicates": sum(1 for r in crawled if r["duplicate_of"]),
        "pages_with_offtopic_terms": sum(1 for r in crawled if r["offtopic_terms"]),
        "snel_naar_targets": dict(snel),
        "not_crawled": dict(not_crawled),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Harvest the zorgtoeslag/huurtoeslag pages of belastingdienst.nl "
                    "and build a document inventory.")
    ap.add_argument("--out", default="harvest",
                    help="parent folder for harvests (default: harvest)")
    ap.add_argument("--max-depth", type=int, default=2,
                    help="deepest level that is opened (default: 2)")
    ap.add_argument("--delay", type=float, default=1.0,
                    help="seconds between requests, at least 0.5 (default: 1.0)")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop after this many page requests; 0 = no limit (for test runs)")
    ap.add_argument("--no-html", action="store_true",
                    help="do not save the page HTML, only the extracted text")
    ap.add_argument("--csv-sep", default=",",
                    help="CSV separator; use ';' for Excel with Dutch settings (default: ,)")
    ap.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    args = ap.parse_args(argv)

    delay = max(args.delay, 0.5)
    started = datetime.now().astimezone()
    out_dir = Path(args.out) / started.strftime("%Y-%m-%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=False)   # never overwrite a snapshot
    print(f"Harvest started {started.isoformat(timespec='seconds')} -> {out_dir}")

    fetcher = Fetcher(args.user_agent, delay)
    fetcher.load_robots(SITE)
    print(f"robots.txt: {fetcher.robots_status}")

    cr = crawl(fetcher, SEEDS, max_depth=args.max_depth, limit=args.limit)

    text_files = write_page_files(cr, out_dir, save_html=not args.no_html)
    rows = build_inventory(cr, args.max_depth, OFFTOPIC_TERMS, text_files)
    write_csv(out_dir / "inventory.csv", rows, INVENTORY_COLUMNS, args.csv_sep)
    write_csv(out_dir / "links.csv", cr.edges,
              ["from_id", "from_url", "link_text", "block", "to_id", "to_url", "kind"],
              args.csv_sep)

    finished = datetime.now().astimezone()
    summary = summarize(rows)
    run = {
        "script": "crawl_inventory.py",
        "version": VERSION,
        "harvest_started": started.isoformat(timespec="seconds"),
        "harvest_finished": finished.isoformat(timespec="seconds"),
        "duration_seconds": round((finished - started).total_seconds()),
        "seeds": [{"label": lab, "url": u} for lab, u in SEEDS],
        "max_depth": args.max_depth,
        "delay_seconds": delay,
        "limit": args.limit,
        "user_agent": args.user_agent,
        "robots_txt": fetcher.robots_status,
        "offtopic_terms": OFFTOPIC_TERMS,
        "python": platform.python_version(),
        "requests": requests.__version__,
        "summary": summary,
    }
    (out_dir / "run.json").write_text(json.dumps(run, indent=2, ensure_ascii=False),
                                      encoding="utf-8")

    print("\nSummary")
    for k, v in summary.items():
        print(f"  {k}: {v}")
    print(f"\nWritten to {out_dir}")

    seeds_ok = sum(1 for pid in cr.seed_labels if cr.pages[pid].status == "crawled")
    if seeds_ok < len(SEEDS):
        print("WARNING: not every start page could be harvested; see inventory.csv",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
