#!/usr/bin/env python3
"""Reusable mechanical components for the Discord bunshin responder.

This module is the code-side boundary for the component design in
MODULES.md.  It is deliberately not an API server: the practical API
is a set of small Python functions plus ``component_api.py``, whose
JSON-in/JSON-out CLI makes each component callable and testable on
its own.

Design rules for this layer:

* Pure by default.  Functions here do not read files, write files,
  call the network, or consult credentials.  Stateful adapters live
  in ``component_api.py`` and name their side effects explicitly.
* Message text is not needed by the extraction/selection primitives.
  ``metadata_projection`` is the 1.1 boundary: callers can pass the
  result around without accidentally carrying message bodies.
* Existing scripts delegate to these primitives instead of keeping
  private copies of the same rule.  In particular select_target.py
  uses this module for human/role extraction, ledger exclusion,
  recent window pool, periodic age bands, consecutive state, and the
  random gate/choice.
"""

import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


API_VERSION = 1


def parse_ts(value):
    """Parse an ISO-8601 timestamp, accepting Discord's ``Z`` suffix."""
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _message_id(message):
    return str((message or {}).get("id") or "")


def metadata_projection(message, keys=None):
    """1.1 metadata extraction: return metadata, never message text.

    ``content`` and any embedded referenced-message body are removed
    even if a caller asks for them in ``keys``.  Attachment
    descriptors are metadata and are retained so the judge can call
    the attachment-analysis component later.
    """
    msg = message if isinstance(message, dict) else {}
    forbidden = {"content", "referenced_message"}
    if keys is None:
        return {
            key: value for key, value in msg.items()
            if key not in forbidden
        }
    return {
        key: msg[key] for key in keys
        if key in msg and key not in forbidden
    }


def is_human_message(message, bot_application_id=""):
    """1.21 human extraction.

    Bot posts, webhook posts, and the bunshin's own posts are never
    candidates.  A human reply *to* a webhook remains eligible and is
    classified by the response component.  Discord system messages
    (for example type 6, a pin notification authored by the human who
    pinned a bot post) are not human speech and must not become
    response triggers; only default (0) and reply (19) messages do.
    Older snapshots without message_type remain eligible.
    """
    msg = message if isinstance(message, dict) else {}
    if msg.get("author_bot") or msg.get("webhook_id"):
        return False
    message_type = msg.get("message_type")
    if message_type is not None and message_type not in (0, 19):
        return False
    return str(msg.get("author_id")) != str(bot_application_id or "")


def human_extract(messages, bot_application_id=""):
    """Return only human-authored messages, preserving input order."""
    return [
        msg for msg in (messages or [])
        if is_human_message(msg, bot_application_id)
    ]


def nonhuman_rejection_ids(messages, bot_application_id="",
                           target_channel_ids=None):
    """Ids human extraction drops that go to the 却下台帳 (B2).

    Scope decided 2026-12-08 06:57 JST (あ〜る delegated the range):
    record other bots' ordinary posts (author_bot, no webhook_id,
    type 0/19) in the configured target channels.  Excluded to keep
    the ledger from bloating: the bunshin's own posts (already in
    the replied ledger), webhook posts (news/note/fortune traffic,
    high volume, never candidates by construction) and Discord
    system messages (pin/join notifications; not speech).  What
    remains is exactly the non-human speech that human extraction
    judged and dropped, so the rejection ledger stays meaningful
    and near-zero growth (0 such messages in the 2026-12-08
    snapshot's target channels).
    """
    targets = ({str(c) for c in target_channel_ids}
               if target_channel_ids is not None else None)
    out = []
    for msg in messages or []:
        if not isinstance(msg, dict) or not msg.get("id"):
            continue
        if not msg.get("author_bot") or msg.get("webhook_id"):
            continue
        if str(msg.get("author_id")) == str(bot_application_id or ""):
            continue
        message_type = msg.get("message_type")
        if message_type is not None and message_type not in (0, 19):
            continue
        if targets is not None:
            home = str(msg.get("parent_id")
                       or msg.get("channel_id") or "")
            if home not in targets:
                continue
        out.append(str(msg["id"]))
    return out


def has_required_role(message, required_role_id):
    """1.22 role extraction for one random candidate.

    Missing ``author_roles`` is fail-closed.  Response triggers are
    exempt and therefore must not be passed through this filter.
    """
    if not required_role_id:
        return True
    msg = message if isinstance(message, dict) else {}
    author_roles = {str(role) for role in (msg.get("author_roles") or [])}
    return str(required_role_id) in author_roles


