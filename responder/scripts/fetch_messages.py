#!/usr/bin/env python3
"""Fetch recent messages (GitHub Actions only; bot token via env).

Writes one snapshot JSON to responder/inbox/. Rules:
- scope "reply"=configured targets (random replies only here);
  "mention_scan"=every other readable guild channel/thread at
  mention_scan.limit_per_channel, for mention detection anywhere.
  Non-trigger mention_scan messages keep body+metadata skeleton
  only (no embeds/attachment descriptors/referenced body).
- author_has_required_role is a bool (member.roles, else member
  endpoint fallback, else absent=fail-closed); role lists and
  falsy fields are not stored. Old snapshots with author_roles
  lists remain readable downstream.
- referenced_message embedded/fetched for reply context; flags
  reply_to_bot/note/webhook/news_webhook + reply_ping recorded.
- attachments descriptors (url/content_type/filename) and
  guild_emojis (id/name, animated only if true) for image
  viewing/reaction; bounded embed text for voice-log events.
- threads: active + archived public, capped newest-first;
  reply-target parents get scope "reply", others mention_scan.
- per-channel failure recorded in errors, never aborts the fetch;
  exit non-zero only if token missing or no reply channel fetched.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

API_BASE = "https://discord.com/api/v10"
HERE = os.path.dirname(os.path.abspath(__file__))
# Actions: code=public shell, data=private checkout (RESPONDER_REPO).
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
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_channel(token, channel_id, limit):
    return api_get(token, f"/channels/{channel_id}/messages?limit={limit}")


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
    """Guild custom emoji list (name + id + animated flag)."""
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
        }
        for c in channels or []
    ]


def fetch_active_threads(token, guild_id):
    data = api_get(token, f"/guilds/{guild_id}/threads/active")
    return (data or {}).get("threads", []) or []


def fetch_archived_public_threads(token, channel_id, limit=25):
    data = api_get(
        token,
        f"/channels/{channel_id}/threads/archived/public"
        f"?limit={limit}")
    return (data or {}).get("threads", []) or []


def fetch_member_roles(token, guild_id, user_id):
    member = api_get(token, f"/guilds/{guild_id}/members/{user_id}")
    return [str(r) for r in (member.get("roles") or [])]


def fetch_guild_member(token, guild_id, user_id):
    return api_get(token, f"/guilds/{guild_id}/members/{user_id}")


def fetch_single_message(token, channel_id, message_id):
    return api_get(
        token, f"/channels/{channel_id}/messages/{message_id}")


def _compact(obj):
    return {k: v for k, v in obj.items()
            if v or k in ("content", "id", "timestamp")
            or k == "author_roles" and v is None}


def content_metadata(raw):
    """Counts/flags for non-text message payloads."""
    raw = raw if isinstance(raw, dict) else {}
    return _compact({
        "attachment_count": len(raw.get("attachments") or []),
        "embed_count": len(raw.get("embeds") or []),
        "sticker_count": len(raw.get("sticker_items") or []),
        "has_poll": bool(raw.get("poll")),
        "component_count": len(raw.get("components") or []),
    })


def attachment_details(raw):
    """Attachment descriptors for one message."""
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
    """Bounded embed bodies for one message."""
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
    """Normalise an embedded referenced_message payload (or None)."""
    if not isinstance(raw_ref, dict):
        return None
    author = raw_ref.get("author", {}) or {}
    return _compact({
        "id": str(raw_ref.get("id")),
        "channel_id": str(raw_ref.get("channel_id")),
        "author_id": str(author.get("id", "")),
        "author_name": author.get("username", ""),
        "author_bot": bool(author.get("bot", False)),
        # Webhook id when the ORIGINAL was itself a webhook post
        # (e.g. one of the bunshin's notes in 分身ちゃんのノート);
        # None otherwise. reply_flags matches on it to recognise
        # replies to the notes webhook.
        "webhook_id": (
            str(raw_ref["webhook_id"]) if raw_ref.get("webhook_id")
            else None
        ),
        "content": raw_ref.get("content", "") or "",
        **content_metadata(raw_ref),
        "embeds": embed_details(raw_ref),
        "attachments": attachment_details(raw_ref),
        # Message type / flags (2026-12-06): empty-content replies
        # that Discord then refused to answer with HTTP 400 could
        # not be classified from the snapshot; record the raw
        # type/flags so system-ish messages are recognisable.
        "message_type": raw_ref.get("type"),
        "message_flags": raw_ref.get("flags") or 0,
        "timestamp": raw_ref.get("timestamp", ""),
    })


def reply_flags(ref, bot_id, notes_ref, news_webhook_channel_ids=None):
    """Classify a message's reference (what it replies to)."""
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
              required_role_id=None):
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
        # Webhook id when the message was posted through a webhook
        # (e.g. the news pipeline's posts, and the bunshin's notes in
        # 分身ちゃんのノート, which are posted via the news/note/
        # webhook route since 2026-12-06 02:29 JST). Recorded so
        # select_target.py can exclude webhook posts from reply
        # candidates explicitly, not only via author_bot.
        "webhook_id": (
            str(raw["webhook_id"]) if raw.get("webhook_id") else None
        ),
        # Guild roles of the author at fetch time (role id strings).
        # None means the raw message carried no member object at all;
        # main() replaces None via the member-endpoint fallback.
        # Bool only (role list never leaves fetch); None=unknown,
        # resolved by main()'s member fallback, then omitted.
        "author_has_required_role": (
            str(required_role_id) in
            {str(r) for r in (member.get("roles") or [])}
            if raw.get("member") is not None
            and required_role_id else None),
        "author_roles": (
            None if raw.get("member") is None else []),
        "content": content,
        **content_metadata(raw),
        "embeds": embed_details(raw),
        "attachments": attachment_details(raw),
        # Raw message type / flags; see normalise_reference.
        "message_type": raw.get("type"),
        "message_flags": raw.get("flags") or 0,
        "timestamp": raw.get("timestamp", ""),
        "mentions_bot": mentions_bot,
        "referenced_message_id": (
            str(ref["message_id"]) if ref.get("message_id") else None
        ),
        # The original message this message replies to (author +
        # content), embedded by Discord in the payload when present.
        # main() fills this via a single-message fetch when the
        # payload has a reference but no embedded original.
        "referenced_message": ref_norm,
        # Reply classification metadata (see reply_flags). main()
        # recomputes these after the single-message fallback fills
        # a missing referenced_message. reply_ping is whether the
        # referenced author appears in mentions; webhook authors
        # cannot be pinged as a bot mention in the usual sense, but
        # the raw metadata is preserved when Discord supplies it.
        "reply_to_bot": flags["reply_to_bot"],
        "reply_to_note": flags["reply_to_note"],
        "reply_to_webhook": flags["reply_to_webhook"],
        "reply_to_news_webhook": flags["reply_to_news_webhook"],
        "referenced_webhook_id": flags["referenced_webhook_id"],
        "reply_ping": reply_ping,
    })


