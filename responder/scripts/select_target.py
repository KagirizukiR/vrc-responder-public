#!/usr/bin/env python3
"""Choose reply targets from a snapshot (pure; no network/credentials).
Response/mention: 1 immediate. Random: up to 3/wake. Worker writes
reply text and queues it via make_outbox.py. Targets/IDs/limits:
responder/config.json (defaults in DEFAULT_LIMITS).

- Random only in configured target channels (forum threads inherit
  parent), human authors holding required role; missing role data
  is fail-closed. Bot/webhook/system posts are never random targets.
  日記！ replies forward to ざつだん！ with target URL (never in
  place), count for ledger/caps and destination consecutive limit.
- Mention-class (ping, reply_to_bot, reply_to_note,
  reply_to_webhook) is collected from any readable channel/thread,
  bypasses role/cap/consecutive limits. News/function webhook
  replies also require a ざつだん！ transfer notice unless
  content-less (then in-place only, no forward fallback).
- Ledger replied/failed ids are never re-chosen; a new human reply
  to a bot post is a new id (chains allowed). Reply context comes
  from embedded/fetched referenced_message or same-snapshot lookup.
- Recent: random candidates <3h, ledger-unreplied, up to 3/wake.
  Periodic: age bands [3,6,12,24,72,168]h, youngest non-empty
  band only, oldest first. Longterm: stages from
  [168,720,2160,4320,8760,26280,43800,87600]h, youngest non-empty
  stage, oldest first; stricter judgement is worker-side.
- Caps (cap_accounting.py is canonical): recent+post 30/h,
  periodic+longterm 20/h, combined 50/h, random only. Cooldown
  is abolished (cooldown_minutes=0; check runs only if >0).
  random_probability defaults 1.0.
- Image attachments make empty-text messages candidates; target
  carries descriptors. Reaction-only is allowed, at most once per
  message, consumes no cap. Emoji: unicode or guild "name:id".
- Text channels (per thread for forums): random excluded while
  trailing bot posts >=2; voice channel unrestricted; mentions
  exempt. Diary candidates use destination channel state.
- Two-stage reading: snapshot_scan index is metadata-only, detail
  returns full text/context for one id; collect_candidates() is
  shared so index and decision cannot drift. --brief strips all
  message text (target metadata + referenced id/resolved only).

Usage: select_target.py --snapshot S --ledger L [--config C]
  [--now ISO] [--seed N] [--random-probability P] [--brief]
  [--selection-mode recent|periodic|longterm]
Prints JSON {decision, reason, mention_kind, stage_hours, target,
context}; target/context may be null."""

import argparse
import importlib.util
import json
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone


