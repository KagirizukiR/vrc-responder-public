#!/usr/bin/env python3

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
try:
 import read_cursor
except Exception:  # copy未同期でも取得を止めない
 read_cursor=None

MAX_WORKERS = 12
# API上限100で頭打ちし要求/実効をfetch_scopeへ。保持48はworkflow側。
DISCORD_MESSAGE_LIMIT_MAX, SNAPSHOT_RETENTION = 100, 48
FETCH_PURPOSES = {
 "reply": "応答/最直近/直近/定期/長期候補。長期はこの取得範囲内の候補のみが対象で、範囲外の古い履歴は未取得",
 "mention_scan": "応答トリガー(メンション/返信)検知のみ。定期/長期候補には使わない"}
def effective_limit(requested):
    try: value = int(requested)
    except (TypeError, ValueError): value = DISCORD_MESSAGE_LIMIT_MAX
    return max(1, min(DISCORD_MESSAGE_LIMIT_MAX, value))
def fetched_channel(entry, count, **extra):
    return {"id": entry["id"], "name": entry["name"],
      "scope": entry["scope"],
      "purpose": FETCH_PURPOSES.get(entry["scope"]),
      "limit": entry["limit"], "fetched_count": count, **extra}
def fetch_scope(reply_requested, scan_requested, messages, fetched):
    """用途別取得範囲。truncated=上限到達で古い履歴が残りうる。"""
    rl = effective_limit(reply_requested)
    stamps = sorted(str(m["timestamp"]) for m in messages
                    if m.get("timestamp"))
    return {"reply_limit_per_channel": rl,
      "reply_limit_requested": reply_requested,
      "mention_scan_limit_per_channel": effective_limit(scan_requested),
      "mention_scan_limit_requested": scan_requested,
      "purposes": FETCH_PURPOSES,
      "retention_snapshots": SNAPSHOT_RETENTION,
      "oldest_message_at": stamps[0] if stamps else None,
      "newest_message_at": stamps[-1] if stamps else None,
      "truncated_channels": [c["id"] for c in fetched
                             if c.get("truncated_possible")],
      "longterm_scope": f"reply scopeの各channel最新{rl}件以内の候補のみ。"
        "上限到達channelではそれより古い長期候補が未取得のまま残りうる"}

API_BASE = "https://discord.com/api/v10"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.environ.get("RESPONDER_REPO") or os.path.join(HERE, "..", ".."), "responder")
CONFIG_PATH = os.path.join(DATA, "config.json")
DEFAULT_OUT_DIR = os.path.join(DATA, "inbox")

def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        return json.load(fh)

def api_get(token, path):
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        headers={
            "Authorization": f"Bot {token}",
            "User-Agent": "VRC-Responder/0.1 (GitHub Actions)",
        },
        method="GET",
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            delay = exc.headers.get("Retry-After") \
                if exc.headers else None
            try:
                delay = float(delay)
            except (TypeError, ValueError):
                delay = attempt + 1
            time.sleep(min(max(delay, 0.1), 5.0))

def _parallel(fn, items, workers=MAX_WORKERS):
    items = list(items)
    if not items:
        return []
    with ThreadPoolExecutor(
            max_workers=min(workers, len(items))) as pool:
        futures = [pool.submit(fn, item) for item in items]
        out = []
        for fut in futures:
            try:
                out.append((fut.result(), None))
            except Exception as exc:  # noqa: BLE001
                out.append((None, exc))
    return out

def fetch_channel(token, channel_id, limit, before=None):
    path = f"/channels/{channel_id}/messages?limit={limit}"
    if before:
        path += f"&before={before}"
    return api_get(token, path)

def fetch_plan_entry(token, entry):
    # 取得は新しい順: 最新ページ→beforeで旧履歴へ回帰。
    raw_list = fetch_channel(token, entry["id"], entry["limit"])
    # 長期候補は最新100件だけでは連続制限blocked宛先に偏る。
    # reply scopeで上限到達したchannel/threadだけ、beforeで
    # 旧履歴を1ページ追加取得する（mention_scanは増やさない）。
    if entry["scope"] == "reply" and len(raw_list) >= entry["limit"]:
        oldest = min((str(r.get("id")) for r in raw_list
                      if r.get("id")), key=int, default=None)
        if oldest:
            older = fetch_channel(
                token, entry["id"], entry["limit"], before=oldest)
            for raw in older:
                raw["_longterm_history"] = True
            raw_list = raw_list + older
    return raw_list


