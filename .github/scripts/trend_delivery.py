#!/usr/bin/env python3
"""トレンド機械配送: data/news/trend の枠ファイルをwebhookへ流す。

生成なし。収集・整形済み枠ファイルをそのまま投稿し、配送済みは
news-delivery-requests/trend-delivered.json に記録する。束配送
(news-delivery)の台帳で delivered 済みの枠は二重投稿しない。
TREND_TEST=1 の時は最新枠を【テスト】付きで流し、proofを書く
(配送済みstateは更新しない)。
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
STATE = "news-delivery-requests/trend-delivered.json"
PROOF = "news-delivery-requests/trend-test-proof.txt"
SLOT_RE = re.compile(r"^(\d{8})-(\d{4})(-status)?\.md$")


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
                     "User-Agent": "ruru-trend-delivery/1.0"})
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


def main():
    webhook = (os.environ.get("DISCORD_WEBHOOK_URL_TREND")
               or os.environ.get("DISCORD_WEBHOOK_URL") or "")
    if not webhook:
        print("webhook secret missing: trend")
        return 1
    trend_dir = os.path.join("data", "news", "trend")
    files = sorted(f for f in os.listdir(trend_dir) if SLOT_RE.match(f))
    if not files:
        print("no trend files")
        return 1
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
    if os.environ.get("TREND_TEST") == "1":
        name = [f for f in files if "-status" not in f][-1]
        with open(os.path.join(trend_dir, name)) as fh:
            text = fh.read()
        ids = post(webhook, "【テスト】トレンド配送テスト\n" + text)
        proof = ("trend-test posted_at=%s file=%s message_ids=%s marker=%s\n"
                 % (now.isoformat(), name, ",".join(ids),
                    os.environ.get("TREND_MARKER", "")))
        with open(PROOF, "w") as fh:
            fh.write(proof)
            fh.write("\n".join(text.splitlines()[:12]) + "\n")
        print(proof.strip())
        return 0
    # 止まっていた分(20261223以降)を全部、古い順に流す。
    cutoff = "20261223"
    sent = 0
    for name in files:
        if name[:8] < cutoff:
            continue
        if name in state and state[name].get("message_ids"):
            continue
        rec = ledger.get("news/trend/" + name) or {}
        if rec.get("state") == "delivered" or rec.get("message_ids"):
            state[name] = {"via": "bundle-ledger"}
            continue
        if rec.get("state") == "posting":
            # 束配送のclaim中。競合投稿せず次pollで再照合する。
            continue
        with open(os.path.join(trend_dir, name)) as fh:
            text = fh.read()
        if not text.strip():
            continue
        ids = post(webhook, text)
        state[name] = {
            "message_ids": ids,
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "posted_at": now.isoformat(),
        }
        sent += 1
        print("posted %s ids=%s" % (name, ",".join(ids)))
        with open(STATE, "w") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=1, sort_keys=True)
    with open(STATE, "w") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1, sort_keys=True)
    print("trend sent=%d state=%d" % (sent, len(state)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