def stage_mention_scan(messages):
    """非トリガーmention_scanは本文+metadata骨格のみ保持。
    件数・limit・本文・時系列は変更しない。"""
    for msg in messages:
        if msg.get("scope") == "mention_scan" and not any(
                msg.get(k) for k in (
                    "mentions_bot", "reply_to_bot", "reply_to_note",
                    "reply_to_webhook", "reply_to_news_webhook")):
            for k in ("embeds", "attachments",
                      "referenced_message"):
                msg.pop(k, None)
    return messages


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--output-dir", default=DEFAULT_OUT_DIR)
    args = parser.parse_args()

    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        print("DISCORD_BOT_TOKEN is not set", file=sys.stderr)
        return 1

    config = load_config()
    bot_id = str(config["bot_application_id"])
    # Notes-webhook identity for reply classification (spec
    # 2026-12-06 03:27): replies to the bunshin's notes count as
    # reactions to the bunshin. Absent config -> no note matching.
    notes_cfg = config.get("notes") or {}
    notes_ref = None
    if notes_cfg.get("channel_id") and notes_cfg.get("webhook_id"):
        notes_ref = {"channel_id": str(notes_cfg["channel_id"]),
                     "webhook_id": str(notes_cfg["webhook_id"])}
    response_cfg = config.get("response_module") or {}
    limit = args.limit or config["limits"]["fetch_limit_per_channel"]

    # Guild + role table (best effort: a failure here must not block the
    # message fetch itself; it is recorded in errors and the snapshot
    # simply carries no role table, which downstream treats fail-closed
    # for the required-role filter).
    errors = []
    guild_id = None
    guild_roles = []
    guild_channels = []
    guild_emojis = []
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
                guild_emojis = fetch_guild_emojis(token, guild_id)
            except Exception as exc:  # noqa: BLE001
                errors_note = f"guild emojis fetch failed: {exc}"
                print(f"WARNING: {errors_note}", file=sys.stderr)
                errors.append({"channel_id": None, "error": errors_note})

    # Fetch plan: the reply targets at the full limit (scope "reply"),
    # plus every other message-capable guild channel at the smaller
    # mention-scan limit (scope "mention_scan"). See the module
    # docstring / config.json "mention_scan".
    scan_cfg = config.get("mention_scan") or {}
    scan_limit = args.limit or int(scan_cfg.get("limit_per_channel", 50))
    scan_types = {int(t) for t in scan_cfg.get(
        "channel_types", [0, 2, 5, 13])}
    target_ids = {str(c["id"]) for c in config["channels"]}
    plan = [
        {"id": str(c["id"]), "name": c.get("name", ""),
         "scope": "reply", "limit": limit}
        for c in config["channels"]
    ]
    mention_scan_channels = []
    for gc in sorted(guild_channels,
                     key=lambda c: (c["position"], c["id"])):
        if gc["id"] in target_ids or gc["type"] not in scan_types:
            continue
        entry = {"id": gc["id"], "name": gc["name"],
                 "type": gc["type"], "scope": "mention_scan",
                 "limit": scan_limit}
        mention_scan_channels.append(
            {"id": gc["id"], "name": gc["name"], "type": gc["type"]})
        plan.append(entry)

    # Threads (spec 2026-12-06 03:12): container channels (forum /
    # media) hold no messages of their own, and threads anywhere in
    # the guild are covered as described in the module docstring.
    CONTAINER_TYPES = {15, 16}
    THREAD_PARENT_TYPES = {0, 5, 15, 16}
    MAX_THREADS = 200
    guild_type = {c["id"]: c["type"] for c in guild_channels}
    guild_name = {c["id"]: c["name"] for c in guild_channels}
    for entry in plan:
        if guild_type.get(entry["id"]) in CONTAINER_TYPES:
            entry["container"] = True
    threads_index = []
    if guild_id and guild_channels:
        discovered = {}

        def note_thread(raw_thread, archived):
            tid = str(raw_thread.get("id"))
            if tid in discovered:
                return
            parent_id = str(raw_thread.get("parent_id"))
            discovered[tid] = {
                "id": tid,
                "name": raw_thread.get("name", ""),
                "parent_id": parent_id,
                "parent_name": guild_name.get(parent_id, ""),
                "archived": archived,
            }

        try:
            for th in fetch_active_threads(token, guild_id):
                note_thread(th, False)
        except Exception as exc:  # noqa: BLE001
            errors.append({"channel_id": None, "scope": "mention_scan",
                           "error": f"active threads fetch failed: "
                                    f"{exc}"})
            print(f"WARNING: active threads fetch failed: {exc}",
                  file=sys.stderr)
        for gc in guild_channels:
            if gc["type"] not in THREAD_PARENT_TYPES:
                continue
            try:
                archived = fetch_archived_public_threads(
                    token, gc["id"])
            except Exception as exc:  # noqa: BLE001
                # Archived-thread listing is best effort; only
                # surface failures for targets / containers, where
                # threads are the content, not scan extras.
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
        # Newest first (snowflake ids grow with time), capped.
        threads_sorted = sorted(discovered.values(),
                                key=lambda t: t["id"], reverse=True)
        for th in threads_sorted[:MAX_THREADS]:
            scope = "reply" if th["parent_id"] in target_ids \
                else "mention_scan"
            th["scope"] = scope
            threads_index.append(th)
            plan.append({
                "id": th["id"], "name": th["name"], "scope": scope,
                "limit": limit if scope == "reply" else scan_limit,
                "thread": th,
            })

    messages = []
    fetched_channels = []
    for entry in plan:
        cid = entry["id"]
        if entry.get("container"):
            fetched_channels.append({"id": cid, "name": entry["name"],
                                     "scope": entry["scope"],
                                     "container": True})
            continue
        try:
            raw_list = fetch_channel(token, cid, entry["limit"])
        except urllib.error.HTTPError as exc:
            errors.append({"channel_id": cid, "scope": entry["scope"],
                           "error": f"HTTP {exc.code}"})
            print(f"WARNING: fetch {cid} ({entry['scope']}) failed: "
                  f"HTTP {exc.code}", file=sys.stderr)
            continue
        except Exception as exc:  # noqa: BLE001
            errors.append({"channel_id": cid, "scope": entry["scope"],
                           "error": str(exc)})
            print(f"WARNING: fetch {cid} ({entry['scope']}) failed: "
                  f"{exc}", file=sys.stderr)
            continue
        fetched_channels.append({"id": cid, "name": entry["name"],
                                 "scope": entry["scope"]})
        thread = entry.get("thread")
        for raw in raw_list:
            msg = normalise(
                raw, bot_id, notes_ref, response_cfg,
                (config.get("required_role") or {}).get("id"))
            msg["channel_id"] = cid  # trust the plan over the payload
            msg["channel_name"] = entry["name"]
            msg["scope"] = entry["scope"]
            if thread:
                msg["is_thread"] = True
                msg["parent_id"] = thread["parent_id"]
                msg["parent_name"] = thread["parent_name"]
            # non-thread: is_thread/parent_* omitted (falsy)
            messages.append(msg)

    # All-fail means no reply-scope channel was fetched at all.
    # Counting errors is wrong: thread-listing failures share the
    # reply scope, so the error count can exceed (or coincidentally
    # equal) the configured channel count either way.
    fetched_ids = {c["id"] for c in fetched_channels
                   if not c.get("container")}
    target_plan_ids = {e["id"] for e in plan
                       if e.get("scope") == "reply"
                       and not e.get("container")}
    if target_plan_ids and not (target_plan_ids & fetched_ids):
        print("all target channel fetches failed", file=sys.stderr)
        return 1

    # Fallback: messages whose raw payload had no member object get
    # their author's roles via the guild member endpoint (once per
    # unique author). Failures leave author_roles empty (fail-closed).
    member_fallback_count = 0
    if guild_id:
        missing = {
            m["author_id"] for m in messages
            if m.get("author_roles") is None
            and "author_roles" in m}
        req_id = str((config.get("required_role")
                      or {}).get("id") or "")
        for user_id in sorted(missing):
            try:
                roles = fetch_member_roles(token, guild_id, user_id)
            except Exception as exc:  # noqa: BLE001
                print(f"WARNING: member fetch {user_id} failed: {exc}",
                      file=sys.stderr)
                roles = []
            member_fallback_count += 1
            for msg in messages:
                if msg["author_id"] == user_id and \
                        msg.get("author_roles") is None and \
                        "author_roles" in msg:
                    if req_id and req_id in roles:
                        msg["author_has_required_role"] = True
                    del msg["author_roles"]
    for msg in messages:
        msg.pop("author_roles", None)
    stage_mention_scan(messages)

    # Reply-context fallback: a message whose payload referenced an
    # original but did not embed it gets the original fetched once per
    # unique (channel, message) pair. Replies always reference the
    # same channel, so the message's own channel id is used.
    referenced_fallback_count = 0
    ref_cache = {}
    for msg in messages:
        ref_id = msg.get("referenced_message_id")
        if not ref_id or msg.get("referenced_message") is not None:
            continue
        key = (msg["channel_id"], str(ref_id))
        if key not in ref_cache:
            try:
                raw_ref = fetch_single_message(token, key[0], key[1])
                ref_cache[key] = normalise_reference(raw_ref)
            except Exception as exc:  # noqa: BLE001
                print(f"WARNING: referenced fetch {key} failed: {exc}",
                      file=sys.stderr)
                ref_cache[key] = None
            referenced_fallback_count += 1
        msg["referenced_message"] = ref_cache[key]
        # The reference is (possibly) resolved now, so recompute
        # the reply classification that normalise() had to base on
        # the missing embedded original (spec 2026-12-06 03:27).
        flags = reply_flags(
            msg["referenced_message"], bot_id, notes_ref,
            response_cfg.get("news_webhook_channel_ids"))
        msg.update(flags)
        # reply_ping cannot be recomputed here (the raw mentions
        # list is not retained); normalise() already recorded it
        # from the payload when the referenced author was present.

    # Resolve the configured required role name to an id (exact match).
    required_role = None
    req_cfg = config.get("required_role") or {}
    if req_cfg.get("name"):
        match = next(
            (r for r in guild_roles if r["name"] == req_cfg["name"]), None
        )
        required_role = {
            "name": req_cfg["name"],
            "id": match["id"] if match else req_cfg.get("id"),
        }

    messages.sort(key=lambda m: (m["timestamp"], m["id"]))
    now = datetime.now(timezone.utc)
    # Voice-log participant identity (2026-12-08 JST): Carl-bot
    # embeds carry a user id in the footer but not whether that
    # user is a bot. Resolve only recent join/change participants
    # (bounded) through the guild-member endpoint so downstream
    # VC greetings can exclude bots reliably. Known message
    # authors are reused without another request.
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
    for participant_id in voice_ids[:20]:
        known = known_authors.get(participant_id)
        if known is not None:
            voice_participants[participant_id] = {
                "name": known.get("author_name", ""),
                "bot": bool(known.get("author_bot")),
            }
            continue
        if not guild_id:
            continue
        try:
            member = fetch_guild_member(
                token, guild_id, participant_id)
            user = member.get("user") or {}
            voice_participants[participant_id] = {
                "name": user.get("global_name")
                        or user.get("username", ""),
                "bot": bool(user.get("bot")),
            }
        except Exception as exc:  # noqa: BLE001
            print(f"WARNING: voice participant fetch "
                  f"{participant_id} failed: {exc}", file=sys.stderr)
    snapshot = {
        "fetched_at": now.isoformat(),
        "bot_application_id": bot_id,
        "guild_id": guild_id,
        "guild_emojis": guild_emojis,
        "voice_participants": voice_participants,
        "required_role": required_role,
        "mention_scan_channels": mention_scan_channels,
        "threads": threads_index,
        "fetched_channels": fetched_channels,
        "member_fallback_fetches": member_fallback_count,
        "referenced_fallback_fetches": referenced_fallback_count,
        "errors": errors,
        "messages": messages,
    }
    os.makedirs(args.output_dir, exist_ok=True)
    name = "snapshot-" + now.strftime("%Y%m%d-%H%M%S") + ".json"
    path = os.path.join(args.output_dir, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, ensure_ascii=False,
                  separators=(",", ":"))
        fh.write("\n")
    print(f"wrote {path}: {len(messages)} messages, {len(errors)} errors")
    return 0


if __name__ == "__main__":
    sys.exit(main())