def _load_cap_accounting():
    """Load the shared cap-accounting module from the repo checkout."""
    sibling = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "cap_accounting.py")
    if os.path.exists(sibling):
        path = sibling
    else:
        repo = os.environ.get(
            "RESPONDER_REPO",
            os.path.expanduser("~/workspace/vrc-news-discord"))
        path = os.path.join(repo, "responder", "scripts",
                            "cap_accounting.py")
    spec = importlib.util.spec_from_file_location(
        "cap_accounting", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cap_accounting = _load_cap_accounting()


def _load_components():
    """Load the shared mechanical component layer."""
    sibling = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "components.py")
    if os.path.exists(sibling):
        path = sibling
    else:
        repo = os.environ.get(
            "RESPONDER_REPO",
            os.path.expanduser("~/workspace/vrc-news-discord"))
        path = os.path.join(repo, "responder", "scripts",
                            "components.py")
    spec = importlib.util.spec_from_file_location("components", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


components = _load_components()
try:
    import third_structure
except ImportError:
    third_structure = None

DEFAULT_LIMITS = {
    "recent_window_hours": 3,
    "recent_max_simultaneous_replies": 3,
    "recent_max_posts_per_hour": 30,
    "periodic_max_posts_per_hour": 20,
    "longterm_band_edges_hours": [168, 720, 2160, 4320, 8760, 26280, 43800, 87600],
    "recent_post_max_per_hour": 30,
    "periodic_longterm_max_per_hour": 20,
    "interval_seconds": 0,
    "combined_max_posts_per_hour": 50,
    "cooldown_minutes": 0,
    "periodic_min_age_hours": 3,
    "periodic_band_edges_hours": [3, 6, 12, 24, 72, 168],
    "random_probability": 1.0,
    "max_consecutive_text_replies": 2,
    "periodic_min_interval_minutes": 10,
    "longterm_min_interval_minutes": 30,
}

STAGE_BOUNDARIES_HOURS = [3, 6, 12, 24, 72, 168]

DENGON_ACK_MAX_AGE_HOURS = 24
_DENGON_RELAY = (
    r"(?:伝えて|伝達して|取り次いで|中継して|言っておいて|"
    r"言っといて|知らせておいて|知らせといて|教えておいて|"
    r"教えといて|共有しておいて|共有しといて|連絡しておいて|"
    r"連絡しといて|声を?かけておいて|声を?かけといて|"
    r"回しておいて|流しておいて|渡しておいて|届けておいて|"
    r"アナウンスしておいて)")
_DENGON_THIRD_PARTY = (
    r"(?:教えてあげて|知らせてあげて|言ってあげて|"
    r"連絡してあげて|声を?かけてあげて|伝えてあげて)")
_DENGON_REMIND = (
    r"(?:リマインド\s*(?:よろしく|して|お願い|頼む|ください|"
    r"下さい|しといて|しておいて|しといてください)|"
    r"リマインドを\s*(?:よろしく|お願い|頼む)|"
    r"思い出させて|思い出させといて|"
    r"催促(?:してあげて|しておいて|しといて)|"
    r"念押し(?:しておいて|しといて))")
_DENGON_CONDITION = (
    r"(?:来たら|来た人|会ったら|見かけたら|参加したら|"
    r"参加した人|入ってきたら|入ってきた人|戻ってきたら|"
    r"起きたら|オンラインになったら|ログインしたら|"
    r"現れたら|顔を出したら)")
_DENGON_BROADCAST = (
    r"(?:みんな|皆|全員|来た人|参加した人|いる人|来訪者)")
_DENGON_ABSENCE = (
    r"(?:不在|いないこと|ここにいない|ダウン|寝落ち|寝る|"
    r"落ちる|帰れない|帰る|遅れる|遅刻|参加できない|"
    r"行けない|離席|席を外す|オフライン)")
_DENGON_ABSENCE_STRONG = (
    r"(?:不在|いないこと|ここにいない|ダウンして|"
    r"参加できない|行けない|遅れる|帰れない)")
_DENGON_KEEP = (
    r"(?:覚えておいて|覚えといて|メモしておいて|"
    r"記録しておいて|預かって|保持しておいて)")
_DENGON_VERB_LOOSE = (
    r"(?:伝えて|知らせて|教えて|言っておいて|言っといて|"
    r"共有して|連絡して|声を?かけて|リマインド)")

DENGON_FLAGS = {
    "relay_request": re.compile(
        _DENGON_RELAY + r"|" + _DENGON_THIRD_PARTY +
        r"|伝言(?:を|があれば)?(?:お願い|頼む|よろしく|預か)" +
        r"|(?:伝言|メッセージ)を(?:渡して|届けて)" +
        r"|(?:^|[、。\s])(?!俺に|私に|僕に|自分に)"
        r"[^、。\s]{1,16}に(?:連絡|声を?かけ)して"),
    "reminder_request": re.compile(
        _DENGON_REMIND +
        r"|忘れないよう.{0,24}(?:伝|言|知らせ|リマインド|"
        r"声を?かけ|教えて)"),
    "conditional_recipient": re.compile(
        _DENGON_CONDITION + r".{0,32}(?:" + _DENGON_RELAY + r"|" +
        _DENGON_THIRD_PARTY + r"|" + _DENGON_VERB_LOOSE + r")"),
    "broadcast_recipient": re.compile(
        _DENGON_BROADCAST + r"に.{0,16}(?:" + _DENGON_RELAY +
        r"|" + _DENGON_THIRD_PARTY + r"|" + _DENGON_VERB_LOOSE +
        r")"),
    "absence_notice": re.compile(
        _DENGON_ABSENCE + r".{0,48}(?:" + _DENGON_RELAY + r"|" +
        _DENGON_REMIND + r")" +
        r"|(?:" + _DENGON_RELAY + r"|" + _DENGON_REMIND +
        r").{0,48}" + _DENGON_ABSENCE +
        r"|" + _DENGON_ABSENCE_STRONG +
        r".{0,40}(?:よろしく|お願い)"),
    "ruru_addressed": re.compile(
        r"るる.{0,24}(?:" + _DENGON_RELAY + r"|" +
        _DENGON_THIRD_PARTY + r"|" + _DENGON_REMIND + r"|" +
        _DENGON_KEEP + r"|伝言|" + _DENGON_BROADCAST + r"に)"),
    "keep_request": re.compile(
        _DENGON_KEEP + r".{0,32}(?:" + _DENGON_CONDITION + r"|" +
        _DENGON_BROADCAST + r"|" + _DENGON_ABSENCE + r")" +
        r"|(?:" + _DENGON_CONDITION + r"|" + _DENGON_BROADCAST +
        r").{0,32}" + _DENGON_KEEP),
}

DENGON_PATTERN = re.compile(
    "|".join("(?:%s)" % pat.pattern
             for pat in DENGON_FLAGS.values()))


def dengon_flags(msg):
    """Mechanical dengon flag ids hit by a message (content only)."""
    content = (msg.get("content") if isinstance(msg, dict)
               else msg) or ""
    return [flag for flag, pat in DENGON_FLAGS.items()
            if pat.search(content)]


def is_dengon_candidate(msg):
    """Mechanical relay-request look-alike test (content only)."""
    return bool(dengon_flags(msg))


def parse_ts(value):
    return components.parse_ts(value)


def load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


CONTENT_METADATA_KEYS = (
    "attachment_count", "embed_count", "sticker_count",
    "has_poll", "component_count",
)


def content_metadata(msg):
    """Non-text payload counts/flags, defaulting old snapshots to 0."""
    msg = msg if isinstance(msg, dict) else {}
    return {
        "attachment_count": int(msg.get("attachment_count") or 0),
        "embed_count": int(msg.get("embed_count") or 0),
        "sticker_count": int(msg.get("sticker_count") or 0),
        "has_poll": bool(msg.get("has_poll")),
        "component_count": int(msg.get("component_count") or 0),
    }


def has_non_text_content(msg):
    meta = content_metadata(msg)
    return bool(
        meta["attachment_count"] or meta["embed_count"]
        or meta["sticker_count"] or meta["has_poll"]
        or meta["component_count"])


IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp",
                    ".bmp", ".avif")


