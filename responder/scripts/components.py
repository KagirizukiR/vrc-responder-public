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
  recent comparison, periodic age bands, consecutive state, and the
  random gate/choice.
"""

import random
from datetime import datetime, timedelta, timezone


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
    classified by the response component.
    """
    msg = message if isinstance(message, dict) else {}
    if msg.get("author_bot") or msg.get("webhook_id"):
        return False
    return str(msg.get("author_id")) != str(bot_application_id or "")


def human_extract(messages, bot_application_id=""):
    """Return only human-authored messages, preserving input order."""
    return [
        msg for msg in (messages or [])
        if is_human_message(msg, bot_application_id)
    ]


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
    """1.3 ledger reference: ids that must drop out of candidacy."""
    ledger = ledger if isinstance(ledger, dict) else {}
    return (
        {str(x) for x in ledger.get("replied_message_ids", [])}
        | {str(x) for x in ledger.get("failed_message_ids", [])}
        | {str(x) for x in (excluded_ids or [])}
    )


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


def recent_reference_ids(log, limits, now, snapshot_id=None):
    """1.521/1.54 reference set from the recent metadata log.

    Entries first recorded from the current snapshot are excluded so
    repeated selection in one judge phase does not move the baseline.
    """
    limits = limits or {}
    try:
        reference_hours = float(limits.get("recent_reference_hours", 3))
    except (TypeError, ValueError):
        reference_hours = 3
    now = parse_ts(now)
    cutoff = now - timedelta(hours=reference_hours)
    ids = set()
    for entry in (log or {}).get("entries", []):
        if snapshot_id and str(
                entry.get("first_seen_snapshot") or "") == str(snapshot_id):
            continue
        try:
            ts = parse_ts(entry["timestamp"])
        except (KeyError, TypeError, ValueError):
            continue
        if cutoff <= ts <= now:
            ids.add(str(entry.get("id")))
    return ids


def truly_new_recent_ids(entries, reference_ids):
    """1.54 comparison: searched ids absent from the reference set."""
    reference = {str(x) for x in (reference_ids or [])}
    return {
        str(entry["id"]) for entry in (entries or [])
        if str(entry.get("id")) not in reference
    }


def updated_recent_log(log, entries, now, snapshot_id):
    """Pure form of 1.521 recent-metadata saving.

    Returns ``(new_log, changed)`` and never writes a file.  Existing
    ids keep their first-seen record; entries are never deleted, so
    older entries remain the past log for 1.522.
    """
    now = parse_ts(now)
    by_id = {
        str(entry.get("id")): dict(entry)
        for entry in (log or {}).get("entries", [])
        if isinstance(entry, dict)
    }
    changed = False
    for entry in entries or []:
        mid = str(entry["id"])
        if mid in by_id:
            continue
        saved = dict(entry)
        saved["first_seen_at"] = now.isoformat()
        saved["first_seen_snapshot"] = snapshot_id or ""
        by_id[mid] = saved
        changed = True
    new_log = {
        "version": 1,
        "entries": sorted(
            by_id.values(),
            key=lambda e: (e.get("timestamp") or "", str(e.get("id")))),
    }
    return new_log, changed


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
        if age_hours < edges[0] or age_hours > edges[-1]:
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
