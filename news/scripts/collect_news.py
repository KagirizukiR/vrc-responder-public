#!/usr/bin/env python3
"""Mechanical VRChat news collector for GitHub Actions.

No editorial judgment: fetch public APIs/RSS feeds and a few public listing
pages, drop old or obviously irrelevant metadata, deduplicate candidates,
record source health, and write a compact pending snapshot for the LLM news
worker. Article bodies are never stored; summaries are capped snippets.
Source failures are snapshot data, not process failures.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

UTC = dt.timezone.utc
JST = dt.timezone(dt.timedelta(hours=9), "JST")
USER_AGENT = (
    "vrc-news-collector/1.0 "
    "(+https://github.com/KagirizukiR/vrc-responder-public)"
)
MAX_BYTES = 8 * 1024 * 1024
SUMMARY_LIMIT = 240
TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "referrer"}
NAV_TITLES = {
    "home", "top", "next", "prev", "previous", "login", "sign in",
    "ホーム", "トップ", "次へ", "前へ", "ログイン", "もっと見る",
}


def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


def iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_datetime(value: object) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(value, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit() and len(text) >= 9:
        return parse_datetime(int(text))
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        pass
    patterns = [
        r"(20\d{2})[/-](\d{1,2})[/-](\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?",
        r"(20\d{2})年(\d{1,2})月(\d{1,2})日(?:\s*(\d{1,2}):(\d{2}))?",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            year, month, day, hour, minute = match.groups()
            try:
                return dt.datetime(
                    int(year), int(month), int(day), int(hour or 0),
                    int(minute or 0), tzinfo=JST,
                ).astimezone(UTC)
            except ValueError:
                return None
    return None


def clean_text(value: object, limit: int | None = None) -> str:
    text = html.unescape(str(value or ""))
    # A context slice can begin inside a tag, leaving fragments such as
    # 'ss-release"> ... <a href="...">'. Drop those before tag removal.
    head = text.split(">", 1)[0]
    if ">" in text and "<" not in head and "=" in head and '"' in head:
        text = text.split(">", 1)[1]
    text = re.sub(r"\[/?[a-zA-Z][^\]]*\]", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\b(?:class|href|src|id|style)=\"[^\"]*\"", " ", text)
    text = re.sub(r"^[A-Za-z0-9_-]+[\"']>\s*", "", text)
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def canonical_url(value: object, base: str | None = None) -> str:
    raw = html.unescape(str(value or "")).strip()
    if not raw:
        return ""
    if base:
        raw = urllib.parse.urljoin(base, raw)
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return ""
    query = [
        (key, val)
        for key, val in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMS
    ]
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path,
         urllib.parse.urlencode(query), "")
    )


def normalize_title(value: object) -> str:
    text = clean_text(value).lower()
    return re.sub(
        r"[\s　・｜|/／\-—–_()（）【】\[\]「」『』:：;；,，.。!！?？~〜*＊#＃]+",
        "", text,
    )


def term_matches(term: str, haystack: str) -> bool:
    needle = unicodedata.normalize("NFKC", term).lower()
    if re.fullmatch(r"[a-z0-9][a-z0-9 ._-]*", needle):
        pattern = r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])"
        return re.search(pattern, haystack) is not None
    return needle in haystack


def relevance_score(source: dict, candidate: dict) -> int:
    haystack = " ".join([
        candidate.get("title", ""), candidate.get("summary", ""),
        " ".join(candidate.get("tags") or []),
    ]).lower()
    score = int(source.get("priority", 0))
    if term_matches("vrchat", haystack):
        score += 100
    if term_matches("メタバース", haystack) or term_matches("metaverse", haystack):
        score += 50
    for term in ("xr", "vr", "ar", "mr", "quest", "steamvr", "openxr"):
        if term_matches(term, haystack):
            score += 12
            break
    for term in (
        "tracking", "トラッキング", "headset", "ヘッドセット", "haptic",
        "controller", "sdk", "api", "platform", "プラットフォーム",
        "avatar", "アバター", "world", "ワールド", "event", "イベント",
        "sale", "セール", "発売", "販売",
    ):
        if term_matches(term, haystack):
            score += 6
            break
    return score


def passes_filters(source: dict, candidate: dict, now: dt.datetime) -> bool:
    title = clean_text(candidate.get("title"))
    url = canonical_url(candidate.get("url"), source.get("url"))
    if len(title) < 3 or not url:
        return False
    candidate["title"] = title
    candidate["url"] = url
    candidate["summary"] = clean_text(candidate.get("summary"), SUMMARY_LIMIT)
    candidate["author"] = clean_text(candidate.get("author"), 80)
    candidate["tags"] = [
        clean_text(tag, 60) for tag in candidate.get("tags") or []
    ][:12]
    published = parse_datetime(candidate.get("published_at"))
    updated = parse_datetime(candidate.get("updated_at"))
    effective = updated or published
    candidate["published_at"] = iso(published)
    candidate["updated_at"] = iso(updated)
    max_age_days = float(source.get("max_age_days", 7))
    if effective is None:
        if not source.get("allow_undated", False):
            return False
    else:
        if effective < now - dt.timedelta(days=max_age_days):
            return False
        if effective > now + dt.timedelta(days=60):
            return False
    haystack = " ".join([
        title, candidate["summary"], " ".join(candidate["tags"]),
        candidate["author"],
    ]).lower()
    include_any = source.get("include_any") or []
    if include_any and not any(
        term_matches(term, haystack) for term in include_any
    ):
        return False
    exclude_any = source.get("exclude_any") or []
    if any(term_matches(term, haystack) for term in exclude_any):
        return False
    candidate["relevance"] = relevance_score(source, candidate)
    return True

def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def child_text(element: ET.Element, names: set[str]) -> str:
    for child in list(element):
        if local_name(child.tag) in names:
            text = clean_text("".join(child.itertext()))
            if text:
                return text
            href = child.attrib.get("href")
            if href:
                return href
    return ""


def parse_feed(body: bytes, source: dict) -> list[dict]:
    root = ET.fromstring(body)
    items: list[dict] = []
    for element in root.iter():
        if local_name(element.tag) not in {"item", "entry"}:
            continue
        title = child_text(element, {"title"})
        link = ""
        for child in list(element):
            if local_name(child.tag) != "link":
                continue
            href = child.attrib.get("href")
            rel = child.attrib.get("rel", "alternate")
            if href and rel in {"alternate", ""}:
                link = href
                break
            text = clean_text("".join(child.itertext()))
            if text.startswith("http"):
                link = text
                break
        if not link:
            link = child_text(element, {"guid", "id"})
        date = child_text(
            element,
            {"pubdate", "published", "updated", "date", "issued", "modified"},
        )
        summary = child_text(element, {"description", "summary", "subtitle"})
        if not summary:
            summary = child_text(element, {"encoded", "content"})
        author = child_text(element, {"creator", "author", "name"})
        tags = []
        for child in list(element):
            if local_name(child.tag) in {"category", "subject"}:
                value = clean_text(
                    "".join(child.itertext()) or child.attrib.get("term", "")
                )
                if value:
                    tags.append(value)
        items.append({
            "title": title,
            "url": link,
            "published_at": date,
            "summary": summary,
            "author": author,
            "tags": tags,
        })
    return items


def parse_discourse(body: bytes, source: dict) -> list[dict]:
    data = json.loads(body.decode("utf-8", "replace"))
    topics = ((data.get("topic_list") or {}).get("topics") or [])
    items = []
    for topic in topics:
        slug = topic.get("slug") or "topic"
        topic_id = topic.get("id")
        if not topic_id:
            continue
        items.append({
            "title": topic.get("title") or topic.get("fancy_title") or "",
            "url": f"https://ask.vrchat.com/t/{slug}/{topic_id}",
            "published_at": topic.get("created_at"),
            "updated_at": topic.get("last_posted_at") or topic.get("bumped_at"),
            "summary": topic.get("excerpt") or "",
            "author": "",
            "tags": topic.get("tags") or [],
            "metadata": {
                "pinned": bool(topic.get("pinned")),
                "posts_count": topic.get("posts_count"),
            },
        })
    return items


def parse_steam(body: bytes, source: dict) -> list[dict]:
    data = json.loads(body.decode("utf-8", "replace"))
    news = ((data.get("appnews") or {}).get("newsitems") or [])
    return [{
        "title": item.get("title") or "",
        "url": item.get("url") or "",
        "published_at": item.get("date"),
        "summary": item.get("contents") or "",
        "author": item.get("author") or item.get("feedlabel") or "",
        "tags": item.get("tags") or [],
        "metadata": {"feed": item.get("feedname") or item.get("feedlabel") or ""},
    } for item in news]


def parse_statuspage(body: bytes, source: dict) -> list[dict]:
    data = json.loads(body.decode("utf-8", "replace"))
    items = []
    for kind in ("incidents", "scheduled_maintenances"):
        for incident in data.get(kind) or []:
            updates = incident.get("incident_updates") or []
            latest = updates[0] if updates else {}
            items.append({
                "title": incident.get("name") or "",
                "url": incident.get("shortlink") or "https://status.vrchat.com/",
                "published_at": (
                    incident.get("created_at") or incident.get("scheduled_for")
                ),
                "updated_at": (
                    incident.get("updated_at") or latest.get("updated_at")
                ),
                "summary": latest.get("body") or incident.get("status") or "",
                "author": "VRChat Status",
                "tags": [
                    incident.get("status") or "", incident.get("impact") or "",
                ],
                "metadata": {
                    "status": incident.get("status"),
                    "impact": incident.get("impact"),
                    "scheduled_for": incident.get("scheduled_for"),
                    "scheduled_until": incident.get("scheduled_until"),
                },
            })
    return items


MONTHS = {
    name: index + 1
    for index, name in enumerate([
        "january", "february", "march", "april", "may", "june", "july",
        "august", "september", "october", "november", "december",
    ])
}


def parse_docs_llms(
    body: bytes, source: dict, now: dt.datetime
) -> list[dict]:
    text = body.decode("utf-8", "replace")
    section = ""
    items = []
    link_re = re.compile(r"-\s+\[([^\]]+)\]\((https?://[^)]+)\)(?::\s*(.*))?")
    for line in text.splitlines():
        heading = re.match(r"^#{1,4}\s+(.*)$", line.strip())
        if heading:
            section = heading.group(1).strip()
            continue
        match = link_re.search(line)
        if not match:
            continue
        title, url, description = match.groups()
        description = description or ""
        if not (
            "release" in section.lower()
            or re.search(r"\b(vrchat|sdk|release)\b", title, re.I)
        ):
            continue
        published = None
        date_match = re.search(
            r"\b(January|February|March|April|May|June|July|August|"
            r"September|October|November|December)\s+(\d{1,2})"
            r"(?:,?\s+(20\d{2}))?\b",
            description,
            re.I,
        )
        if date_match:
            month = MONTHS[date_match.group(1).lower()]
            day = int(date_match.group(2))
            year = int(date_match.group(3)) if date_match.group(3) else now.year
            try:
                candidate_date = dt.datetime(year, month, day, tzinfo=UTC)
            except ValueError:
                candidate_date = None
            if (
                candidate_date
                and not date_match.group(3)
                and candidate_date > now + dt.timedelta(days=31)
            ):
                candidate_date = candidate_date.replace(year=now.year - 1)
            published = candidate_date
        items.append({
            "title": title,
            "url": url,
            "published_at": iso(published),
            "summary": description,
            "author": "VRChat",
            "tags": [section],
        })
    return items



def parse_html_links(body: bytes, source: dict) -> list[dict]:
    text = body.decode("utf-8", "replace")
    link_pattern = source.get("link_regex") or ""
    link_re = re.compile(link_pattern) if link_pattern else None
    anchor_re = re.compile(
        r"<a\b[^>]*\bhref\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))"
        r"[^>]*>(.*?)</a>",
        re.I | re.S,
    )
    items = []
    seen_urls = set()
    for match in anchor_re.finditer(text):
        href = next(group for group in match.groups()[:3] if group)
        inner = match.group(4) or ""
        alt_match = re.search(
            r"<img\b[^>]*\balt\s*=\s*(?:\"([^\"]*)\"|'([^']*)')",
            inner,
            re.I,
        )
        alt = ""
        if alt_match:
            alt = alt_match.group(1) or alt_match.group(2) or ""
        alt = clean_text(alt)
        inner_text = clean_text(inner)
        title = inner_text
        # Sale cards often put only the price in anchor text and the
        # product name in the image alt. Prefer a descriptive alt then.
        if alt and (
            not inner_text
            or re.fullmatch(r"[¥￥]?[\d,]+(?:円)?", inner_text)
            or len(alt) > len(inner_text) * 2
        ):
            title = alt
        url = canonical_url(href, source.get("url"))
        if not url or url in seen_urls:
            continue
        if link_re and not link_re.search(url):
            continue
        if len(title) < 4 or title.lower() in NAV_TITLES:
            continue
        raw_context = text[max(0, match.start() - 500): match.end() + 900]
        raw_context = re.sub(
            r"<(script|style|svg)\b.*?</\1>", " ", raw_context,
            flags=re.I | re.S,
        )
        # The slice can begin inside a tag; drop that leading fragment.
        if "<" not in raw_context.split(">", 1)[0] and "=" in raw_context.split(">", 1)[0]:
            raw_context = raw_context.split(">", 1)[1] if ">" in raw_context else ""
        context = clean_text(raw_context)
        published = parse_datetime(context)
        price_match = re.search(
            r"(?:¥|￥)\s?[\d,]+"
            r"(?:\s*(?:→|->|〜|~|-)\s*(?:¥|￥)?\s?[\d,]+)?"
            r"|[\d,]+\s*円(?:\s*(?:→|->|〜|~|-)\s*[\d,]+\s*円)?"
            r"|\d{1,3}%\s*OFF",
            context,
            re.I,
        )
        price_text = price_match.group(0) if price_match else None
        if not price_text and re.fullmatch(r"[¥￥]?[\d,]+(?:円)?", inner_text):
            price_text = inner_text
        summary = context
        if title in summary:
            summary = summary.replace(title, "", 1).strip(" -|｜")
        items.append({
            "title": title,
            "url": url,
            "published_at": iso(published),
            "summary": summary,
            "author": "",
            "tags": [],
            "metadata": {
                "price_text": price_text,
            },
        })
        seen_urls.add(url)
    return items


def parse_source(body: bytes, source: dict, now: dt.datetime) -> list[dict]:
    kind = source.get("type")
    if kind == "feed":
        return parse_feed(body, source)
    if kind == "discourse_json":
        return parse_discourse(body, source)
    if kind == "steam_news":
        return parse_steam(body, source)
    if kind == "statuspage":
        return parse_statuspage(body, source)
    if kind == "docs_llms":
        return parse_docs_llms(body, source, now)
    if kind == "html_links":
        return parse_html_links(body, source)
    raise ValueError(f"unknown source type: {kind}")


class RobotsCache:
    def __init__(self) -> None:
        self.cache: dict[
            str, urllib.robotparser.RobotFileParser | None
        ] = {}

    def allowed(self, url: str) -> bool:
        parts = urllib.parse.urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.cache:
            parser = urllib.robotparser.RobotFileParser()
            request = urllib.request.Request(
                origin + "/robots.txt",
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/plain,*/*;q=0.1",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    body = response.read(512 * 1024).decode(
                        "utf-8", "replace"
                    )
                parser.parse(body.splitlines())
                self.cache[origin] = parser
            except urllib.error.HTTPError as error:
                if 400 <= error.code < 500 and error.code not in {401, 403}:
                    self.cache[origin] = None
                else:
                    parser.parse(["User-agent: *", "Disallow: /"])
                    self.cache[origin] = parser
            except Exception:
                # A robots fetch failure is not permission to ignore it.
                parser.parse(["User-agent: *", "Disallow: /"])
                self.cache[origin] = parser
        parser = self.cache[origin]
        return True if parser is None else parser.can_fetch(USER_AGENT, url)


def fetch_source(
    source: dict,
    prior_state: dict,
    robots: RobotsCache,
) -> tuple[bytes | None, dict]:
    url = source["url"]
    health = {
        "id": source["id"],
        "name": source.get("name", source["id"]),
        "label": source.get("label", source["id"]),
        "categories": source.get("categories") or [],
        "url": url,
        "coverage": source.get("coverage", "full"),
        "status": "error",
        "http_status": None,
        "error": None,
        "item_count": 0,
        "candidate_count": 0,
        "new_candidate_count": 0,
        "newest_published_at": prior_state.get("newest_published_at"),
        "unchanged": False,
    }
    if source.get("respect_robots", True) and not robots.allowed(url):
        health.update({
            "status": "robots_disallowed",
            "error": "robots.txt disallows collector",
        })
        return None, health

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": (
            "application/rss+xml, application/atom+xml, application/json, "
            "text/html, text/plain;q=0.9, */*;q=0.1"
        ),
        "Accept-Language": "ja,en;q=0.8",
    }
    if prior_state.get("etag"):
        headers["If-None-Match"] = prior_state["etag"]
    if prior_state.get("last_modified"):
        headers["If-Modified-Since"] = prior_state["last_modified"]

    last_error: Exception | None = None
    for attempt in range(2):
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                body = response.read(MAX_BYTES + 1)
                health["http_status"] = response.status
                if len(body) > MAX_BYTES:
                    health.update({
                        "status": "too_large",
                        "error": f"response exceeds {MAX_BYTES} bytes",
                    })
                    return None, health
                digest = hashlib.sha256(body).hexdigest()
                health["unchanged"] = digest == prior_state.get("hash")
                health["_etag"] = response.headers.get("ETag")
                health["_last_modified"] = response.headers.get(
                    "Last-Modified"
                )
                health["_hash"] = digest
                health["status"] = "ok"
                return body, health
        except urllib.error.HTTPError as error:
            health["http_status"] = error.code
            if error.code == 304:
                health.update({
                    "status": "not_modified",
                    "unchanged": True,
                })
                return None, health
            health["error"] = f"HTTP {error.code} {error.reason}"
            if error.code == 429:
                health["status"] = "rate_limited"
                retry_after = (
                    error.headers.get("Retry-After") if error.headers else None
                )
                if retry_after:
                    health["retry_after"] = retry_after
                return None, health
            if error.code < 500 or attempt == 1:
                health["status"] = "http_error"
                return None, health
            last_error = error
        except Exception as error:
            last_error = error
            if attempt == 1:
                health.update({
                    "status": "fetch_error",
                    "error": f"{type(error).__name__}: {error}",
                })
                return None, health
        time.sleep(1.0)
    health.update({"status": "fetch_error", "error": str(last_error)})
    return None, health



PRICE_RE = re.compile(
    r"(?:¥|￥)\s?[\d,]+(?:\s*(?:→|->|〜|~|-)\s*(?:¥|￥)?\s?[\d,]+)?"
    r"|[\d,]+\s*円(?:\s*(?:→|->|〜|~|-)\s*[\d,]+\s*円)?"
    r"|\d{1,3}%\s*OFF",
    re.I,
)
DATE_TEXT_RE = re.compile(
    r"20\d{2}年\d{1,2}月\d{1,2}日(?:\s*\d{1,2}:\d{2})?"
    r"|20\d{2}[/-]\d{1,2}[/-]\d{1,2}(?:\s*\d{1,2}:\d{2})?"
    r"|\d{1,2}月\d{1,2}日(?:\s*\d{1,2}:\d{2})?(?:まで|から|〜|~)?"
)


def _meta_content(text: str, names: tuple[str, ...]) -> str:
    for name in names:
        pattern = (
            r"<meta\b[^>]*(?:name|property)\s*=\s*[\"']"
            + re.escape(name)
            + r"[\"'][^>]*\bcontent\s*=\s*(?:\"([^\"]*)\"|'([^']*)')"
        )
        match = re.search(pattern, text, re.I | re.S)
        if match:
            return clean_text(match.group(1) or match.group(2) or "", 240)
        pattern = (
            r"<meta\b[^>]*\bcontent\s*=\s*(?:\"([^\"]*)\"|'([^']*)')"
            r"[^>]*(?:name|property)\s*=\s*[\"']"
            + re.escape(name)
            + r"[\"']"
        )
        match = re.search(pattern, text, re.I | re.S)
        if match:
            return clean_text(match.group(1) or match.group(2) or "", 240)
    return ""


def _json_ld_facts(text: str) -> dict:
    facts: dict[str, list[str]] = {"dates": [], "prices": []}
    for match in re.finditer(
        r"<script\b[^>]*type\s*=\s*[\"']application/ld\+json[\"'][^>]*>"
        r"(.*?)</script>",
        text, re.I | re.S,
    ):
        try:
            data = json.loads(html.unescape(match.group(1)).strip())
        except (ValueError, TypeError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for key, value in node.items():
                    lowered = str(key).lower()
                    if lowered in {
                        "datepublished", "datemodified", "startdate",
                        "enddate", "validfrom", "validthrough",
                    } and isinstance(value, (str, int, float)):
                        parsed = parse_datetime(value)
                        facts["dates"].append(iso(parsed) or str(value))
                    elif lowered in {"price", "lowprice", "highprice"} and isinstance(
                        value, (str, int, float)
                    ):
                        facts["prices"].append(str(value))
                    else:
                        stack.append(value)
            elif isinstance(node, list):
                stack.extend(node)
    return facts


def extract_detail_metadata(body: bytes, url: str) -> dict:
    """Extract structured facts from a candidate detail page.

    Mechanical only: meta description, JSON-LD dates/prices, and short
    price/date-bearing sentences. No article body is stored.
    """
    text = body.decode("utf-8", "replace")
    description = _meta_content(
        text, ("description", "og:description", "twitter:description")
    )
    published = _meta_content(
        text, ("article:published_time", "datePublished", "pubdate")
    )
    modified = _meta_content(
        text, ("article:modified_time", "dateModified")
    )
    facts = _json_ld_facts(text)
    visible = re.sub(
        r"<(script|style|svg|nav|header|footer)\b.*?</\1>",
        " ", text, flags=re.I | re.S,
    )
    visible = clean_text(visible)
    prices = list(dict.fromkeys(
        facts["prices"] + [m.group(0) for m in PRICE_RE.finditer(visible)]
    ))[:6]
    dates = list(dict.fromkeys(
        ([iso(parse_datetime(published))] if published else [])
        + ([iso(parse_datetime(modified))] if modified else [])
        + facts["dates"]
        + [m.group(0) for m in DATE_TEXT_RE.finditer(visible)]
    ))
    dates = [d for d in dates if d][:8]
    snippets = []
    for sentence in re.split(r"(?<=[。！？.!?])\s+", visible):
        sentence = sentence.strip()
        if not (12 <= len(sentence) <= 180):
            continue
        if PRICE_RE.search(sentence) or DATE_TEXT_RE.search(sentence):
            if sentence not in snippets:
                snippets.append(sentence)
        if len(snippets) >= 3:
            break
    return {
        "status": "ok",
        "url": canonical_url(url),
        "description": description,
        "published_at": iso(parse_datetime(published)) if published else None,
        "modified_at": iso(parse_datetime(modified)) if modified else None,
        "dates": dates,
        "prices": prices,
        "snippets": snippets,
    }


def fetch_detail(candidate: dict, robots: RobotsCache) -> dict:
    url = candidate.get("url") or ""
    if not url or not robots.allowed(url):
        return {"status": "robots_disallowed", "url": url}
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
            "Accept-Language": "ja,en;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read(2 * 1024 * 1024 + 1)
            if len(body) > 2 * 1024 * 1024:
                return {"status": "too_large", "url": url}
            detail = extract_detail_metadata(body, response.geturl())
            detail["http_status"] = response.status
            return detail
    except urllib.error.HTTPError as error:
        status = "rate_limited" if error.code == 429 else "http_error"
        return {
            "status": status, "url": url,
            "http_status": error.code,
            "error": f"HTTP {error.code} {error.reason}",
        }
    except Exception as error:  # detail failure is data, not process failure
        return {
            "status": "fetch_error", "url": url,
            "error": f"{type(error).__name__}: {error}",
        }


def enrich_candidates(
    candidates: list[dict],
    config: dict,
    robots: RobotsCache,
    fetch_fn=None,
) -> dict:
    """Mechanically fetch detail facts for pending candidates.

    Bounded (default 24/slot) so the LLM does not browse every candidate
    page itself. Already-enriched ledger rows are skipped.
    """
    limit = int(config.get("detail_max_candidates", 24))
    stats = {"attempted": 0, "succeeded": 0, "failed": 0, "skipped": 0}
    fetch = fetch_fn or (lambda cand: fetch_detail(cand, robots))
    for candidate in candidates:
        metadata = candidate.setdefault("metadata", {})
        if (metadata.get("detail") or {}).get("status") == "ok":
            stats["skipped"] += 1
            continue
        if stats["attempted"] >= limit:
            stats["skipped"] += 1
            continue
        stats["attempted"] += 1
        detail = fetch(candidate)
        metadata["detail"] = detail
        if detail.get("status") == "ok":
            stats["succeeded"] += 1
            if detail.get("description") and not candidate.get("summary"):
                candidate["summary"] = detail["description"]
            if detail.get("published_at") and not candidate.get("published_at"):
                candidate["published_at"] = detail["published_at"]
            if detail.get("modified_at") and not candidate.get("updated_at"):
                candidate["updated_at"] = detail["modified_at"]
        else:
            stats["failed"] += 1
        time.sleep(0.15)
    return stats


def candidate_key(candidate: dict) -> str:
    basis = candidate.get("url") or normalize_title(candidate.get("title"))
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:24]


def merge_candidate(existing: dict, incoming: dict) -> dict:
    merged = dict(existing)
    for field in ("categories", "source_ids", "source_labels", "tags"):
        values = []
        combined = (existing.get(field) or []) + (incoming.get(field) or [])
        for value in combined:
            if value and value not in values:
                values.append(value)
        merged[field] = values
    if (incoming.get("relevance") or 0) > (existing.get("relevance") or 0):
        for field in ("title", "url", "summary", "author", "relevance"):
            if incoming.get(field):
                merged[field] = incoming[field]
    for field in ("published_at", "updated_at"):
        dates = [
            parse_datetime(existing.get(field)),
            parse_datetime(incoming.get(field)),
        ]
        dates = [date for date in dates if date]
        if dates:
            merged[field] = iso(max(dates))
    metadata = dict(existing.get("metadata") or {})
    for key, value in (incoming.get("metadata") or {}).items():
        if value not in (None, "", []):
            metadata[key] = value
    merged["metadata"] = metadata
    return merged


def load_json(path: Path, default: dict) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else default
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def markdown_escape(text: object) -> str:
    return (
        clean_text(text)
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("|", "\\|")
    )


def render_markdown(snapshot: dict) -> str:
    generated = parse_datetime(snapshot["generated_at"])
    if generated:
        generated_jst = generated.astimezone(JST).strftime(
            "%Y-%m-%d %H:%M JST"
        )
    else:
        generated_jst = snapshot["generated_at"]
    lines = [
        "# VRChatニュース収集snapshot",
        "",
        f"生成: {generated_jst} / trigger: "
        f"{snapshot.get('trigger') or 'unknown'} / "
        f"候補: {len(snapshot['candidates'])}件 / "
        f"出典: {len(snapshot['sources'])}件",
        "",
        "候補は機械収集・機械フィルタ済みメタデータです。"
        "採用前に出典ページで確認してください。",
        "",
        "## 出典状態",
        "",
    ]
    for source in snapshot["sources"]:
        detail = source["status"]
        if source.get("http_status"):
            detail += f" HTTP {source['http_status']}"
        if source.get("error"):
            detail += f" / {source['error']}"
        lines.append(
            f"- {source['label']} ({source['id']}): {detail}; "
            f"items={source['item_count']} "
            f"candidates={source['candidate_count']} "
            f"new={source['new_candidate_count']} "
            f"newest={source.get('newest_published_at') or '-'}"
        )
    if snapshot.get("coverage_gaps"):
        lines.extend(["", "## 収集対象外・部分対象", ""])
        lines.extend(f"- {gap}" for gap in snapshot["coverage_gaps"])

    lines.extend(["", "## 候補", ""])
    if not snapshot["candidates"]:
        lines.append("候補はありません。")
    # One row per candidate even when it belongs to several categories;
    # repeating rows by category would inflate the worker's reading cost.
    for candidate in snapshot["candidates"]:
        date = (
            candidate.get("updated_at")
            or candidate.get("published_at")
            or "date unknown"
        )
        labels = ", ".join(candidate.get("source_labels") or [])
        categories = ",".join(candidate.get("categories") or ["unknown"])
        summary = markdown_escape(
            clean_text(candidate.get("summary"), 140)
        )
        price = (candidate.get("metadata") or {}).get("price_text")
        extra = f" / {price}" if price else ""
        lines.append(
            f"- [{markdown_escape(candidate['title'])}]"
            f"({candidate['url']}) | {categories} | {labels} | {date} | "
            f"relevance={candidate.get('relevance', 0)}{extra}"
        )
        if summary:
            lines.append(f"  {summary}")
        detail = (candidate.get("metadata") or {}).get("detail") or {}
        if detail.get("status") == "ok":
            facts = []
            if detail.get("prices"):
                facts.append("価格: " + " / ".join(detail["prices"][:4]))
            if detail.get("dates"):
                facts.append("日付: " + " / ".join(detail["dates"][:4]))
            if detail.get("description"):
                facts.append(clean_text(detail["description"], 160))
            if facts:
                lines.append("  詳細機械抽出: " + " | ".join(facts))
        elif detail.get("status"):
            lines.append(f"  詳細機械抽出: {detail['status']}")
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"



def collect(
    config: dict,
    prior_state: dict,
    trigger: str,
    now: dt.datetime | None = None,
) -> tuple[dict, dict]:
    now = now or utcnow()
    robots = RobotsCache()
    source_states = dict(prior_state.get("sources") or {})
    ledger = dict(prior_state.get("ledger") or {})
    health_rows = []
    current: dict[str, dict] = {}
    title_index: dict[str, str] = {}

    for source in config.get("sources") or []:
        prior = source_states.get(source["id"]) or {}
        body, health = fetch_source(source, prior, robots)
        parsed: list[dict] = []
        if body is not None:
            try:
                parsed = parse_source(body, source, now)
            except Exception as error:
                health.update({
                    "status": "parse_error",
                    "error": f"{type(error).__name__}: {error}",
                })
                parsed = []
        health["item_count"] = len(parsed)
        accepted = []
        for raw in parsed:
            candidate = dict(raw)
            candidate["categories"] = list(source.get("categories") or [])
            candidate["source_ids"] = [source["id"]]
            candidate["source_labels"] = [
                source.get("label", source["id"])
            ]
            if passes_filters(source, candidate, now):
                accepted.append(candidate)
        accepted.sort(
            key=lambda item: (
                item.get("relevance", 0),
                parse_datetime(
                    item.get("updated_at") or item.get("published_at")
                ) or dt.datetime.min.replace(tzinfo=UTC),
            ),
            reverse=True,
        )
        accepted = accepted[: int(source.get("max_items", 20))]
        health["candidate_count"] = len(accepted)
        newest_dates = [
            parse_datetime(
                item.get("updated_at") or item.get("published_at")
            )
            for item in accepted
        ]
        newest_dates = [date for date in newest_dates if date]
        if newest_dates:
            health["newest_published_at"] = iso(max(newest_dates))

        new_count = 0
        for candidate in accepted:
            key = candidate_key(candidate)
            title_key = normalize_title(candidate["title"])
            existing_key = (
                key if key in current else title_index.get(title_key)
            )
            if existing_key and existing_key in current:
                current[existing_key] = merge_candidate(
                    current[existing_key], candidate
                )
                continue
            if key not in ledger:
                new_count += 1
            current[key] = candidate
            if title_key:
                title_index[title_key] = key
        health["new_candidate_count"] = new_count

        state_row = dict(prior)
        for health_key, state_key in (
            ("_etag", "etag"),
            ("_last_modified", "last_modified"),
            ("_hash", "hash"),
        ):
            value = health.pop(health_key, None)
            if value:
                state_row[state_key] = value
        if health["status"] in {"ok", "not_modified"}:
            state_row["last_success_at"] = iso(now)
        state_row["last_status"] = health["status"]
        state_row["last_checked_at"] = iso(now)
        if health.get("newest_published_at"):
            state_row["newest_published_at"] = health[
                "newest_published_at"
            ]
        source_states[source["id"]] = state_row
        health_rows.append(health)
        time.sleep(0.15)

    for key, candidate in current.items():
        prior = ledger.get(key) or {}
        first_seen = parse_datetime(prior.get("first_seen_at")) or now
        row = merge_candidate(prior, candidate) if prior else dict(candidate)
        row["key"] = key
        row["first_seen_at"] = iso(first_seen)
        row["last_seen_at"] = iso(now)
        row["is_new"] = prior == {}
        ledger[key] = row

    retention_days = float(config.get("ledger_retention_days", 45))
    cutoff = now - dt.timedelta(days=retention_days)
    ledger = {
        key: row
        for key, row in ledger.items()
        if (parse_datetime(row.get("last_seen_at")) or now) >= cutoff
    }
    if len(ledger) > 5000:
        ledger = dict(sorted(
            ledger.items(),
            key=lambda item: (
                parse_datetime(item[1].get("last_seen_at"))
                or dt.datetime.min.replace(tzinfo=UTC)
            ),
            reverse=True,
        )[:5000])

    pending_hours = float(config.get("pending_window_hours", 6))
    pending_cutoff = now - dt.timedelta(hours=pending_hours)
    pending = [
        row for row in ledger.values()
        if (parse_datetime(row.get("first_seen_at")) or now)
        >= pending_cutoff
    ]
    pending.sort(
        key=lambda item: (
            item.get("relevance", 0),
            parse_datetime(item.get("first_seen_at"))
            or dt.datetime.min.replace(tzinfo=UTC),
        ),
        reverse=True,
    )
    # Balance categories so one prolific source cannot crowd out the rest.
    per_category = int(config.get("pending_per_category", 12))
    category_counts: dict[str, int] = {}
    selected = []
    for row in pending:
        categories = row.get("categories") or ["unknown"]
        if all(category_counts.get(cat, 0) >= per_category for cat in categories):
            continue
        selected.append(row)
        for cat in categories:
            category_counts[cat] = category_counts.get(cat, 0) + 1
    pending = selected[: int(config.get("max_candidates", 80))]
    detail_stats = enrich_candidates(pending, config, robots)
    # Persist enriched detail back into the ledger so the next slot does
    # not refetch the same pages.
    for row in pending:
        if row.get("key") in ledger:
            ledger[row["key"]] = row

    snapshot = {
        "schema_version": 1,
        "generated_at": iso(now),
        "trigger": trigger,
        "pending_window_hours": pending_hours,
        "stats": {
            "source_count": len(health_rows),
            "source_ok_count": sum(
                1 for row in health_rows
                if row["status"] in {"ok", "not_modified"}
            ),
            "candidate_count": len(pending),
            "new_candidate_count": sum(
                1 for row in pending if row.get("is_new")
            ),
            "detail": detail_stats,
        },
        "sources": health_rows,
        "candidates": pending,
        "coverage_gaps": config.get("coverage_gaps") or [],
    }
    state = {
        "schema_version": 1,
        "updated_at": iso(now),
        "sources": source_states,
        "ledger": ledger,
    }
    return snapshot, state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Collect VRChat news candidates mechanically"
    )
    parser.add_argument("--config", required=True)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--trigger", default="manual")
    args = parser.parse_args(argv)

    config = load_json(Path(args.config), {})
    if not config.get("sources"):
        print("collector config has no sources", file=sys.stderr)
        return 2
    data_dir = Path(args.data_dir)
    prior_state = load_json(
        data_dir / "state.json", {"sources": {}, "ledger": {}}
    )
    snapshot, state = collect(config, prior_state, args.trigger)
    write_json(data_dir / "latest.json", snapshot)
    write_json(data_dir / "state.json", state)
    markdown_path = data_dir / "latest.md"
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = markdown_path.with_suffix(".md.tmp")
    tmp.write_text(render_markdown(snapshot), encoding="utf-8")
    tmp.replace(markdown_path)
    print(json.dumps(snapshot["stats"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