def image_attachments(msg):
    """Image attachments of a message."""
    msg = msg if isinstance(msg, dict) else {}
    out = []
    for att in msg.get("attachments") or []:
        if not isinstance(att, dict) or not att.get("url"):
            continue
        ctype = str(att.get("content_type") or "").lower()
        fname = str(att.get("filename") or "").lower()
        if ctype.startswith("image/") or fname.endswith(
                IMAGE_EXTENSIONS):
            out.append(att)
    return out


def has_image_attachment(msg):
    return bool(image_attachments(msg))


def is_content_less(msg):
    """No text and no non-text payload (あ〜る 2026-12-06 12:22)."""
    return (not (msg.get("content") or "").strip()
            and not has_non_text_content(msg))


def build_context(snapshot_by_id, msg):
    """Return the reply context for a target message, or None."""
    ref = msg.get("referenced_message")
    if isinstance(ref, dict) and (
            (ref.get("content") or "").strip()
            or has_non_text_content(ref)):
        return {"referenced_message": {
            "id": str(ref.get("id") or msg.get("referenced_message_id")),
            "channel_id": str(ref.get("channel_id")
                              or msg.get("channel_id")),
            "author_id": str(ref.get("author_id") or ""),
            "author_name": ref.get("author_name") or "",
            "author_bot": bool(ref.get("author_bot", False)),
            "content": ref.get("content") or "",
            **content_metadata(ref),
            "attachments": image_attachments(ref),
            "timestamp": ref.get("timestamp") or "",
        }}
    ref_id = msg.get("referenced_message_id")
    if not ref_id:
        return None
    original = snapshot_by_id.get(str(ref_id))
    if original is None:
        return {"referenced_message": None,
                "referenced_message_id": str(ref_id), "resolved": False}
    return {"referenced_message": {
        "id": str(original.get("id")),
        "channel_id": str(original.get("channel_id")),
        "author_id": str(original.get("author_id") or ""),
        "author_name": original.get("author_name") or "",
        "author_bot": bool(original.get("author_bot", False)),
        "content": original.get("content") or "",
        **content_metadata(original),
        "attachments": image_attachments(original),
        "timestamp": original.get("timestamp") or "",
    }}


def with_context(snapshot_by_id, msg):
    """Copy a target message and attach its referenced message."""
    target = dict(msg)
    target.update(content_metadata(msg))
    ctx = build_context(snapshot_by_id, msg)
    if ctx and ctx.get("referenced_message"):
        target["referenced_message"] = ctx["referenced_message"]
    return target, ctx


def _refers_to_note(ref, notes_channel_id, notes_webhook_id):
    """True if a referenced-message dict is one of the bunshin's webhook
    notes (that channel AND that webhook; deliberately narrow, see the
    docstring's 2026-12-06 03:27 bullet). Works both for an embedded
    referenced_message and for a full message found in the snapshot --
    both carry channel_id + webhook_id."""
    return bool(
        notes_channel_id and notes_webhook_id
        and isinstance(ref, dict)
        and str(ref.get("channel_id") or "") == notes_channel_id
        and ref.get("webhook_id")
        and str(ref["webhook_id"]) == notes_webhook_id
    )


def _is_news_webhook_reply(msg, ref, news_webhook_channel_ids):
    """True for a reply to a Muse news/function webhook post."""
    if msg.get("reply_to_note"):
        return False
    if msg.get("reply_to_news_webhook"):
        return True
    webhook_id = None
    channel_id = None
    if isinstance(ref, dict):
        webhook_id = ref.get("webhook_id")
        channel_id = str(ref.get("channel_id") or "")
    if not webhook_id:
        webhook_id = msg.get("referenced_webhook_id")
        channel_id = str(msg.get("channel_id") or "")
    if not webhook_id:
        return False
    ids = {str(x) for x in (news_webhook_channel_ids or [])}
    return channel_id in ids


def mention_kind(msg, snapshot_by_id, bot_id, notes_channel_id,
                 notes_webhook_id, news_webhook_channel_ids=None):
    """Classify a message as response/mention-class, or None.

    "mention"          -- the bot is pinged (mentions_bot)
    "reply_to_bot"     -- a ping-less reply to one of the bot's posts
    "reply_to_note"    -- a reply to one of the bunshin's webhook notes
    "pin_to_bot" / "pin_to_note" -- type-6 pin notification for
                          the bot's post / a bunshin webhook note
    "reply_to_webhook" -- a reply to a Muse news/function webhook
                          post (note excluded; transfer required)
    Fetch-side flags are used when present; classification is also
    derived from the embedded referenced_message or a same-snapshot
    original, so older snapshots still classify where possible.
    """
    to_bot = bool(msg.get("reply_to_bot"))
    to_note = bool(msg.get("reply_to_note"))
    ref = msg.get("referenced_message")
    original = None
    if isinstance(ref, dict):
        if bot_id and str(ref.get("author_id") or "") == bot_id:
            to_bot = True
        if _refers_to_note(ref, notes_channel_id, notes_webhook_id):
            to_note = True
    if not (to_bot or to_note):
        ref_id = msg.get("referenced_message_id")
        original = snapshot_by_id.get(str(ref_id)) if ref_id else None
        if original is not None:
            if bot_id and str(original.get("author_id") or "") == bot_id:
                to_bot = True
            if _refers_to_note(original, notes_channel_id,
                               notes_webhook_id):
                to_note = True
    if msg.get("message_type") == 6:
        if to_bot:
            return "pin_to_bot"
        if to_note:
            return "pin_to_note"
        return None
    if msg.get("mentions_bot"):
        return "mention"
    if to_bot:
        return "reply_to_bot"
    if to_note:
        return "reply_to_note"
    ref_for_webhook = ref if isinstance(ref, dict) else original
    if _is_news_webhook_reply(msg, ref_for_webhook,
                              news_webhook_channel_ids):
        return "reply_to_webhook"
    return None