def role_extract(messages, required_role_id, exempt_ids=None):
    """Return role holders plus explicitly exempt message ids."""
    exempt = {str(x) for x in (exempt_ids or [])}
    return [
        msg for msg in (messages or [])
        if _message_id(msg) in exempt
        or has_required_role(msg, required_role_id)
    ]


def ledger_excluded_ids(ledger, excluded_ids=None):
    """B2 台帳照合: 却下/返信済/ノート済 with tag exceptions."""
    try:
        import third_structure
    except ImportError:
        ledger = ledger if isinstance(ledger, dict) else {}
        return (
            {str(x) for x in ledger.get("replied_message_ids", [])}
            | {str(x) for x in ledger.get("failed_message_ids", [])}
            | {str(x) for x in ledger.get("rejected_message_ids", [])}
            | {str(x) for x in (excluded_ids or [])}
        )
    return third_structure.ledger_excluded_ids_b2(ledger, excluded_ids)


def ledger_filter(messages, ledger, excluded_ids=None):
    """Split messages into (kept, excluded) by the ledger rule."""
    excluded = ledger_excluded_ids(ledger, excluded_ids)
    kept, dropped = [], []
    for msg in messages or []:
        if _message_id(msg) in excluded:
            dropped.append(msg)
        else:
            kept.append(msg)
    return kept, dropped


def recent_pool(candidates, window_hours, now):
    """Recent-component pool (redesign 2026-12-07 21:54 JST).

    The 1h-vs-3h truly-new diff is abolished: the ledger alone
    decides who is already replied to (ledger_filter runs before
    this), and every remaining random candidate younger than
    ``window_hours`` (default 3h, matching the periodic bands'
    first edge) is in the recent pool. ``candidates`` is an
    iterable of ``(timestamp, message)`` pairs; returns the
    messages, oldest first. A candidate exactly ``window_hours``
    old belongs to the periodic side, not here.
    """
    try:
        window = float(window_hours)
    except (TypeError, ValueError):
        window = 3
    now = parse_ts(now)
    pool = []
    for ts, msg in candidates or []:
        age_hours = (now - parse_ts(ts)).total_seconds() / 3600.0
        if 0 <= age_hours < window:
            pool.append((parse_ts(ts), msg))
    pool.sort(key=lambda pair: (pair[0], _message_id(pair[1])))
    return [msg for _ts, msg in pool]


def periodic_band_pool(candidates, edges, now):
    """Periodic age-band pool.

    ``candidates`` is an iterable of ``(timestamp, message)`` pairs.
    Bands are age intervals [edges[i], edges[i+1]) plus the final
    closed band.  The youngest non-empty band is the only pool and
    its queue is oldest-first.  Returns ``(upper_edge, queue)`` or
    ``None``.
    """
    edges = [float(edge) for edge in (edges or [])]
    if len(edges) < 2:
        return None
    now = parse_ts(now)
    by_band = {}
    for ts, msg in candidates or []:
        ts = parse_ts(ts)
        age_hours = (now - ts).total_seconds() / 3600.0
        # 最終辺（168h）ちょうどは長期側。定期は [edges[0], edges[-1])。
        if age_hours < edges[0] or age_hours >= edges[-1]:
            continue
        band = len(edges) - 2
        for i in range(len(edges) - 1):
            if edges[i] <= age_hours < edges[i + 1]:
                band = i
                break
        by_band.setdefault(band, []).append((ts, msg))
    if not by_band:
        return None
    band = min(by_band)
    queue = sorted(
        by_band[band],
        key=lambda pair: (pair[0], _message_id(pair[1])))
    upper = edges[band + 1]
    if upper.is_integer():
        upper = int(upper)
    return upper, queue


def longterm_band_pool(candidates, edges, now):
    """Long-term stage pool (長期コンポーネント, 2026-12-07 21:57 JST).

    ``edges`` are stage START ages in hours (default
    [168, 720, 2160, 4320, 8760] = 1週間/1カ月/3カ月/6カ月/1年).
    Stages are [edges[i], edges[i+1]) plus the final open-ended
    stage [edges[-1], infinity). The youngest non-empty stage is
    the only pool, oldest-first within it (same principle as the
    periodic bands). Returns ``(stage_start_hours, queue)`` or
    ``None``.
    """
    edges = [float(edge) for edge in (edges or [])]
    if not edges:
        return None
    now = parse_ts(now)
    by_stage = {}
    for ts, msg in candidates or []:
        ts = parse_ts(ts)
        age_hours = (now - ts).total_seconds() / 3600.0
        if age_hours < edges[0]:
            continue
        stage = len(edges) - 1
        for i in range(len(edges) - 1):
            if edges[i] <= age_hours < edges[i + 1]:
                stage = i
                break
        by_stage.setdefault(stage, []).append((ts, msg))
    if not by_stage:
        return None
    stage = min(by_stage)
    queue = sorted(
        by_stage[stage],
        key=lambda pair: (pair[0], _message_id(pair[1])))
    start = edges[stage]
    if start.is_integer():
        start = int(start)
    return start, queue


