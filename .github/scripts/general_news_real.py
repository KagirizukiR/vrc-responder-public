#!/usr/bin/env python3
"""機械収集した一般ニュース全部を、重要・規模度（大中小）×メディア別embedで
real webhookへ機械配送する。判定はLLMではなく機械信号のみ。

信号と配点:
  +3 主要（top）カテゴリ掲載
  +2 カテゴリ重複掲載（追加カテゴリごと、最大+4）
  +3 同一見出し（正規化一致）が3メディア以上 / +2 が2メディア
  +2 見出し中の規模数字（兆・億・万＋円/人/世帯/件/ドル、または2桁%）
  +2 規模・重要語（速報/緊急/地震/津波/戦争/侵攻/首相/大統領/政府/国会/
     選挙/死亡/死者/逮捕/起訴/倒産/買収/合併/史上/最大/全国/世界 等）
  +1 主要メディア（NHK/共同通信/時事通信/毎日新聞/産経新聞/Yahoo!ニュース等）
判定: 甚大=6点以上、大=4〜5点、中=2〜3点、小=1点、極小=0点。甚大→大→中→小→極小の順に流す。

定時枠（3時間おき:15）では、配送済みURLをstateへ記録して重複を避け、
新たに収集された全部（間引きなし）を流す。FORCE_ALL=1でstateを無視して
対象日の全部を再送する。
"""
import collections
import datetime
import glob
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

JST = datetime.timezone(datetime.timedelta(hours=9))
LINE = re.compile(r"- (.+?) JST \| (.+?) \| (.+?) \| (\S+)")
SCALE_NUM = re.compile(
    r"(\d[\d,.]*\s*(兆|億|万)\s*(円|人|世帯|件|ドル|戸|台|本|票))|(\d{2,}(\.\d+)?\s*[%％])")
STRONG = ("速報", "緊急", "地震", "津波", "台風", "戦争", "侵攻", "ミサイル",
          "首相", "大統領", "政府", "国会", "選挙", "死亡", "死者", "逮捕",
          "起訴", "倒産", "買収", "合併", "史上", "最大", "最悪", "全国",
          "世界", "金利", "利上げ", "利下げ", "株価", "円安", "円高")
MAJOR_MEDIA = ("NHK", "共同通信", "時事通信", "毎日新聞", "産経新聞",
               "読売新聞", "朝日新聞", "日本経済新聞", "Yahoo!ニュース",
               "47NEWS", "ロイター", "AP通信", "AFP")
CATEGORY_LABEL = {
    "top": "主要", "politics": "政治", "economy": "経済", "society": "社会",
    "international": "国際", "sports": "スポーツ", "entertainment": "エンタメ",
    "technology": "テクノロジー", "science": "科学", "life": "ライフ",
    "local": "地域", "culture": "文化", "weather": "天気",
}
SIZE_ORDER = ("甚大", "大", "中", "小", "極小")


def norm_title(title):
    return re.sub(r"[\s　「」『』()（）\[\]・:：!！?？]", "", title).lower()


def load_items(data_root, days):
    by_url = {}
    rows = 0
    for day in days:
        for path in sorted(glob.glob(os.path.join(data_root, "*", day + ".md"))):
            category = os.path.basename(os.path.dirname(path))
            if category == "weather":
                continue
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    m = LINE.match(line.strip())
                    if not m:
                        continue
                    rows += 1
                    when, media, title, url = m.groups()
                    item = by_url.get(url)
                    if item is None:
                        item = {"when": when, "media": media, "title": title,
                                "url": url, "categories": set(), "day": day}
                        by_url[url] = item
                    item["categories"].add(category)
    items = list(by_url.values())
    title_media = collections.defaultdict(set)
    for item in items:
        title_media[norm_title(item["title"])].add(item["media"])
    for item in items:
        score = 0
        if "top" in item["categories"]:
            score += 3
        score += min(4, 2 * (len(item["categories"]) - 1))
        dup = len(title_media[norm_title(item["title"])])
        if dup >= 3:
            score += 3
        elif dup == 2:
            score += 2
        if SCALE_NUM.search(item["title"]):
            score += 2
        if any(w in item["title"] for w in STRONG):
            score += 2
        if item["media"].startswith(MAJOR_MEDIA):
            score += 1
        item["score"] = score
        item["size"] = ("甚大" if score >= 6 else "大" if score >= 4 else
                        "中" if score >= 2 else "小" if score == 1 else "極小")
    return items, rows