def _home_channel_id(msg):
    """The configured channel a message belongs to (parent for
    threads, the channel itself otherwise)."""
    return components.home_channel_id(msg)


def consecutive_channel_states(snapshot, config, limits, now, bot_id,
                               ignore_message_ids=None):
    """11. consecutive-reply state per actual channel.

    Delegates to components.consecutive_channel_states, the shared
    mechanical component; see there for the exact contract.
    """
    return components.consecutive_channel_states(
        snapshot, config, limits, now, bot_id,
        ignore_message_ids=ignore_message_ids)


def _is_human_message(msg, bot_application_id):
    """1.21 human extraction (components.is_human_message)."""
    return components.is_human_message(msg, bot_application_id)


def _has_required_role(msg, required_role_id):
    """1.22 role extraction (components.has_required_role)."""
    return components.has_required_role(msg, required_role_id)


def recent_metadata_entries(snapshot, config, limits, now,
                            ledger=None):
    """1.31/1.32 + 1.1/1.2/1.3: recent candidate metadata."""
    target_channels = {str(c["id"]) for c in config.get("channels", [])}
    snapshot_by_id = {
        str(m.get("id")): m for m in snapshot.get("messages", [])
    }
    bot_id = str(config.get("bot_application_id")
                 or snapshot.get("bot_application_id") or "")
    notes_cfg = config.get("notes") or {}
    required_role_id = str(
        (config.get("required_role") or {}).get("id") or "")
    try:
        search_hours = float(limits.get("recent_window_hours", 3))
    except (TypeError, ValueError):
        search_hours = 3
    ledger_excluded = components.ledger_excluded_ids(ledger or {})
    search_start = now - timedelta(hours=search_hours)
    entries = []
    for msg in snapshot.get("messages", []):
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, ValueError):
            continue
        if ts <= search_start or ts > now:
            continue
        if str(msg.get("id")) in ledger_excluded:
            continue
        home_id = _home_channel_id(msg)
        if home_id not in target_channels:
            continue
        scope = msg.get("scope")
        if scope is not None and scope != "reply":
            continue
        if not _is_human_message(
                msg, config.get("bot_application_id", "")):
            continue
        if not _has_required_role(msg, required_role_id):
            continue
        if not (msg.get("content") or "").strip() \
                and not has_image_attachment(msg):
            continue
        kind = mention_kind(
            msg, snapshot_by_id, bot_id,
            str(notes_cfg.get("channel_id") or ""),
            str(notes_cfg.get("webhook_id") or ""),
            (config.get("response_module") or {}).get(
                "news_webhook_channel_ids"))
        if kind is not None:
            continue
        entries.append({
            "id": str(msg.get("id")),
            "channel_id": str(msg.get("channel_id") or ""),
            "parent_id": (str(msg["parent_id"])
                          if msg.get("parent_id") else None),
            "author_id": str(msg.get("author_id") or ""),
            "timestamp": msg.get("timestamp"),
        })
    entries.sort(key=lambda e: (e.get("timestamp") or "", e["id"]))
    return entries