def home_channel_id(message):
    """Configured home channel: parent for threads, itself otherwise."""
    msg = message if isinstance(message, dict) else {}
    return str(
        msg.get("parent_id") if msg.get("is_thread")
        else msg.get("channel_id") or "")


def channel_kind(message, config_by_id):
    """Classify an actual posting channel as ``text`` or ``voice``."""
    configured = (config_by_id or {}).get(home_channel_id(message)) or {}
    return "voice" if str(configured.get("kind") or "text") == "voice" \
        else "text"


def consecutive_channel_states(snapshot, config, limits, now, bot_id,
                               ignore_message_ids=None):
    """11. consecutive-reply state per actual channel (metadata only)."""
    config = config or {}
    limits = limits or {}
    now = parse_ts(now)
    config_by_id = {
        str(channel.get("id")): channel
        for channel in config.get("channels", [])
        if isinstance(channel, dict)
    }
    try:
        limit = int(limits.get("max_consecutive_text_replies", 2))
    except (TypeError, ValueError):
        limit = 2
    ignore_ids = {str(x) for x in (ignore_message_ids or [])}
    grouped = {}
    for msg in (snapshot or {}).get("messages", []):
        if _message_id(msg) in ignore_ids:
            continue
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, TypeError, ValueError):
            continue
        if ts > now:
            continue
        grouped.setdefault(
            str(msg.get("channel_id") or ""), []).append((ts, msg))

    states = {}
    for channel_id, pairs in grouped.items():
        pairs.sort(key=lambda pair: (pair[0], _message_id(pair[1])))
        trailing = 0
        for _ts, msg in reversed(pairs):
            if bot_id and str(msg.get("author_id") or "") == str(bot_id):
                trailing += 1
            else:
                break
        latest = pairs[-1][1]
        kind = channel_kind(latest, config_by_id)
        states[channel_id] = {
            "channel_id": channel_id,
            "channel_name": latest.get("channel_name") or "",
            "is_thread": bool(latest.get("is_thread")),
            "parent_id": (
                str(latest["parent_id"])
                if latest.get("parent_id") else None),
            "parent_name": latest.get("parent_name"),
            "channel_kind": kind,
            "reply_target": home_channel_id(latest) in config_by_id,
            "trailing_bunshin_posts": trailing,
            "limit": limit if limit > 0 else None,
            "blocked": bool(
                kind == "text" and limit > 0 and trailing >= limit),
        }
    return states


def random_gate(rng, probability):
    """2. random gate.  Consumes exactly one ``rng.random()`` call."""
    return rng.random() < float(probability)


def random_gate_choice(rng, pool, probability):
    """2. random component: gate, then uniform choice if it passes.

    The RNG consumption order (gate first, choice second) is part of
    the compatibility contract with the pre-component implementation.
    Returns ``(passed, chosen_or_None)``.
    """
    if not random_gate(rng, probability):
        return False, None
    if not pool:
        return True, None
    return True, rng.choice(pool)


def seeded_random(seed=None):
    """Create the RNG used by JSON-facing component calls."""
    return random.Random(seed)


def utc_now():
    return datetime.now(timezone.utc)


def random_gate_choices(rng, pool, probability, count=1):
    """2. random component, multi-target form.

    Gate first (one ``rng.random()``), then up to ``count``
    distinct uniform choices without replacement. ``count`` is
    the configurable simultaneous-reply count
    (limits.recent_max_simultaneous_replies, default 1); with
    count=1 this consumes the RNG exactly like
    random_gate_choice. Returns ``(passed, [chosen, ...])``.
    """
    if not random_gate(rng, probability):
        return False, []
    pool = list(pool or [])
    try:
        count = int(count)
    except (TypeError, ValueError):
        count = 1
    count = max(0, min(count, len(pool)))
    if count == 0:
        return True, []
    if count == 1:
        return True, [rng.choice(pool)]
    return True, rng.sample(pool, count)


_VOICE_ID_RE = re.compile(r"(\d{5,})")


def _voice_event_time(embed, message):
    stamp = (embed or {}).get("timestamp") or \
        (message or {}).get("timestamp")
    try:
        return parse_ts(stamp)
    except (TypeError, ValueError):
        return None


