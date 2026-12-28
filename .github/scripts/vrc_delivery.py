#!/usr/bin/env python3
"""VRChatカテゴリ機械配送: data/news/<cat> の枠ファイルをwebhookへ流す。

生成なし。トレンド専用配送(trend_delivery.py)の同型を残り11カテゴリへ
広げたもの。20261223-0015枠以降の未配送ファイルを全部流し、配送済みは news-delivery-requests/vrc-delivered.json に
message_ids付きで記録する。束配送(news-delivery)の台帳で配送済みの
ファイルは二重投稿しない。webhook secretが無いカテゴリは失敗として
数え、他カテゴリの配送は止めない。
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
STATE = "news-delivery-requests/vrc-delivered.json"
START = "20261223-0015"
CATEGORIES = ["world", "avatar", "event", "new", "sale", "official",
              "status", "tech", "event_schedule", "society", "update", "report"]
SLOT_RE = re.compile(r"^(\d{8})-(\d{4})(-status)?\.md$")
UPDATE_RE = re.compile(r"^(\d{8})-(\d{4})-.*\.md$")


def post(webhook, text):
    ids = []
    chunks, cur = [], ""
    for line in text.splitlines(True):
        if len(cur) + len(line) > 1900 and cur:
            chunks.append(cur)
            cur = ""
        cur += line
    if cur.strip():
        chunks.append(cur)
    for chunk in chunks:
        req = urllib.request.Request(
            webhook + ("&" if "?" in webhook else "?") + "wait=true",
            data=json.dumps({"content": chunk}).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "vrc-mechanical-delivery/1.0"})
        for attempt in range(8):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    ids.append(json.load(resp)["id"])
                break
            except urllib.error.HTTPError as exc:
                if exc.code != 429 or attempt == 7:
                    raise
                try:
                    wait = float(json.load(exc).get("retry_after", 2))
                except Exception:
                    wait = 2
                time.sleep(min(wait + 0.5, 30))
    return ids


def targets(cat, folder):
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    out = []
    for name in names:
        m = (UPDATE_RE if cat == "update" else SLOT_RE).match(name)
        if not m:
            continue
        slot = "%s-%s" % (m.group(1), m.group(2))
        if cat == "update":
            if slot[:8] < START[:8]:
                continue
        elif slot < START:
            continue
        out.append(name)
    return out


def main():
    ledger = {}
    try:
        with open(os.path.join("data", "state", "deliveries.json")) as fh:
            ledger = json.load(fh).get("files", {})
    except (OSError, ValueError):
        pass
    state = {}
    if os.path.exists(STATE):
        with open(STATE) as fh:
            state = json.load(fh)
    now = datetime.now(JST)
    sent = failed = 0
    for cat in CATEGORIES:
        folder = os.path.join("data", "news", cat)
        pending = [n for n in targets(cat, folder)
                   if "%s/%s" % (cat, n) not in state]
        if not pending:
            print("%s pending=0" % cat)
            continue
        webhook = os.environ.get(
            "DISCORD_WEBHOOK_URL_" + cat.upper()) or ""
        if not webhook:
            print("%s webhook secret missing pending=%d" % (cat, len(pending)))
            failed += len(pending)
            continue
        for name in pending:
            key = "%s/%s" % (cat, name)
            rec = ledger.get("news/" + key) or {}
            if rec.get("state") == "posting":
                # 束配送のclaim中。競合投稿せず次回再照合する。
                continue
            if rec.get("message_ids"):
                state[key] = {"via": "bundle-ledger",
                              "message_ids": rec["message_ids"]}
                print("%s bundle-ledger ids=%s" % (key, ",".join(rec["message_ids"])))
                continue
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                text = fh.read()
            if not text.strip():
                continue
            try:
                ids = post(webhook, text)
            except Exception as exc:  # 1件の失敗で他を止めない
                print("%s FAILED %s" % (key, type(exc).__name__))
                failed += 1
                continue
            state[key] = {
                "message_ids": ids,
                "sha256": hashlib.sha256(text.encode()).hexdigest(),
                "posted_at": now.isoformat(),
            }
            sent += 1
            print("posted %s ids=%s" % (key, ",".join(ids)))
            with open(STATE, "w") as fh:
                json.dump(state, fh, ensure_ascii=False, indent=1, sort_keys=True)
    with open(STATE, "w") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1, sort_keys=True)
    print("vrc sent=%d failed=%d state=%d" % (sent, failed, len(state)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