def collect_candidates(snapshot, ledger, config, limits, now,
                       excluded_ids=None, max_age_hours=None):
    """Collect every eligible candidate under the module's rules.

    Returns (candidates, kinds, snapshot_by_id, stages,
    channel_states):
      candidates -- [(timestamp, message), ...] in snapshot order,
        mention-class and random-eligible messages alike
      kinds -- {message id: mention kind} for the mention-class
        subset (see mention_kind())
      snapshot_by_id -- {message id: message} for context lookups
      stages -- the stage boundaries in force (eligibility bound
        and reporting only since 2026-12-07; they no longer drive
        selection)
      channel_states -- consecutive-reply state per actual channel
        (see consecutive_channel_states()); random candidates in a
        blocked text channel are already excluded here, before
        selection, while mentions remain eligible

    decide() is the only decision maker; snapshot_scan.py reuses
    this so its metadata index can never drift from the decision
    rules (spec 2026-12-06 04:24).
    """
    target_channels = {str(c["id"]) for c in config.get("channels", [])}
    stages = sorted(STAGE_BOUNDARIES_HOURS)
    snapshot_by_id = {
        str(m.get("id")): m for m in snapshot.get("messages", [])
    }
    bot_id = str(config.get("bot_application_id")
                 or snapshot.get("bot_application_id") or "")
    notes_cfg = config.get("notes") or {}
    notes_channel_id = str(notes_cfg.get("channel_id") or "")
    notes_webhook_id = str(notes_cfg.get("webhook_id") or "")
    config_by_id = {
        str(c.get("id")): c for c in config.get("channels", [])
    }
    channel_states = consecutive_channel_states(
        snapshot, config, limits, now, bot_id,
        ignore_message_ids=cap_accounting
        .consecutive_exempt_bot_message_ids(ledger))
    kinds = {}

    ledger_excluded = components.ledger_excluded_ids(
        ledger, excluded_ids=excluded_ids)
    rejected_ids = {str(x) for x in (excluded_ids or [])}
    required_role_id = str(
        (config.get("required_role") or {}).get("id") or ""
    )
    bound = stages[-1] if max_age_hours is None else max_age_hours
    max_start = (None if bound == float("inf")
                 else now - timedelta(hours=bound))
    empty_cutoff_raw = (config.get("response_module") or {}).get(
        "empty_content_trigger_cutoff")
    try:
        empty_content_cutoff = (
            parse_ts(empty_cutoff_raw) if empty_cutoff_raw else None)
    except (TypeError, ValueError, AttributeError):
        empty_content_cutoff = None
    candidates = []
    for msg in snapshot.get("messages", []):
        kind = mention_kind(
            msg, snapshot_by_id, bot_id, notes_channel_id,
            notes_webhook_id,
            (config.get("response_module") or {}).get(
                "news_webhook_channel_ids"))
        pin_trigger = kind in ("pin_to_bot", "pin_to_note")
        if pin_trigger:
            if (msg.get("author_bot") or msg.get("webhook_id")
                    or str(msg.get("author_id") or "") == bot_id):
                continue
        elif not _is_human_message(
                msg, config.get("bot_application_id", "")):
            continue
        home_id = msg.get("parent_id") if msg.get("is_thread") \
            else msg.get("channel_id")
        scope = msg.get("scope")
        dengon_ack = (
            kind is None
            and str(home_id) in target_channels
            and (scope is None or scope == "reply")
            and is_dengon_candidate(msg))
        if kind is None and not dengon_ack and not _has_required_role(
                msg, required_role_id):
            continue
        if str(msg.get("id")) in ledger_excluded:
            continue
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        if dengon_ack and ts < now - timedelta(
                hours=DENGON_ACK_MAX_AGE_HOURS):
            dengon_ack = False
            if not _has_required_role(msg, required_role_id):
                continue
        if ts > now or (kind is None and not dengon_ack
                        and max_start is not None
                        and ts < max_start):
            continue
        if pin_trigger:
            try:
                pin_max_age = float(
                    (config.get("response_module") or {}).get(
                        "pin_max_age_minutes", 60))
            except (TypeError, ValueError):
                pin_max_age = 60
            if ts < now - timedelta(minutes=pin_max_age):
                continue
        if not (msg.get("content") or "").strip():
            if kind is None and not has_image_attachment(msg):
                continue
            if (kind is not None and not pin_trigger
                    and empty_content_cutoff is not None
                    and ts < empty_content_cutoff):
                continue
        if kind is not None or dengon_ack:
            kinds[str(msg.get("id"))] = kind or "dengon_ack"
            candidates.append((ts, msg))
            continue
        home_id = msg.get("parent_id") if msg.get("is_thread") \
            else msg.get("channel_id")
        if str(home_id) not in target_channels:
            continue
        scope = msg.get("scope")
        if scope is not None and scope != "reply":
            continue
        home_cfg = config_by_id.get(str(home_id)) or {}
        dest_id = str(home_cfg.get("reply_via_forward_channel_id")
                      or msg.get("channel_id") or "")
        state = channel_states.get(dest_id)
        if state and state.get("blocked"):
            continue
        candidates.append((ts, msg))

    return candidates, kinds, snapshot_by_id, stages, channel_states



def _stage_of(ts, stages, now):
    for hours in stages:
        if ts >= now - timedelta(hours=hours):
            return hours
    return None


def periodic_band_edges(limits):
    """Age-band edges (hours) for periodic selection."""
    edges = limits.get("periodic_band_edges_hours")
    if not edges:
        min_age = limits.get("periodic_min_age_hours", 3)
        edges = [min_age] + [
            h for h in STAGE_BOUNDARIES_HOURS if h > min_age]
    return sorted(edges)


def _text_before_vc(queue, config):
    """連続フォールバック順序: 上限でないテキスト系 → vc系。"""
    by_id = {str(c.get("id")): c
             for c in (config or {}).get("channels", [])}
    return sorted(queue, key=lambda pair: (
        1 if components.channel_kind(pair[1], by_id) == "voice"
        else 0,))


def periodic_band_pool(candidates, edges, now):
    """Periodic age-band pool (components.periodic_band_pool)."""
    return components.periodic_band_pool(candidates, edges, now)


def longterm_band_edges(limits):
    """Stage start ages (hours) for long-term selection."""
    edges = limits.get("longterm_band_edges_hours")
    if not edges:
        edges = DEFAULT_LIMITS["longterm_band_edges_hours"]
    return sorted(edges)


def longterm_band_pool(candidates, edges, now):
    """Long-term stage pool (components.longterm_band_pool)."""
    return components.longterm_band_pool(candidates, edges, now)


def annotate_forward_target(target, config):
    """Mark a chosen target whose home channel replies via forward."""
    home_id = _home_channel_id(target)
    for channel in config.get("channels", []):
        if str(channel.get("id")) == home_id:
            forward_id = channel.get("reply_via_forward_channel_id")
            if forward_id:
                target["forward_to_channel_id"] = str(forward_id)
            break
    return target


def _recent_random_posts(ledger, count=20):
    """Latest delivered random reply posts, newest first."""
    posts = [
        p for p in (ledger or {}).get("posts", [])
        if p.get("kind", "reply") == "reply"
        and p.get("reason") == "random" and not p.get("resend")]
    posts.sort(key=lambda p: str(p.get("posted_at") or ""))
    return list(reversed(posts[-count:]))