def voice_join_events(snapshot, config, ledger, now,
                      queued_participant_ids=None):
    """VC参加挨拶の対象イベントを機械判定する。

    Carl-bot voice-log の実形式（2026-12-08確認）:
    joined は description ``**name** joined #channel``、changed は
    ``**Before:** ... / **+After:** #channel``、参加者IDは footer
    ``ID: ...``、名前は embed author。対象VCへの参加・移動だけを
    返し、退出・他VC・bot・古いイベント・台帳済み・クールダウン中
    は返さない。参加者のbot判定がsnapshotで解決できない場合は
    botへ挨拶しないため fail-closed。
    """
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    config = config if isinstance(config, dict) else {}
    cfg = config.get("voice_greeting") or {}
    if not cfg.get("enabled", True):
        return []
    source_id = str(cfg.get("source_channel_id") or "")
    source_name = str(cfg.get("source_channel_name") or "voice-log")
    target_name = str(cfg.get("target_voice_channel_name") or "")
    max_age = float(cfg.get("max_event_age_minutes", 15)) * 60
    cooldown = float(cfg.get("cooldown_minutes", 120)) * 60
    bot_id = str(config.get("bot_application_id") or "")
    participants = snapshot.get("voice_participants") or {}
    authors = {}
    for msg in snapshot.get("messages") or []:
        if isinstance(msg, dict) and msg.get("author_id"):
            authors[str(msg["author_id"])] = msg
    ledger = ledger if isinstance(ledger, dict) else {}
    done = {str(x) for x in ledger.get("replied_message_ids", [])}
    done |= {str(x) for x in ledger.get("failed_message_ids", [])}
    queued = {str(x) for x in (queued_participant_ids or [])}
    last_greeted = {}
    for post in ledger.get("posts", []):
        pid = str(post.get("vc_participant_id") or "")
        if not pid:
            continue
        try:
            posted = parse_ts(post.get("posted_at"))
        except (TypeError, ValueError):
            continue
        if pid not in last_greeted or posted > last_greeted[pid]:
            last_greeted[pid] = posted
    events = []
    seen_participants = set()
    for msg in snapshot.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        if source_id:
            if str(msg.get("channel_id") or "") != source_id:
                continue
        elif msg.get("channel_name") != source_name:
            continue
        for embed in msg.get("embeds") or []:
            if not isinstance(embed, dict):
                continue
            title = str(embed.get("title") or "").lower()
            description = str(embed.get("description") or "")
            if "joined voice" in title:
                destination = description
            elif "changed voice" in title:
                after = [line for line in description.splitlines()
                         if "after" in line.lower()]
                destination = after[0] if after else ""
            else:
                continue
            if target_name and target_name not in destination:
                continue
            footer = str((embed.get("footer") or {}).get("text")
                         or "")
            match = _VOICE_ID_RE.search(footer)
            if not match:
                continue
            participant_id = match.group(1)
            if participant_id == bot_id or \
                    participant_id in seen_participants or \
                    participant_id in queued:
                continue
            info = participants.get(participant_id)
            if info is None and participant_id in authors:
                author = authors[participant_id]
                info = {"name": author.get("author_name", ""),
                        "bot": bool(author.get("author_bot"))}
            if not isinstance(info, dict) or info.get("bot"):
                continue
            event_at = _voice_event_time(embed, msg)
            if event_at is None:
                continue
            age = (now - event_at).total_seconds()
            if age < -60 or age > max_age:
                continue
            event_id = f"{msg.get('id')}-{participant_id}"
            if event_id in done:
                continue
            greeted = last_greeted.get(participant_id)
            if greeted is not None and \
                    (now - greeted).total_seconds() < cooldown:
                continue
            name = str((embed.get("author") or {}).get("name")
                       or info.get("name") or "みんな")
            name = re.sub(r"#\d{4}$", "", name).strip() or "みんな"
            seen_participants.add(participant_id)
            events.append({
                "event_id": event_id,
                "message_id": str(msg.get("id") or ""),
                "participant_id": participant_id,
                "participant_name": name,
                "event_at": event_at.isoformat(),
                "channel_id": str(
                    cfg.get("target_channel_id") or ""),
            })
    return events


def voice_greeting_text(event):
    """るる口調のVC参加挨拶（決定的に言い回しを変える）。"""
    name = str((event or {}).get("participant_name") or "みんな")
    variants = (
        f"{name}、いらっしゃい！るるだよ、よろしくね",
        f"やっほ、{name}！るるもいるよ、ゆっくりしてってね",
        f"{name}、来てくれたんだね。るるだよ、よろしく！",
    )
    seed = sum(str((event or {}).get("event_id") or "").encode())
    return variants[seed % len(variants)]