def _msg_ts(raw):
    try:
        return datetime.fromisoformat(
            str(raw.get("timestamp")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None

def _msg_author_id(raw):
    return str(raw.get("author_id")
               or (raw.get("author") or {}).get("id") or "")

def _participant_candidate(raw, bot_id, excluded, config):
    sys.path.insert(0, HERE)
    import components
    return components.participant_candidate_message(
        raw, bot_id, excluded, config)

def _random_candidate(raw, bot_id, excluded, config):
    """取得側候補判定は選出側と単一正本(components)へ委譲。"""
    sys.path.insert(0, HERE)
    import components
    return components.random_candidate_message(
        raw, bot_id, excluded, config)

def archive_terminal_ids(data_dir, ledger=None, re_replyable=None):
    """failed/posted archiveは台帳欠落でも終端証拠。選出側
    (select_target._ledger_excluded)と除外集合を一致させないと、
    取得側だけ終端対象を候補に数えて帰還が止まり定期・長期が
    飢餓する(2026-12-12実測: failed archive 2件が定期候補扱い)。"""
    out = set()
    for dirname in ("failed", "posted"):
        try:
            names = os.listdir(os.path.join(data_dir, dirname))
        except OSError:
            continue
        for name in names:
            match = re.match(
                r"(?:reply|reaction|transfer)-(\d+)\.json$", name)
            if match and not (re_replyable and re_replyable(
                    ledger, match.group(1))):
                out.add(match.group(1))
    return out

def _dest_id(entry, by_id):
    home = str((entry.get("thread") or {}).get("parent_id")
               or entry["id"])
    return str((by_id.get(home) or {}).get(
        "reply_via_forward_channel_id") or entry["id"])

def _blocked_map(plan, fetched, config, bot_id, now=None,
                 ignore_ids=()):
    # blocked判定も選出側componentsへ単一正本化。
    by_id = {str(c.get("id")): c
             for c in (config or {}).get("channels", [])}
    now = now or datetime.now(timezone.utc)
    messages = []
    for entry in plan:
        raw_list, exc, _c = fetched.get(entry["id"], (None, 1, False))
        if exc is not None:
            continue
        for raw in raw_list or []:
            messages.append({**raw, "channel_id": entry["id"],
                "parent_id": (entry.get("thread") or {}).get("parent_id"),
                "is_thread": bool(entry.get("thread")),
                "author_id": _msg_author_id(raw)})
    sys.path.insert(0, HERE)
    import components
    states = components.consecutive_channel_states(
        {"messages": messages}, config,
        (config or {}).get("limits") or {}, now, bot_id,
        ignore_message_ids=ignore_ids)
    blocked = {cid: bool(st.get("blocked"))
               for cid, st in states.items()}
    for entry in plan:
        if blocked.get(_dest_id(entry, by_id)):
            blocked[entry["id"]] = True
    return by_id, blocked

def _is_target_entry(entry, by_id):
    home = str((entry.get("thread") or {}).get("parent_id")
               or entry["id"])
    return home in by_id

def _refill(cursor, entry, raw_list):
    if not read_cursor or not raw_list: return False
    ids=[str(r.get("id")) for r in raw_list if str(r.get("id") or "").isdigit()]
    return bool(ids and read_cursor.refill_needed(
        cursor, entry["id"], min(ids, key=int)))

def acquisition_state(plan, fetched, config, bot_id, excluded_ids=(),
                      now=None, exhausted_ids=(), ignore_ids=(),
                      cursor=None):
    """帯別に候補有無・blocked候補・未取得履歴残存を機械証拠化。

    snapshot範囲内全滅≠候補ゼロ。exhaustedは、blocked候補も
    未取得履歴も無い場合だけTrue(投稿フォールバック発火条件)。"""
    excluded = {str(x) for x in excluded_ids or ()}
    exhausted = {str(x) for x in exhausted_ids or ()}
    now = now or datetime.now(timezone.utc)
    by_id, blocked = _blocked_map(
        plan, fetched, config, bot_id, now, ignore_ids)
    bands = {"periodic": (now - timedelta(hours=168),
                          now - timedelta(hours=3)),
             "longterm": (None, now - timedelta(hours=168))}
    out = {}
    for band, (lo, hi) in bands.items():
        cand = blocked_cand = history = False
        for entry in plan:
            if entry.get("container") or entry.get("scope") != "reply" \
                    or not _is_target_entry(entry, by_id):
                continue
            raw_list, exc, _c = fetched.get(
                entry["id"], (None, 1, False))
            if exc is not None or raw_list is None:
                history = True  # 取得失敗は尽くした証拠にならない
                continue
            is_blocked = bool(blocked.get(_dest_id(entry, by_id)))
            for raw in raw_list:
                ts = _msg_ts(raw)
                if ts is None or ts > hi or (lo and ts < lo):
                    continue
                if _random_candidate(raw, bot_id, excluded, config):
                    if is_blocked:
                        blocked_cand = True
                    else:
                        cand = True
            if _refill(cursor, entry, raw_list):
                history = True
            if is_blocked or entry["id"] in exhausted or (
                    read_cursor and read_cursor.is_exhausted(
                        cursor, entry["id"])
                    and not _refill(cursor, entry, raw_list)):
                continue
            stamps = [ts for raw in raw_list
                      if (ts := _msg_ts(raw)) is not None]
            # 上限未到達=履歴終端。定期は最古が168h超なら帯を覆済み。
            if len(raw_list) >= entry["limit"] and stamps and (
                    band == "longterm" or min(stamps) >= lo):
                history = True
        out[band] = {"candidate": cand,
                     "blocked_candidate": blocked_cand,
                     "history_remaining": history,
                     "exhausted": not (cand or blocked_cand or history)}
    return out

def _append_older(fetched, entry, older):
    for raw in older:
        raw["_longterm_history"] = True
    raw_list, _exc, is_cached = fetched[entry["id"]]
    fetched[entry["id"]] = (list(raw_list) + older, None, is_cached)

def acquisition_return_pages(token, plan, fetched, config, bot_id,
                             excluded_ids=(), max_rounds=3, now=None,
                             ignore_ids=(), cursor=None):
    """台帳照合で全脱落したら取得へ帰還しbeforeで探す（1.4）。

    長期帯だけ残っても直近・定期は全脱落のため、168h以内の
    候補で判定する。全脱落時も最大3巡・上限到達channelだけ。"""
    excluded = {str(x) for x in excluded_ids or ()}
    errors, exhausted = [], set()
    now = now or datetime.now(timezone.utc)
    by_id, blocked = _blocked_map(plan, fetched, config, bot_id, now,
                                  ignore_ids)
    def in_band(raw):
        # 直近だけでは定期は全脱落。定期帯3〜168hで帰還を判定する。
        ts = _msg_ts(raw)
        return ts is not None and now - timedelta(hours=168) <= ts \
            <= now - timedelta(hours=3)
    for round_no in range(max(0, int(max_rounds))):
        if any(
                entry.get("scope") == "reply"
                and _is_target_entry(entry, by_id)
                and not entry.get("container")
                and not blocked.get(_dest_id(entry, by_id))
                and fetched.get(entry["id"], (None, 1, False))[1] is None
                and any(in_band(raw) and _random_candidate(
                    raw, bot_id, excluded, config)
                    for raw in fetched[entry["id"]][0] or [])
                for entry in plan):
            return errors, round_no, exhausted
        jobs = []
        for entry in plan:
            raw_list, exc, _cached = fetched.get(
                entry["id"], (None, 1, False))
            if (entry.get("container")
                    or entry.get("scope") != "reply"
                    or not _is_target_entry(entry, by_id)
                    or blocked.get(_dest_id(entry, by_id))
                    or exc is not None or not raw_list
                    or (entry["id"] in exhausted
                        and not _refill(cursor, entry, raw_list))
                    or (read_cursor and read_cursor.is_exhausted(
                        cursor, entry["id"])
                        and not _refill(cursor, entry, raw_list))
                    or (len(raw_list) < entry["limit"]
                        and not _refill(cursor, entry, raw_list))):
                continue
            stamps = [ts for raw in raw_list
                      if (ts := _msg_ts(raw)) is not None]
            before = min((str(raw.get("id")) for raw in raw_list
                          if raw.get("id")), key=int, default=None)
            # 最古が168h超ならbeforeは長期帯だけ。定期供給に効かない。
            if before and stamps and (min(stamps) >= now - timedelta(hours=168)
                    or _refill(cursor, entry, raw_list)):
                jobs.append((entry, before))
        if not jobs:
            return errors, round_no, exhausted
        results = _parallel(
            lambda job: fetch_channel(
                token, job[0]["id"], job[0]["limit"],
                before=job[1]), jobs)
        for (entry, _before), (older, exc) in zip(jobs, results):
            if exc is not None:
                errors.append({"channel_id": entry["id"],
                               "scope": "reply", "error": str(exc)})
                exhausted.add(entry["id"])
                continue
            older = older or []
            if len(older) < entry["limit"]:
                exhausted.add(entry["id"])
            _append_older(fetched, entry, older)
    return errors, max(0, int(max_rounds)), exhausted

def add_longterm_boundary_pages(token, plan, fetched, config,
                                bot_id, now, excluded_ids=(),
                                max_rounds=3, ignore_ids=(),
                                cursor=None):
    """未blocked宛先で長期候補が無ければbefore深掘りを継続する。

    1巡=対象channel並列1ページ、最大3巡でsnapshot間隔を守る。
    ページが上限未満なら履歴終端としてexhaustedに記録する。"""
    excluded = {str(x) for x in excluded_ids or ()}
    boundary = now - timedelta(hours=168)
    by_id, blocked = _blocked_map(plan, fetched, config, bot_id, now,
                                  ignore_ids)
    errors, exhausted = [], set()
    for _round in range(max(0, int(max_rounds))):
        jobs = []
        for entry in plan:
            if entry.get("container") or entry.get("scope") != "reply":
                continue
            raw_list, exc, _cached = fetched.get(
                entry["id"], (None, 1, False))
            if exc is not None or not raw_list \
                    or (len(raw_list) < entry["limit"]
                        and not _refill(cursor, entry, raw_list)) \
                    or (entry["id"] in exhausted
                        and not _refill(cursor, entry, raw_list)) \
                    or (read_cursor and read_cursor.is_exhausted(
                        cursor, entry["id"])
                        and not _refill(cursor, entry, raw_list)):
                continue
            if blocked.get(_dest_id(entry, by_id)):
                continue
            if any((_msg_ts(raw) or now) <= boundary
                   and _random_candidate(raw, bot_id, excluded, config)
                   for raw in raw_list):
                continue
            stamps = [ts for raw in raw_list
                      if (ts := _msg_ts(raw)) is not None]
            if not stamps:
                continue
            if _refill(cursor, entry, raw_list):
                before = str(min((str(raw.get("id")) for raw in raw_list
                                  if raw.get("id")), key=int))
            elif min(stamps) > boundary:
                before = str(int((boundary.timestamp() * 1000
                                  - 1420070400000)) << 22)
            else:
                before = str(min(
                    (str(raw.get("id")) for raw in raw_list
                     if raw.get("id")), key=int))
            jobs.append((entry, before))
        if not jobs:
            break
        results = _parallel(
            lambda job: fetch_channel(
                token, job[0]["id"], job[0]["limit"], before=job[1]),
            jobs)
        for (entry, _before), (older, exc) in zip(jobs, results):
            if exc is not None:
                errors.append({"channel_id": entry["id"],
                               "scope": "reply", "error": str(exc)})
                exhausted.add(entry["id"])
                continue
            older = older or []
            if len(older) < entry["limit"]:
                exhausted.add(entry["id"])
            _append_older(fetched, entry, older)
    return errors, exhausted

def fetch_guild_id(token, channel_id):
    channel = api_get(token, f"/channels/{channel_id}")
    guild_id = channel.get("guild_id")
    return str(guild_id) if guild_id else None

def fetch_guild_roles(token, guild_id):
    roles = api_get(token, f"/guilds/{guild_id}/roles")
    return [
        {"id": str(r.get("id")), "name": r.get("name", "")}
        for r in roles or []
    ]

def fetch_guild_emojis(token, guild_id):
    emojis = api_get(token, f"/guilds/{guild_id}/emojis")
    return [_compact({"id": str(e.get("id")),
                      "name": e.get("name", ""),
                      "animated": bool(e.get("animated"))})
            for e in emojis or []
            if e.get("id") and e.get("name")]

def fetch_guild_channels(token, guild_id):
    channels = api_get(token, f"/guilds/{guild_id}/channels")
    return [
        {
            "id": str(c.get("id")),
            "name": c.get("name", ""),
            "type": c.get("type"),
            "position": c.get("position") or 0,
            "last_message_id": (str(c["last_message_id"])
                                if c.get("last_message_id") else None),
        }
        for c in channels or []
    ]

def fetch_active_threads(token, guild_id):
    data = api_get(token, f"/guilds/{guild_id}/threads/active")
    return (data or {}).get("threads", []) or []

def fetch_archived_public_threads(token, channel_id, limit=25,
                                  pages=1):
    threads, before = [], None
    for _ in range(max(1, pages)):
        path = (f"/channels/{channel_id}/threads/archived/public"
                f"?limit={limit}")
        if before:
            path += "&before=" + urllib.parse.quote(before)
        data = api_get(token, path) or {}
        batch = data.get("threads", []) or []
        threads.extend(batch)
        if not data.get("has_more") or not batch:
            break
        before = ((batch[-1].get("thread_metadata") or {})
                  .get("archive_timestamp"))
        if not before:
            break
    return threads

def fetch_member_roles(token, guild_id, user_id):
    member = api_get(token, f"/guilds/{guild_id}/members/{user_id}")
    return [str(r) for r in (member.get("roles") or [])]

def fetch_guild_member(token, guild_id, user_id):
    return api_get(token, f"/guilds/{guild_id}/members/{user_id}")

def fetch_guild_members(token, guild_id):
    """サーバメンバ一覧正本: 船員profile全員照合用。
    username/bot/nick/roles/joined_atだけ保持しsnapshotへ入れる。
    gateway snapshotが空でもfallback snapshotで照合できる。"""
    members, after = {}, None
    while True:
        path = f"/guilds/{guild_id}/members?limit=1000"
        if after:
            path += f"&after={after}"
        batch = api_get(token, path) or []
        for raw in batch:
            user = raw.get("user") or {}
            uid = str(user.get("id") or "")
            if not uid:
                continue
            info = {"roles": [str(r) for r in raw.get("roles") or []]}
            for key, val in (("username", user.get("username")),
                             ("global_name", user.get("global_name")),
                             ("nick", raw.get("nick")),
                             ("bot", user.get("bot")),
                             ("joined_at", raw.get("joined_at"))):
                if val is not None:
                    info[key] = val
            members[uid] = info
        if len(batch) < 1000:
            return members
        after = str((batch[-1].get("user") or {}).get("id") or "")
        if not after:
            return members

def fetch_single_message(token, channel_id, message_id):
    return api_get(
        token, f"/channels/{channel_id}/messages/{message_id}")

def _compact(obj):
    return {k: v for k, v in obj.items()
            if v or k in ("content", "id", "timestamp")
            or k == "author_roles" and v is None}

def content_metadata(raw):
    raw = raw if isinstance(raw, dict) else {}
    return _compact({
        "attachment_count": len(raw.get("attachments") or []),
        "embed_count": len(raw.get("embeds") or []),
        "sticker_count": len(raw.get("sticker_items") or []),
        "has_poll": bool(raw.get("poll")),
        "component_count": len(raw.get("components") or []),
    })

def attachment_details(raw):
    raw = raw if isinstance(raw, dict) else {}
    out = []
    for att in raw.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        out.append(_compact({
            "url": att.get("url") or "",
            "content_type": att.get("content_type") or "",
            "filename": att.get("filename") or "",
        }))
    return out

def _bounded_text(value, limit=1000):
    text = str(value or "")
    return text[:limit]

def embed_details(raw):
    raw = raw if isinstance(raw, dict) else {}
    out = []
    for embed in (raw.get("embeds") or [])[:10]:
        if not isinstance(embed, dict):
            continue
        author = embed.get("author") or {}
        footer = embed.get("footer") or {}
        fields = []
        for field in (embed.get("fields") or [])[:25]:
            if not isinstance(field, dict):
                continue
            fields.append(_compact({
                "name": _bounded_text(field.get("name"), 256),
                "value": _bounded_text(field.get("value"), 1024),
                "inline": bool(field.get("inline")),
            }))
        out.append(_compact({
            "title": _bounded_text(embed.get("title"), 256),
            "description": _bounded_text(
                embed.get("description"), 4096),
            "url": _bounded_text(embed.get("url"), 1024),
            "color": embed.get("color"),
            "timestamp": embed.get("timestamp") or "",
            "author": _compact({
                "name": _bounded_text(author.get("name"), 256),
                "url": _bounded_text(author.get("url"), 1024)}),
            "footer": _compact({
                "text": _bounded_text(footer.get("text"), 2048)}),
            "fields": fields,
        }))
    return out

def normalise_reference(raw_ref):
    if not isinstance(raw_ref, dict):
        return None
    author = raw_ref.get("author", {}) or {}
    return _compact({
        "id": str(raw_ref.get("id")),
        "channel_id": str(raw_ref.get("channel_id")),
        "author_id": str(author.get("id", "")),
        "author_name": author.get("username", ""),
        "author_bot": bool(author.get("bot", False)),
        "webhook_id": (
            str(raw_ref["webhook_id"]) if raw_ref.get("webhook_id")
            else None
        ),
        "content": raw_ref.get("content", "") or "",
        **content_metadata(raw_ref),
        "embeds": embed_details(raw_ref),
        "attachments": attachment_details(raw_ref),
        "message_type": raw_ref.get("type"),
        "message_flags": raw_ref.get("flags") or 0,
        "timestamp": raw_ref.get("timestamp", ""),
    })

def reply_flags(ref, bot_id, notes_ref, news_webhook_channel_ids=None):
    flags = {
        "reply_to_bot": False,
        "reply_to_note": False,
        "reply_to_webhook": False,
        "reply_to_news_webhook": False,
        "referenced_webhook_id": None,
    }
    if not isinstance(ref, dict):
        return flags
    webhook_id = str(ref["webhook_id"]) if ref.get("webhook_id") else None
    flags["reply_to_bot"] = str(ref.get("author_id") or "") == str(bot_id)
    flags["reply_to_note"] = bool(
        notes_ref
        and str(ref.get("channel_id") or "")
        == str(notes_ref["channel_id"])
        and webhook_id
        and webhook_id == str(notes_ref["webhook_id"])
    )
    flags["reply_to_webhook"] = bool(webhook_id)
    flags["referenced_webhook_id"] = webhook_id
    news_ids = {str(x) for x in (news_webhook_channel_ids or [])}
    flags["reply_to_news_webhook"] = bool(
        webhook_id
        and not flags["reply_to_note"]
        and str(ref.get("channel_id") or "") in news_ids
    )
    return flags

def normalise(raw, bot_id, notes_ref=None, response_cfg=None,
              required_role_id=None, ml_crew_role_id=None):
    author = raw.get("author", {})
    mentions = raw.get("mentions", []) or []
    content = raw.get("content", "") or ""
    mentions_bot = any(str(u.get("id")) == str(bot_id) for u in mentions) or (
        f"<@{bot_id}>" in content
    )
    ref = raw.get("message_reference") or {}
    member = raw.get("member") or {}
    ref_norm = normalise_reference(raw.get("referenced_message"))
    response_cfg = response_cfg or {}
    flags = reply_flags(
        ref_norm, bot_id, notes_ref,
        response_cfg.get("news_webhook_channel_ids"))
    mention_ids = {str(u.get("id")) for u in mentions}
    reply_ping = bool(
        ref_norm and str(ref_norm.get("author_id") or "") in mention_ids)
    return _compact({
        "id": str(raw.get("id")),
        "channel_id": str(raw.get("channel_id")),
        "author_id": str(author.get("id", "")),
        "author_name": author.get("username", ""),
        "author_bot": bool(author.get("bot", False)),
        "webhook_id": (
            str(raw["webhook_id"]) if raw.get("webhook_id") else None
        ),
        "author_has_required_role": (
            str(required_role_id) in
            {str(r) for r in (member.get("roles") or [])}
            if raw.get("member") is not None
            and required_role_id else None),
        "author_has_ml_crew_role": (
            str(ml_crew_role_id) in
            {str(r) for r in (member.get("roles") or [])}
            if raw.get("member") is not None
            and ml_crew_role_id else None),
        "author_roles": (
            None if raw.get("member") is None else []),
        "content": content,
        **content_metadata(raw),
        "embeds": embed_details(raw),
        "attachments": attachment_details(raw),
        "message_type": raw.get("type"),
        "message_flags": raw.get("flags") or 0,
        "timestamp": raw.get("timestamp", ""),
        "mentions_bot": mentions_bot,
        "referenced_message_id": (
            str(ref["message_id"]) if ref.get("message_id") else None
        ),
        "referenced_message": ref_norm,
        "reply_to_bot": flags["reply_to_bot"],
        "reply_to_note": flags["reply_to_note"],
        "reply_to_webhook": flags["reply_to_webhook"],
        "reply_to_news_webhook": flags["reply_to_news_webhook"],
        "referenced_webhook_id": flags["referenced_webhook_id"],
        "reply_ping": reply_ping,
    })

def stage_mention_scan(messages):
    for msg in messages:
        # voice-log embedsはVC挨拶fallbackの唯一の入力。剥離すると
        # voice_join_eventsが常に空になるため保持する。
        if msg.get("channel_name") == "voice-log":
            continue
        if msg.get("scope") == "mention_scan" and not any(
                msg.get(k) for k in (
                    "mentions_bot", "reply_to_bot", "reply_to_note",
                    "reply_to_webhook", "reply_to_news_webhook")):
            for k in ("embeds", "attachments",
                      "referenced_message"):
                msg.pop(k, None)
    return messages

_prior_cache={}
def _prior_snapshot(output_dir):
    if output_dir in _prior_cache: return _prior_cache[output_dir]
    try:
        names = sorted(n for n in os.listdir(output_dir)
                       if n.startswith("snapshot-")
                       and n.endswith(".json"))
        with open(os.path.join(output_dir, names[-1]),
                  encoding="utf-8") as fh:
            data=json.load(fh); _prior_cache[output_dir]=data; return data
    except (OSError, ValueError, IndexError):
        return {}

def prior_reference_cache(output_dir):
    """前回snapshotの参照本体を再利用し、個別取得を新規分だけに絞る。"""
    cache = {}
    prior = _prior_snapshot(output_dir).get("messages") or []
    for msg in prior:
        # 前回snapshot本体にある参照先は個別取得しない。
        if msg.get("id") and msg.get("channel_id"):
            cache[(str(msg["channel_id"]), str(msg["id"]))] = {
                k: msg[k] for k in (
                    "id", "channel_id", "author_id", "author_name",
                    "author_bot", "webhook_id", "content",
                    "attachment_count", "embed_count",
                    "sticker_count", "has_poll", "component_count",
                    "embeds", "attachments", "message_type",
                    "message_flags", "timestamp") if k in msg}
    for msg in prior:
        ref_id = msg.get("referenced_message_id")
        ref = msg.get("referenced_message")
        if ref_id and "referenced_message" in msg:
            # None=削除等で取得不能の確定結果。再取得を毎回繰り返さない。
            cache[(str(msg.get("channel_id")), str(ref_id))] = ref
    return cache

def prior_channel_cache(output_dir):
    """未変更channel判定用: 前回snapshotをchannel別に機械索引化。"""
    prior = _prior_snapshot(output_dir)
    limits = {str(c.get("id")): c.get("limit")
              for c in prior.get("fetched_channels") or []}
    cache = {}
    for msg in prior.get("messages") or []:
        cid = str(msg.get("channel_id") or "")
        if cid and msg.get("id"):
            cache.setdefault(cid, []).append(msg)
    return {cid: {"messages": msgs,
                  "newest_id": str(max(msgs, key=lambda m: int(m["id"]))["id"]),
                  "limit": limits.get(cid)}
            for cid, msgs in cache.items()}

def merge_prior_history(fetched, channel_cache, plan, cap=1400):
    """fresh取得channelへ前回snapshotの深掘り済み旧履歴をmergeする。

    channel更新でcache再利用が外れるたび深掘り履歴が捨てられ、
    掘削深度が毎回リセットして長期候補が消える(2026-12-13実測:
    VC 1400件/最古11-07→800件/最古12-03へ後退し長期全滅)。
    fresh最古より古い分だけを上限付きで引き継ぎ、深度を単調化する。
    """
    for entry in plan:
        if entry.get("container") or entry.get("scope") != "reply":
            continue
        cid = entry["id"]
        raw_list, exc, is_cached = fetched.get(cid, (None, 1, False))
        prior = (channel_cache.get(cid) or {}).get("messages") or []
        if exc is not None or is_cached or not raw_list or not prior:
            continue
        fresh_ids = {str(r.get("id")) for r in raw_list if r.get("id")}
        if not fresh_ids:
            continue
        oldest = min(int(i) for i in fresh_ids)
        older = [dict(m, _cached_normalized=True) for m in prior
                 if m.get("id") and int(m["id"]) < oldest
                 and str(m["id"]) not in fresh_ids]
        older.sort(key=lambda m: int(m["id"]), reverse=True)
        room = max(0, cap - len(raw_list))
        if older and room:
            fetched[cid] = (list(raw_list) + older[:room], None, False)
    return fetched

def channel_index(snapshot):
    """sidecar: channel別newest_id+件数だけの軽量索引（本体0.4%規模）。"""
    idx = {}
    for m in snapshot.get("messages") or []:
        cid = str(m.get("channel_id") or "")
        if not cid or not m.get("id"):
            continue
        e = idx.setdefault(cid, {"newest_id": "0", "count": 0})
        e["count"] += 1
        if int(m["id"]) > int(e["newest_id"]):
            e["newest_id"] = str(m["id"])
    return {"fetched_at": snapshot.get("fetched_at"),
            "message_count": len(snapshot.get("messages") or []),
            "channels": idx}
def snapshot_delta(prior, snapshot):
    """base+delta: 追加/変更messageと削除idだけ。本体再送を止める土台。"""
    old = {str(m["id"]): m for m in (prior or {}).get("messages") or []
           if m.get("id")}
    new = {str(m["id"]): m for m in snapshot.get("messages") or []
           if m.get("id")}
    changed = [m for mid, m in new.items()
               if old.get(mid) != m]
    return {"fetched_at": snapshot.get("fetched_at"),
            "base_fetched_at": (prior or {}).get("fetched_at"),
            "added_or_changed": changed,
            "removed_ids": sorted(set(old) - set(new)),
            "message_count": len(new)}
def archived_discovery_due(prior, now):
    """archived再探索は30分毎。欠落時は初回として実施。"""
    stamp = (prior or {}).get("archived_discovered_at")
    try:
        at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return True
    return (now - at).total_seconds() >= 1800

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--output-dir", default=DEFAULT_OUT_DIR)
    parser.add_argument("--suffix", default="")
    args = parser.parse_args()

    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip().strip("\"'").strip()
    token = token[4:].strip() if token[:4].lower() == "bot " else token.strip("\"'").strip()
    token = token[4:].strip() if token[:4].lower() == "bot " else token
    if not token:
        print("DISCORD_BOT_TOKEN is not set", file=sys.stderr)
        return 1

    config = load_config()
    bot_id = str(config["bot_application_id"])
    notes_cfg = config.get("notes") or {}
    notes_ref = None
    if notes_cfg.get("channel_id") and notes_cfg.get("webhook_id"):
        notes_ref = {"channel_id": str(notes_cfg["channel_id"]),
                     "webhook_id": str(notes_cfg["webhook_id"])}
    response_cfg = config.get("response_module") or {}
    limit_requested = (args.limit
                       or config["limits"]["fetch_limit_per_channel"])
    limit = effective_limit(limit_requested)

    errors = []
    guild_id = None
    guild_roles = []
    guild_channels = []
    guild_emojis = []
    guild_members = {}
    if config["channels"]:
        try:
            guild_id = fetch_guild_id(token, str(config["channels"][0]["id"]))
        except Exception as exc:  # noqa: BLE001
            errors_note = f"guild lookup failed: {exc}"
            print(f"WARNING: {errors_note}", file=sys.stderr)
            errors.append({"channel_id": None, "error": errors_note})
        if guild_id:
            try:
                guild_roles = fetch_guild_roles(token, guild_id)
            except Exception as exc:  # noqa: BLE001
                errors_note = f"guild roles fetch failed: {exc}"
                print(f"WARNING: {errors_note}", file=sys.stderr)
                errors.append({"channel_id": None, "error": errors_note})
            try:
                guild_channels = fetch_guild_channels(token, guild_id)
            except Exception as exc:  # noqa: BLE001
                errors_note = f"guild channels fetch failed: {exc}"
                print(f"WARNING: {errors_note}", file=sys.stderr)
                errors.append({"channel_id": None, "error": errors_note})
            try:
                guild_members = fetch_guild_members(token, guild_id)
            except Exception as exc:  # noqa: BLE001
                errors_note = f"guild members fetch failed: {exc}"
                print(f"WARNING: {errors_note}", file=sys.stderr)
                errors.append({"channel_id": None, "error": errors_note})
            try:
                guild_emojis = fetch_guild_emojis(token, guild_id)
            except Exception as exc:  # noqa: BLE001
                errors_note = f"guild emojis fetch failed: {exc}"
                print(f"WARNING: {errors_note}", file=sys.stderr)
                errors.append({"channel_id": None, "error": errors_note})

    scan_cfg = config.get("mention_scan") or {}
    scan_limit_requested = args.limit or int(
        scan_cfg.get("limit_per_channel", 50))
    scan_limit = effective_limit(scan_limit_requested)
    scan_types = {int(t) for t in scan_cfg.get(
        "channel_types", [0, 2, 5, 13])}
    target_ids = {str(c["id"]) for c in config["channels"]}
    guild_last = {c["id"]: c.get("last_message_id")
                  for c in guild_channels}
    plan = [
        {"id": str(c["id"]), "name": c.get("name", ""),
         "scope": "reply", "limit": limit,
         "last_message_id": guild_last.get(str(c["id"]))}
        for c in config["channels"]
    ]
    mention_scan_channels = []
    for gc in sorted(guild_channels,
                     key=lambda c: (c["position"], c["id"])):
        if gc["id"] in target_ids or gc["type"] not in scan_types:
            continue
        entry = {"id": gc["id"], "name": gc["name"],
                 "type": gc["type"], "scope": "mention_scan",
                 "limit": scan_limit,
                 "last_message_id": gc.get("last_message_id")}
        mention_scan_channels.append(
            {"id": gc["id"], "name": gc["name"], "type": gc["type"]})
        plan.append(entry)

    CONTAINER_TYPES = {15, 16}
    THREAD_PARENT_TYPES = {0, 5, 15, 16}
    MAX_THREADS = 200
    guild_type = {c["id"]: c["type"] for c in guild_channels}
    guild_name = {c["id"]: c["name"] for c in guild_channels}
    for entry in plan:
        if guild_type.get(entry["id"]) in CONTAINER_TYPES:
            entry["container"] = True
    threads_index = []
    prior_snap = _prior_snapshot(args.output_dir)
    discovery_due = archived_discovery_due(prior_snap, datetime.now(timezone.utc))
    if guild_id and guild_channels:
        discovered = {}

        def note_thread(raw_thread, archived):
            tid = str(raw_thread.get("id"))
            if tid in discovered:
                discovered[tid]["archived"] = archived
                if not archived:
                    discovered[tid]["last_message_id"] = (
                        str(raw_thread["last_message_id"])
                        if raw_thread.get("last_message_id") else None)
                return
            parent_id = str(raw_thread.get("parent_id"))
            discovered[tid] = {
                "id": tid,
                "name": raw_thread.get("name", ""),
                "parent_id": parent_id,
                "parent_name": guild_name.get(parent_id, ""),
                "archived": archived,
                "last_message_id": (
                    str(raw_thread["last_message_id"])
                    if raw_thread.get("last_message_id") else None),
            }

        prior_threads = prior_snap.get("threads") or []
        for th in prior_threads:
            if th.get("archived"):
                note_thread(th, True)
        active_ids = set()
        try:
            for th in fetch_active_threads(token, guild_id):
                active_ids.add(str(th.get("id")))
                note_thread(th, False)
            # active→archived遷移を新規archivedとして機械発見。
            for th in prior_threads:
                if not th.get("archived") and str(th.get("id")) not in active_ids:
                    note_thread(th, True)
        except Exception as exc:  # noqa: BLE001
            errors.append({"channel_id": None, "scope": "mention_scan",
                           "error": f"active threads fetch failed: "
                                    f"{exc}"})
            print(f"WARNING: active threads fetch failed: {exc}",
                  file=sys.stderr)
        # 長期候補が連続blocked宛先へ集中しないよう、対象forum
        # だけarchivedを深く取る。取得は並列、結果はguild順。
        # 非対象archivedは前回snapshot再利用。新規発言でactive化し
        # active取得へ出るため、全parent再探索はsnapshot律速になる。
        parents = [gc for gc in guild_channels
                   if discovery_due and gc["id"] in target_ids
                   and gc["type"] in THREAD_PARENT_TYPES]
        for gc, (archived, exc) in zip(parents, _parallel(
                lambda gc: fetch_archived_public_threads(
                    token, gc["id"],
                    limit=100 if gc["id"] in target_ids else 25,
                    pages=2 if gc["id"] in target_ids else 1),
                parents, workers=4)):
            if exc is not None:
                if gc["id"] in target_ids or \
                        gc["type"] in CONTAINER_TYPES:
                    errors.append({
                        "channel_id": gc["id"],
                        "scope": "reply" if gc["id"] in target_ids
                                 else "mention_scan",
                        "error": f"archived threads fetch failed: "
                                 f"{exc}"})
                continue
            for th in archived:
                note_thread(th, True)
        # reply対象threadをmention_scanより先に残す。
        threads_sorted = sorted(
            discovered.values(),
            key=lambda t: (t["parent_id"] in target_ids,
                           int(t["id"])), reverse=True)
        # archived reply threadは長期候補の別宛先になるため先に残す。
        reply_threads = sorted(
            (t for t in threads_sorted
             if t["parent_id"] in target_ids),
            key=lambda t: (bool(t.get("archived")), int(t["id"])),
            reverse=True)[:60]
        other_threads = [t for t in threads_sorted
                         if t["parent_id"] not in target_ids]
        selected = (reply_threads + other_threads)[:MAX_THREADS]
        for th in selected:
            scope = "reply" if th["parent_id"] in target_ids \
                else "mention_scan"
            th["scope"] = scope
            threads_index.append(th)
            plan.append({
                "id": th["id"], "name": th["name"], "scope": scope,
                # archived reply threadは長期候補確認用に25件。
                "limit": (25 if scope == "reply"
                          and th.get("archived") else
                          limit if scope == "reply"
                          else scan_limit),
                "thread": th,
                "last_message_id": th.get("last_message_id"),
            })

    messages = []
    fetched_channels = []
    seen_message_ids = set()
    fetch_plan = list({entry["id"]: entry for entry in plan
                       if not entry.get("container")}.values())
    # last_message_id不変のchannelは前回snapshotを再利用し、
    # 全channel取得によるsnapshot間隔の律速を機械的に外す。
    channel_cache = prior_channel_cache(args.output_dir)
    _cursor = (read_cursor.load(os.path.dirname(DATA), prior_snap)
               if read_cursor else None)
    cached, to_fetch = {}, []
    for entry in fetch_plan:
        prior = channel_cache.get(entry["id"])
        # embeds剥離済みvoice-log cacheを再利用するとVC fallbackが
        # 復活しないため、欠落時は必ず再取得する。
        _vl_stripped = entry.get("name") == "voice-log" and prior and any(
            m.get("embed_count") and not m.get("embeds")
            for m in prior["messages"])
        if (prior and not _vl_stripped and ((entry.get("thread") or {}).get("archived")
                or (entry.get("last_message_id")
                and prior["newest_id"] == entry["last_message_id"]))
                and (prior["limit"] is None
                     or prior["limit"] >= entry["limit"]
                     or len(prior["messages"]) < entry["limit"])):
            cached[entry["id"]] = prior["messages"]
        else:
            to_fetch.append(entry)
    fetched = {cid: (msgs, None, True)
               for cid, msgs in cached.items()}
    fetched.update(dict(zip(
        (entry["id"] for entry in to_fetch),
        ((raw, exc, False) for raw, exc in _parallel(
            lambda entry: fetch_plan_entry(token, entry), to_fetch)))))
    merge_prior_history(fetched, channel_cache, plan)
    # 台帳照合1.1-1.3の除外集合を正本から機械取得し、全脱落
    # なら取得へ帰還してbeforeで探す（1.4、最大3巡）。
    try:
        with open(os.path.join(DATA, "state", "ledger.json"),
                  encoding="utf-8") as fh:
            _ledger = json.load(fh)
        sys.path.insert(0, HERE)
        import third_structure
        _excluded = third_structure.ledger_excluded_ids_b2(_ledger)
        _excluded |= archive_terminal_ids(
            DATA, _ledger, third_structure.re_replyable)
        # snapshot内るる返信は実投稿証拠。台帳欠落分も帰還判定で
        # 候補に数えない(再返信可タグは許可)。
        for _raw_list, _exc, _cached in fetched.values():
            for _raw in _raw_list or []:
                if _msg_author_id(_raw) != str(bot_id):
                    continue
                _ref = str(_raw.get("referenced_message_id") or
                           (_raw.get("message_reference") or {})
                           .get("message_id") or "")
                if _ref and not third_structure.re_replyable(
                        _ledger, _ref):
                    _excluded.add(_ref)
    except Exception:  # noqa: BLE001
        _excluded, _ledger = [], {}
    try:
        sys.path.insert(0, HERE)
        import cap_accounting
        _ignore = cap_accounting.consecutive_exempt_bot_message_ids(
            _ledger)
    except Exception:  # noqa: BLE001
        _ignore = ()
    _now = datetime.now(timezone.utc)
    _return_errors, _return_rounds, _exh1 = acquisition_return_pages(
        token, plan, fetched, config, bot_id, _excluded, now=_now,
        ignore_ids=_ignore, cursor=_cursor)
    errors.extend(_return_errors)
    _lt_errors, _exh2 = add_longterm_boundary_pages(
        token, plan, fetched, config, bot_id, _now, _excluded,
        ignore_ids=_ignore, cursor=_cursor)
    errors.extend(_lt_errors)
    _acquisition = acquisition_state(
        plan, fetched, config, bot_id, _excluded, now=_now,
        exhausted_ids=_exh1 | _exh2, ignore_ids=_ignore,
        cursor=_cursor)
    if read_cursor:
        _cursor = read_cursor.update(
            _cursor, plan, fetched, _exh1 | _exh2,
            now=_now.isoformat())
        try:
            read_cursor.save(os.path.dirname(DATA), _cursor)
        except OSError as exc:
            errors.append({"channel_id": None,
                           "error": f"read_cursor save failed: {exc}"})
    _acquisition["return_rounds"] = _return_rounds
    # 高速回帰現在・履歴: 最新snapshot回収→無ければbefore。
    # exhausted(定期・長期とも)が投稿fallbackの唯一の発火証拠。
    _acquisition["regression"] = {
        "module": "高速回帰現在・履歴",
        "order": ["snapshot_latest", "before"],
        "exhausted": all(
            (_acquisition.get(b) or {}).get("exhausted") is True
            for b in ("periodic", "longterm"))}
    for entry in plan:
        cid = entry["id"]
        if entry.get("container"):
            fetched_channels.append(
                fetched_channel(entry, 0, container=True))
            continue
        raw_list, exc, is_cached = fetched[cid]
        if exc is not None:
            detail = (f"HTTP {exc.code}"
                      if isinstance(exc, urllib.error.HTTPError)
                      else str(exc))
            errors.append({"channel_id": cid, "scope": entry["scope"],
                           "error": detail})
            print(f"WARNING: fetch {cid} ({entry['scope']}) failed: "
                  f"{detail}", file=sys.stderr)
            continue
        # truncated_possible: 「長期候補なし」判定に使わない印
        fetched_channels.append(fetched_channel(
            entry, len(raw_list),
            truncated_possible=len(raw_list) >= entry["limit"],
            cached=is_cached))
        thread = entry.get("thread")
        for raw in raw_list:
            if str(raw.get("id")) in seen_message_ids:
                continue
            seen_message_ids.add(str(raw.get("id")))
            msg = dict(raw) if (is_cached
                                or raw.get("_cached_normalized")) \
                and "author" not in raw \
                else normalise(
                raw, bot_id, notes_ref, response_cfg,
                (config.get("required_role") or {}).get("id"),
                (config.get("ml_crew_role") or {}).get("id"))
            msg.pop("_cached_normalized", None)
            msg["channel_id"] = cid  # trust the plan over the payload
            msg["channel_name"] = entry["name"]
            msg["scope"] = entry["scope"]
            if raw.get("_longterm_history"):
                msg["longterm_history"] = True
                # 旧履歴は候補判定用。重いembed/引用本体はsnapshotへ入れない。
                msg.pop("embeds", None)
                msg.pop("referenced_message", None)
            if thread:
                msg["is_thread"] = True
                msg["parent_id"] = thread["parent_id"]
                msg["parent_name"] = thread["parent_name"]
            messages.append(msg)

    fetched_ids = {c["id"] for c in fetched_channels
                   if not c.get("container")}
    target_plan_ids = {e["id"] for e in plan
                       if e.get("scope") == "reply"
                       and not e.get("container")}
    if target_plan_ids and not (target_plan_ids & fetched_ids):
        print("all target channel fetches failed", file=sys.stderr)
        return 1

    member_fallback_count = 0
    if guild_id:
        missing = {
            m["author_id"] for m in messages
            if m.get("author_roles") is None
            and "author_roles" in m}
        req_id = str((config.get("required_role")
                      or {}).get("id") or "")
        ml_id = str((config.get("ml_crew_role")
                     or {}).get("id") or "")
        missing = sorted(missing)
        member_fallback_count = len(missing)
        roles_by_user = {}
        for user_id, (roles, exc) in zip(missing, _parallel(
                lambda uid: fetch_member_roles(
                    token, guild_id, uid), missing)):
            if exc is not None:
                print(f"WARNING: member fetch {user_id} failed: {exc}",
                      file=sys.stderr)
                roles = []
            roles_by_user[user_id] = roles
        for msg in messages:
            if msg.get("author_roles") is None and \
                    "author_roles" in msg:
                roles = roles_by_user.get(msg["author_id"], [])
                if req_id and req_id in roles:
                    msg["author_has_required_role"] = True
                if ml_id and ml_id in roles:
                    msg["author_has_ml_crew_role"] = True
                del msg["author_roles"]
    for msg in messages:
        msg.pop("author_roles", None)
    stage_mention_scan(messages)

    ref_keys = []
    seen_ref_keys = set()
    for msg in messages:
        ref_id = msg.get("referenced_message_id")
        if not ref_id or msg.get("referenced_message") is not None:
            continue
        key = (msg["channel_id"], str(ref_id))
        if key not in seen_ref_keys:
            seen_ref_keys.add(key)
            ref_keys.append(key)
    ref_cache = prior_reference_cache(args.output_dir)
    ref_keys = [k for k in ref_keys if k not in ref_cache]
    referenced_fallback_count = len(ref_keys)
    for key, (raw_ref, exc) in zip(ref_keys, _parallel(
            lambda k: fetch_single_message(token, k[0], k[1]),
            ref_keys)):
        if exc is not None:
            print(f"WARNING: referenced fetch {key} failed: {exc}",
                  file=sys.stderr)
            ref_cache[key] = None
        else:
            ref_cache[key] = normalise_reference(raw_ref)
    for msg in messages:
        ref_id = msg.get("referenced_message_id")
        if not ref_id or msg.get("referenced_message") is not None:
            continue
        key = (msg["channel_id"], str(ref_id))
        msg["referenced_message"] = ref_cache[key]
        flags = reply_flags(
            msg["referenced_message"], bot_id, notes_ref,
            response_cfg.get("news_webhook_channel_ids"))
        msg.update(flags)

    def _resolve_role(cfg):
        if not cfg.get("name"):
            return None
        match = next(
            (r for r in guild_roles if r["name"] == cfg["name"]), None)
        return {"name": cfg["name"],
                "id": match["id"] if match else cfg.get("id")}
    required_role = _resolve_role(config.get("required_role") or {})
    ml_crew_role = _resolve_role(config.get("ml_crew_role") or {})

    messages.sort(key=lambda m: (m["timestamp"], m["id"]))
    now = datetime.now(timezone.utc)
    voice_participants = {}
    known_authors = {
        m["author_id"]: m for m in messages if m.get("author_id")}
    voice_ids = []
    for msg in reversed(messages):
        if msg.get("channel_name") != "voice-log":
            continue
        for embed in msg.get("embeds") or []:
            title = str(embed.get("title") or "").lower()
            if "joined voice" not in title and \
                    "changed voice" not in title:
                continue
            stamp = embed.get("timestamp") or msg.get("timestamp")
            try:
                event_at = datetime.fromisoformat(
                    str(stamp).replace("Z", "+00:00"))
            except ValueError:
                continue
            if (now - event_at).total_seconds() > 1800:
                continue
            footer = str((embed.get("footer") or {}).get("text") or "")
            participant_id = footer.removeprefix("ID:").strip()
            if participant_id.isdigit() and \
                    participant_id not in voice_ids:
                voice_ids.append(participant_id)
    unknown_voice = [pid for pid in voice_ids[:20]
                     if pid not in known_authors] \
        if guild_id else []
    voice_members = {}
    for pid, (member, exc) in zip(unknown_voice, _parallel(
            lambda pid: fetch_guild_member(token, guild_id, pid),
            unknown_voice)):
        if exc is not None:
            print(f"WARNING: voice participant fetch "
                  f"{pid} failed: {exc}", file=sys.stderr)
        else:
            voice_members[pid] = member
    for participant_id in voice_ids[:20]:
        known = known_authors.get(participant_id)
        if known is not None:
            voice_participants[participant_id] = {
                "name": known.get("author_name", ""),
                "bot": bool(known.get("author_bot")),
            }
            continue
        member = voice_members.get(participant_id)
        if member is None:
            continue
        user = member.get("user") or {}
        voice_participants[participant_id] = {
            "name": user.get("global_name")
                    or user.get("username", ""),
            "bot": bool(user.get("bot")),
        }
    snapshot = {
        "fetched_at": now.isoformat(),
        "bot_application_id": bot_id,
        "guild_id": guild_id,
        "guild_emojis": guild_emojis,
        "guild_members": guild_members,
        "member_count": len(guild_members),
        "voice_participants": voice_participants,
        "required_role": required_role,
        "ml_crew_role": ml_crew_role,
        "mention_scan_channels": mention_scan_channels,
        "threads": threads_index,
        "fetched_channels": fetched_channels,
        "fetch_scope": fetch_scope(
            limit_requested, scan_limit_requested, messages,
            fetched_channels),
        "archived_discovered_at": (
            now.isoformat() if discovery_due else
            prior_snap.get("archived_discovered_at")),
        "member_fallback_fetches": member_fallback_count,
        "referenced_fallback_fetches": referenced_fallback_count,
        "errors": errors,
        "acquisition": _acquisition,
        "read_cursor": _cursor,
        "messages": messages,
    }
    os.makedirs(args.output_dir, exist_ok=True)
    suffix = "".join(c for c in (args.suffix or "")
                     if c.isalnum() or c in "-_")
    name = ("snapshot-" + now.strftime("%Y%m%d-%H%M%S")
            + ("-" + suffix if suffix else "") + ".json")
    path = os.path.join(args.output_dir, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, ensure_ascii=False,
                  separators=(",", ":"))
        fh.write("\n")
    # 差分+sidecarを併記（後方互換）。公開queue律速の本体再送を
    # 将来delta公開へ切り替えるための実測土台。
    for label, payload in (("delta", snapshot_delta(prior_snap, snapshot)),
                           ("index", channel_index(snapshot))):
        # snapshot-*.json globに拾われない名前（消費側誤認防止）
        side = os.path.join(args.output_dir,
                            label + "-" + name[len("snapshot-"):])
        with open(side, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False,
                      separators=(",", ":"))
            fh.write("\n")
    print(f"wrote {path}: {len(messages)} messages, {len(errors)} errors")
    return 0

if __name__ == "__main__":
    sys.exit(main())