def component_interval_blocked(ledger, component, limits, now):
    """True while the component's minimum posting interval runs."""
    try:
        minutes = float(
            limits.get(f"{component}_min_interval_minutes", 0) or 0)
    except (TypeError, ValueError):
        minutes = 0
    if minutes <= 0:
        return False
    for post in _recent_random_posts(ledger, count=200):
        if post.get("component") != component:
            continue
        try:
            posted = parse_ts(post.get("posted_at"))
        except (TypeError, ValueError):
            continue
        return (now - posted).total_seconds() < minutes * 60
    return False


def diversify_queue(queue, ledger, snapshot_by_id):
    """Reorder a periodic/longterm queue against channel/author bias."""
    if len(queue) < 2:
        return queue
    chan_counts = {}
    author_counts = {}
    for post in _recent_random_posts(ledger, count=20):
        target = snapshot_by_id.get(
            str(post.get("target_message_id") or "")) or {}
        home = str(post.get("target_channel_id")
                   or target.get("parent_id")
                   or target.get("channel_id")
                   or post.get("channel_id") or "")
        if home:
            chan_counts[home] = chan_counts.get(home, 0) + 1
        author = str(target.get("author_id") or "")
        if author:
            author_counts[author] = author_counts.get(author, 0) + 1
    if not chan_counts and not author_counts:
        return queue

    def key(pair):
        ts, msg = pair
        home = str(msg.get("parent_id") if msg.get("is_thread")
                   else msg.get("channel_id") or "")
        return (chan_counts.get(home, 0),
                author_counts.get(str(msg.get("author_id") or ""), 0),
                ts, str(msg.get("id") or ""))

    return sorted(queue, key=key)


WAKE_TARGET_MAX = 3
WORKER_CONTRACT = {
    "max_targets": WAKE_TARGET_MAX,
    "independent_packets": True,
    "per_target_recheck": ["cap", "consecutive", "claim"],
    "response_immediate": True,
}


def _wake_targets(queue, component, count, snapshot_by_id, config):
    """Up to WAKE_TARGET_MAX random targets for one wake."""
    targets, contexts = [], []
    for _ts, msg in queue[:max(0, min(WAKE_TARGET_MAX, count))]:
        target, ctx = with_context(snapshot_by_id, msg)
        annotate_forward_target(target, config)
        target["component"] = component
        targets.append(target)
        contexts.append(ctx)
    return targets, contexts