def build_messages(items, header):
    messages = []
    for size in SIZE_ORDER:
        group = [i for i in items if i["size"] == size]
        if not group:
            continue
        by_media = collections.defaultdict(list)
        for item in group:
            by_media[item["media"]].append(item)
        embeds = []
        for media in sorted(by_media, key=lambda m: (-len(by_media[m]), m)):
            rows = sorted(by_media[media], key=lambda i: i["when"], reverse=True)
            chunk, chunk_items = [], []
            for item in rows:
                line = "- %s JST | %s | %s | %s" % (
                    item["when"], item["media"], item["title"], item["url"])
                if chunk and len("\n".join(chunk)) + len(line) + 1 > 3900:
                    embeds.append((media, chunk, chunk_items))
                    chunk, chunk_items = [], []
                chunk.append(line)
                chunk_items.append(item)
            if chunk:
                embeds.append((media, chunk, chunk_items))
        current, current_items, current_len = [], [], 0
        first = True
        size_header = "□重要度・規模度 : %s（%d件）" % (size, len(group))
        if header:
            size_header = header + "\n\n" + size_header
        for media, chunk, chunk_items in embeds:
            desc = "\n".join(chunk)
            title = "○%s（%d件）" % (media, len(chunk_items))
            cost = len(title) + len(desc)
            if current and (len(current) >= 10 or current_len + cost > 5500):
                messages.append((size_header if first else "", current, current_items))
                first = False
                current, current_items, current_len = [], [], 0
            current.append({"title": title, "description": desc})
            current_items.extend(chunk_items)
            current_len += cost
        if current:
            messages.append((size_header if first else "", current, current_items))
        header = ""
    return messages


def post(url, content, embeds):
    payload = {"content": content, "embeds": embeds,
               "allowed_mentions": {"parse": []}}
    for attempt in range(6):
        req = urllib.request.Request(
            url + "?wait=true",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "DiscordBot (https://github.com/KagirizukiR/vrc-responder-public, 1.0)"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 5:
                wait = json.loads(exc.read() or b"{}").get("retry_after", 2)
                time.sleep(float(wait) + 0.5)
                continue
            raise


def main():
    data_root = os.environ.get(
        "GENERAL_NEWS_ROOT", "data/responder/knowledge/news/general")
    state_path = os.environ.get(
        "GENERAL_NEWS_STATE", "news-delivery-requests/real-delivered.json")
    force_all = os.environ.get("FORCE_ALL") == "1"
    dry_run = os.environ.get("DRY_RUN") == "1"
    date_env = os.environ.get("NEWS_DATE", "").strip()
    today = datetime.datetime.now(JST).date()
    if date_env:
        days = [date_env]
    else:
        days = [(today - datetime.timedelta(days=1)).isoformat(),
                today.isoformat()]
    items, rows = load_items(data_root, days)
    state = {}
    if os.path.exists(state_path):
        with open(state_path, encoding="utf-8") as fh:
            state = json.load(fh)
    delivered = state.get("delivered", {})
    if not force_all:
        items = [i for i in items
                 if hashlib.sha256(i["url"].encode()).hexdigest() not in delivered]
    cats = collections.Counter()
    for item in items:
        for cat in item["categories"]:
            cats[CATEGORY_LABEL.get(cat, cat)] += 1
    sizes = collections.Counter(i["size"] for i in items)
    media_count = len({i["media"] for i in items})
    print("days", days, "rows", rows, "items", len(items),
          "sizes", dict(sizes), "media", media_count,
          "categories", dict(cats), "force_all", force_all)
    if not items:
        print("nothing to deliver")
        return 0
    size_counts = "・".join("%s%d件" % (z, sizes.get(z, 0)) for z in SIZE_ORDER)
    header = ("# 一般ニュース全部 %s（%s／全%d件・%dメディア）\n"
              "重要・規模度は機械判定（主要掲載・重複掲載・規模数字・重要語・主要メディア）。"
              "甚大→大→中→小→極小、メディアごとに枠分け。" % (
                  "・".join(days), size_counts, len(items), media_count))
    messages = build_messages(items, header)
    print("messages", len(messages),
          "embeds", sum(len(m[1]) for m in messages))
    if dry_run:
        for content, embeds, group in messages:
            print("message embeds", len(embeds), "items", len(group),
                  "chars", len(content) + sum(
                      len(e["title"]) + len(e["description"]) for e in embeds))
        return 0
    url = os.environ.get("DISCORD_WEBHOOK_URL_REAL", "").strip()
    if not url:
        print("DISCORD_WEBHOOK_URL_REAL missing", file=sys.stderr)
        return 2
    cutoff = (today - datetime.timedelta(days=3)).isoformat()
    delivered = {k: v for k, v in delivered.items() if v >= cutoff}
    posted = []
    for content, embeds, group in messages:
        body = post(url, content, embeds)
        posted.append({"id": body.get("id"), "channel_id": body.get("channel_id"),
                       "items": len(group), "embeds": len(embeds)})
        print("posted", body.get("id"), body.get("channel_id"),
              "items", len(group), "embeds", len(embeds))
        for item in group:
            delivered[hashlib.sha256(item["url"].encode()).hexdigest()] = item["day"]
        state = {"delivered": delivered, "last_posted": posted}
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, sort_keys=True)
        time.sleep(1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