def decide(snapshot, ledger, config, now, rng, probability,
           excluded_ids=None, selection_mode="all"):
    limits = dict(DEFAULT_LIMITS)
    limits.update(config.get("limits", {}))
    if probability is not None:
        limits["random_probability"] = probability
    try:
        recent_window = float(limits.get("recent_window_hours", 3))
    except (TypeError, ValueError):
        recent_window = 3
    try:
        max_simultaneous = int(
            limits.get("recent_max_simultaneous_replies", 1))
    except (TypeError, ValueError):
        max_simultaneous = 1
    max_simultaneous = WAKE_TARGET_MAX

    cap_counts = cap_accounting.random_posts_last_hour_by_component(
        ledger, now)
    last_random_time = cap_accounting.last_counted_random_time(ledger)
    cooldown_active = (
        limits["cooldown_minutes"] > 0
        and last_random_time is not None
        and last_random_time >= now - timedelta(
            minutes=limits["cooldown_minutes"])
    )
    candidates, kinds, snapshot_by_id, stages, _channel_states = \
        collect_candidates(
            snapshot, ledger, config, limits, now,
            excluded_ids=excluded_ids,
            max_age_hours=(float("inf")
                           if selection_mode == "longterm"
                           else None))
    random_candidates = [
        (ts, msg) for ts, msg in candidates
        if str(msg.get("id")) not in kinds
    ]
    if selection_mode in ("periodic", "longterm"):
        pool = []
    elif third_structure:
        pool, _stage = third_structure.time_pool(
            random_candidates, "直近", now)
    else:
        pool = components.recent_pool(
            random_candidates, recent_window, now)
    recent_stats = {
        "pool": len(pool),
        "window_hours": recent_window,
        "max_simultaneous_replies": max_simultaneous,
    }

    def result(decision, reason, component=None, stage_hours=None,
               target=None, context=None, targets=None,
               contexts=None, mention_kind_value=None,
               dengon_flag_ids=None,
               transfer_required=False,
               suppress_forward_fallback=False):
        if targets is None:
            targets = [target] if target else []
        if contexts is None:
            contexts = [context] if context else []
        return {
            "decision": decision,
            "reason": reason,
            "component": component,
            "mention_kind": mention_kind_value,
            "dengon_flags": dengon_flag_ids or [],
            "stage_hours": stage_hours,
            "target": targets[0] if targets else None,
            "targets": targets,
            "context": contexts[0] if contexts else None,
            "contexts": contexts,
            "transfer_required": transfer_required,
            "suppress_forward_fallback": suppress_forward_fallback,
            "cap_counts": cap_counts,
            "recent": recent_stats,
            "api_label": (
                "投稿" if (decision == "none" and reason in (
                    "no_candidates", "no_recent_candidates",
                    "no_periodic_candidates",
                    "no_longterm_candidates"))
                else third_structure.LABEL_BY_COMPONENT.get(component)
                if third_structure and component else None),
            "digest": (third_structure.build_digest(
                snapshot_by_id, targets[0])
                if third_structure and targets else None),
            "remaining_digests": bool(
                len(random_candidates) > len(targets)),
            "worker_contract": (WORKER_CONTRACT
                                if decision == "reply" else None),
            "fallback_post": decision == "none" and reason in (
                "no_candidates", "no_recent_candidates",
                "no_periodic_candidates",
                "no_longterm_candidates"),
        }

    if not candidates:
        return result("none", "no_candidates")

    if selection_mode not in ("periodic", "longterm"):
        dengons = sorted(
            ((ts, msg) for ts, msg in candidates
             if kinds.get(str(msg.get("id"))) == "dengon_ack"),
            key=lambda p: (p[0], str(p[1].get("id"))))
        if dengons:
            ts, chosen = dengons[0]
            target, ctx = with_context(snapshot_by_id, chosen)
            annotate_forward_target(target, config)
            target["component"] = "response"
            target["dengon_ack"] = True
            target["dengon_flags"] = dengon_flags(chosen)
            return result(
                "reply", "dengon_ack", component="response",
                stage_hours=_stage_of(ts, stages, now),
                target=target, context=ctx,
                mention_kind_value="dengon_ack",
                dengon_flag_ids=target["dengon_flags"],
                suppress_forward_fallback=bool(
                    target.get("forward_to_channel_id")))

    mentions = sorted(
        ((ts, msg) for ts, msg in candidates
         if kinds.get(str(msg.get("id"))) != "dengon_ack"
         and str(msg.get("id")) in kinds),
        key=lambda p: (p[0], str(p[1].get("id"))))
    if mentions and selection_mode not in ("periodic", "longterm"):
        ts, chosen = mentions[0]
        target, ctx = with_context(snapshot_by_id, chosen)
        annotate_forward_target(target, config)
        kind = kinds[str(chosen.get("id"))]
        target["component"] = "response"
        target["reply_to_bot"] = kind == "reply_to_bot"
        target["reply_to_note"] = kind == "reply_to_note"
        if kind in ("pin_to_bot", "pin_to_note"):
            target["pin_to_bot"] = kind == "pin_to_bot"
            target["pin_to_note"] = kind == "pin_to_note"
            target["pinned_message_id"] = (
                str(chosen.get("referenced_message_id") or "")
                or None)
            target["pinner_id"] = str(chosen.get("author_id") or "")
            target["pinner_name"] = chosen.get("author_name") or ""
        target["reply_to_webhook"] = bool(
            target.get("reply_to_webhook")
            or kind == "reply_to_webhook")
        target["reply_to_news_webhook"] = bool(
            target.get("reply_to_news_webhook")
            or kind == "reply_to_webhook")
        content_less = is_content_less(chosen)
        target["dengon_flags"] = dengon_flags(chosen)
        return result(
            "reply", "mention", component="response",
            stage_hours=_stage_of(ts, stages, now), target=target,
            context=ctx, mention_kind_value=kind,
            dengon_flag_ids=target["dengon_flags"],
            transfer_required=(
                kind == "reply_to_webhook" and not content_less),
            suppress_forward_fallback=(
                kind == "reply_to_webhook" and content_less))

    if not random_candidates:
        return result("none", "no_candidates")
    if cooldown_active:
        return result("none", "cooldown")
    b2caps = cap_accounting.cap_status_b2(ledger, now, limits)
    pl_room = min(
        b2caps["periodic_longterm_cap"]
        - b2caps["periodic_longterm"],
        b2caps["combined_cap"] - b2caps["combined"])
    if b2caps["longterm_blocked"] and selection_mode == "longterm":
        return result("none", "hourly_cap", component="longterm")
    if cap_counts["total"] >= limits["combined_max_posts_per_hour"]:
        return result("none", "hourly_cap")

    if pool and not b2caps["recent_blocked"]:
        count = min(
            max_simultaneous,
            b2caps["recent_post_cap"] - b2caps["recent_post"],
            b2caps["combined_cap"] - b2caps["combined"])
        passed, chosen_list = components.random_gate_choices(
            rng, pool, limits["random_probability"], count)
        if not passed:
            return result("none", "random_gate", component="recent",
                          stage_hours=recent_window)
        targets, contexts = [], []
        for chosen_recent in chosen_list:
            target, ctx = with_context(snapshot_by_id, chosen_recent)
            annotate_forward_target(target, config)
            target["component"] = "recent"
            targets.append(target)
            contexts.append(ctx)
        return result(
            "reply", "random", component="recent",
            stage_hours=recent_window,
            targets=targets, contexts=contexts)

    if selection_mode == "recent":
        if pool:
            return result("none", "hourly_cap", component="recent",
                          stage_hours=recent_window)
        return result("none", "no_recent_candidates",
                      component="recent",
                      stage_hours=recent_window)

    if selection_mode == "longterm":
        staged = longterm_band_pool(
            random_candidates, longterm_band_edges(limits), now)
        if not staged:
            return result("none", "no_longterm_candidates",
                          component="longterm")
        stage_start, queue = staged
        if component_interval_blocked(
                ledger, "longterm", limits, now):
            return result("none", "component_interval",
                          component="longterm",
                          stage_hours=stage_start)
        queue = _text_before_vc(
            diversify_queue(queue, ledger, snapshot_by_id), config)
        if not components.random_gate(
                rng, limits["random_probability"]):
            return result("none", "random_gate",
                          component="longterm",
                          stage_hours=stage_start)
        targets, contexts = _wake_targets(
            queue, "longterm", pl_room, snapshot_by_id, config)
        return result(
            "reply", "random", component="longterm",
            stage_hours=stage_start, targets=targets,
            contexts=contexts)

    banded = periodic_band_pool(
        random_candidates, periodic_band_edges(limits), now)
    if banded:
        band_ceiling, queue = banded
        if component_interval_blocked(
                ledger, "periodic", limits, now):
            return result("none", "component_interval",
                          component="periodic",
                          stage_hours=band_ceiling)
        queue = _text_before_vc(
            diversify_queue(queue, ledger, snapshot_by_id), config)
        if b2caps["periodic_blocked"]:
            return result("none", "hourly_cap",
                          component="periodic",
                          stage_hours=band_ceiling)
        if not components.random_gate(
                rng, limits["random_probability"]):
            return result("none", "random_gate",
                          component="periodic",
                          stage_hours=band_ceiling)
        targets, contexts = _wake_targets(
            queue, "periodic", pl_room, snapshot_by_id, config)
        return result(
            "reply", "random", component="periodic",
            stage_hours=band_ceiling, targets=targets,
            contexts=contexts)

    if pool:
        return result("none", "hourly_cap", component="recent",
                      stage_hours=recent_window)
    if selection_mode == "periodic":
        return result("none", "no_candidates")
    staged = longterm_band_pool(
        random_candidates, longterm_band_edges(limits), now)
    if staged and not b2caps["longterm_blocked"]:
        stage_start, queue = staged
        if component_interval_blocked(
                ledger, "longterm", limits, now):
            return result("none", "component_interval",
                          component="longterm",
                          stage_hours=stage_start)
        queue = _text_before_vc(
            diversify_queue(queue, ledger, snapshot_by_id), config)
        if components.random_gate(rng, limits["random_probability"]):
            targets, contexts = _wake_targets(
                queue, "longterm", pl_room, snapshot_by_id, config)
            return result(
                "reply", "random", component="longterm",
                stage_hours=stage_start, targets=targets,
                contexts=contexts)
    return result("none", "no_candidates")


BRIEF_TARGET_KEYS = (
    "id", "channel_id", "channel_name", "author_id", "author_name",
    "author_bot", "timestamp", "mentions_bot", "reply_to_bot",
    "reply_to_note", "reply_to_webhook", "reply_to_news_webhook",
    "message_type", "pin_to_bot", "pin_to_note",
    "pinned_message_id", "pinner_id", "pinner_name",
    "referenced_webhook_id", "reply_ping",
    "referenced_message_id", "is_thread",
    "parent_id", "parent_name", "scope", "webhook_id", "component",
    "forward_to_channel_id",
    "attachment_count", "embed_count", "sticker_count", "has_poll",
    "component_count",
    "attachments",
)


def brief_result(result):
    """Strip every message text from a decide() result."""
    out = dict(result)

    def brief_target(target):
        return components.metadata_projection(
            target, keys=BRIEF_TARGET_KEYS) if target else None

    def brief_context(ctx):
        if not ctx:
            return None
        ref = ctx.get("referenced_message")
        return {
            "referenced_message_id": (
                str(ref.get("id")) if ref
                else ctx.get("referenced_message_id")),
            "resolved": bool(ref),
        }

    if out.get("digest"):
        out["digest"] = {
            "candidate_id": out["digest"].get("candidate_id"),
            "message_ids": out["digest"].get("message_ids", []),
        }
    out["target"] = brief_target(out.get("target"))
    out["targets"] = [brief_target(t)
                      for t in out.get("targets") or []]
    out["context"] = brief_context(out.get("context"))
    out["contexts"] = [brief_context(c)
                       for c in out.get("contexts") or []]
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--now", default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--random-probability", type=float, default=None)
    parser.add_argument(
        "--selection-mode",
        choices=("all", "recent", "periodic", "longterm"),
        default="all",
        help="recent = response triggers + recent window pool "
             "only; periodic = periodic age bands only (youngest "
             "non-empty age band from periodic_band_edges_hours, "
             "oldest first within the band; no response/recent); "
             "longterm = 1-week-plus stages only")
    parser.add_argument("--brief", action="store_true",
                        help="metadata-only output (no message text)")
    parser.add_argument(
        "--exclude-ids", default="",
        help="comma-separated candidate ids rejected earlier in "
             "this judge phase (judgment/rejection loop; per-run "
             "only, never written to the ledger)")
    args = parser.parse_args()

    snapshot = load_json(args.snapshot)
    ledger = load_json(args.ledger)
    config = load_json(args.config) if args.config else {
        "bot_application_id": snapshot.get("bot_application_id", ""),
        "channels": [],
        "limits": {},
    }
    if not config.get("channels"):
        seen = []
        for msg in snapshot.get("messages", []):
            cid = str(msg.get("channel_id"))
            if cid not in seen:
                seen.append(cid)
        config["channels"] = [{"id": cid} for cid in seen]

    now = parse_ts(args.now) if args.now else datetime.now(timezone.utc)
    rng = random.Random(args.seed)
    excluded_ids = [x.strip() for x in args.exclude_ids.split(",")
                    if x.strip()]
    result = decide(
        snapshot, ledger, config, now, rng, args.random_probability,
        excluded_ids=excluded_ids,
        selection_mode=args.selection_mode
    )
    if args.brief:
        result = brief_result(result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
