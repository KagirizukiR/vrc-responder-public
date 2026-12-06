#!/usr/bin/env python3
"""Choose at most one reply target from a snapshot (Muse worker side).

Pure decision logic, no network, no credentials. The worker agent runs
this, and if a target is chosen, writes the actual reply text itself
(in あ〜る's bunshin-like casual tone) and queues it with
make_outbox.py.

Rules (fixed spec, decided 2026-12-05; lookback revised 2026-12-05
23:45 JST):
  * target channels only (responder/config.json in the repo). The
    日記！ channel was excluded 2026-12-05 (archive-heavy) but was
    added back 2026-12-07 03:29 JST (あ〜る) with archive-preserving
    handling: a reply to a 日記！ message is never posted in place;
    it is forwarded into ざつだん！ with the target message URL (the
    config channel entry carries reply_via_forward_channel_id, the
    decision target is annotated forward_to_channel_id, and
    post_reply.py posts plain into the forward channel). It counts
    as a normal reply for ledger dedupe and the random caps, but is
    exempt from the consecutive-reply limit (あ〜る 2026-12-07
    03:30 JST, like response-module transfers): 日記 candidates are
    never excluded by that rule and a forwarded diary reply landed
    in ざつだん！ is not counted in the trailing run. 部室（別ゲー部）
    (forum, 1541829247629533324) was added the same day; its threads
    are reply targets exactly like ラウンジ threads.
  * human messages only: bot authors (including this bot itself) are
    never candidates
  * required role (spec change 2026-12-05 23:57 JST, corrected
    23:58 JST): if the config carries required_role with an id (the
    認証持ち role), a RANDOM candidate's author must hold that role
    id in the message's author_roles (populated by fetch_messages.py
    from the Discord member data). A message with no author_roles
    data is treated as not holding the role (fail-closed).
    MENTIONS are the exception (あ〜る correction 23:58): a mention
    from any human (non-bot) author is a confirmed trigger regardless
    of roles, so mention messages bypass the role filter entirely.
  * mention scan (spec change 2026-12-06 01:51 JST): mentions are
    answered in ANY channel the bot can read, not just the targets.
    fetch_messages.py tags messages "scope": "reply" for the target
    channels and "scope": "mention_scan" for every other readable
    guild channel. MENTION candidates are therefore collected from
    the whole snapshot (any scope, any channel present in it), while
    RANDOM candidates still come only from the reply targets
    (scope "reply", or -- for snapshots taken before scopes existed --
    a target channel id) and still require the role above. A target
    recorded in the ledger's failed_message_ids (permanent post
    failure, see post_reply.py) is excluded like an already-replied
    one, so a channel the bot cannot post to is never retried.
  * threads (spec change 2026-12-06 03:12 JST): fetch_messages.py
    also fetches thread messages (active threads guild-wide, plus
    archived public threads). A thread message carries is_thread
    and parent_id/parent_name. MENTION candidates include thread
    messages from any thread (the reply is posted into the thread
    itself, whose id is the message's channel_id). RANDOM
    candidates include thread messages only when the thread's
    parent is a reply target (scope "reply" -- e.g. threads under
    the forum target ラウンジ, added as the 6th reply target on
    2026-12-06); the required-role filter applies to them as usual.
  * a message id already in the ledger is never chosen again
    (duplicate prevention). A human message that *replies to* one of
    the bot's posts is a new message id, so it stays eligible (chains
    are allowed)
  * recent / periodic split (1.3 series, spec 2026-12-06 09:13
    JST, あ〜る): response-module triggers are first. Next, the
    recent component searches only the eight configured channels
    (1.31) for candidate metadata from the last hour (1.32), after
    human extraction (1.1) and role extraction (1.2). That
    metadata (never message text) is saved in
    responder/recent/metadata_log.json (1.33), retained as past
    log, and compared with the past three hours (1.34): an id
    absent from the reference window is truly new, while an edit
    keeps the same id and is not new. Response triggers are not
    saved into this seen baseline. Truly-new random candidates
    form the recent pool. If there are none, or the recent cap is
    full, selection falls back to the periodic component.
  * periodic age bands (corrected spec 2026-12-07 02:16 JST,
    あ〜る; supersedes the flat oldest-first queue briefly adopted
    at 02:12 the same night and, before it, the staged lookback of
    2026-12-05/06): periodic candidates are grouped by AGE into
    bands whose edges are limits.periodic_band_edges_hours
    (default [4, 6, 12, 24, 72, 168] hours -- the abolished staged
    lookback's steps [3, 6, 12, 24, 72, 168] re-read with the
    start moved to 4h and the direction flipped to age, i.e.
    toward older posts). The bands are ages [4,6), [6,12),
    [12,24), [24,72) and [72,168]. The YOUNGEST band containing
    at least one candidate is the only periodic pool; selection
    expands one band older only when every younger band is
    empty. Within the chosen band the OLDEST candidate is picked
    first (timestamp, then message id). Candidates younger than
    the first edge (4h) are not yet periodic-eligible, and
    nothing older than the last edge (168h = 7 days) is
    eligible. The decision's stage_hours reports the chosen
    band's upper edge. Truly-new recent candidates are not also
    periodic candidates in the same judge phase; once seen, a
    rejected or unchosen recent candidate can resurface through
    the periodic pool later. The old stage boundaries also
    survive as the stage_hours reporting value for mentions /
    the snapshot index.
  * hourly caps (recent/periodic split 2026-12-06 09:13 JST;
    raised 2026-12-07 02:12 JST, あ〜る):
    recent 30/hour, periodic 10/hour, combined 40/hour. Caps apply
    ONLY to automatic (random) replies, both counting and
    blocking. A mention/response trigger is answered even when
    every random cap is full. What counts is defined by the
    shared accounting module (responder/scripts/cap_accounting.py
    in the repo, also used by post_reply.py): a random reply
    delivered normally, exactly once, consumes 1 from its
    component and the combined total. Legacy random posts without
    component attribution count as periodic. Mentions, failsafe
    resends, unposted/failed items consume 0, and if a target was
    ever posted twice (duplicate-send incident), ALL of its posts
    consume 0.
  * cooldown (spec change 2026-12-06 00:14 JST; clock redefined
    2026-12-06 03:02 JST; ABOLISHED 2026-12-06 04:15 JST): while
    it existed, the cooldown applied ONLY to automatic (random)
    replies, measured from the last COUNTED random post. It no
    longer exists: config limits.cooldown_minutes is 0 and the
    cooldown check below only runs when that value is > 0, so no
    interval between random replies can block a decision.
  * reply context (spec change 2026-12-06 00:15 JST): when the chosen
    target is itself a reply to another message, the result carries a
    "context" object with the referenced (original) message's author
    and content, so the worker agent writing the reply text can read
    the original message, not just the reply that mentioned the bot.
    The context comes from the snapshot message's embedded
    "referenced_message" (populated by fetch_messages.py from the
    Discord payload, with a single-message fetch fallback), or from
    another message in the same snapshot with that id. Target
    selection itself is unchanged.
  * ping-less replies to the bot (spec change 2026-12-06 03:27
    JST): a reply addressed to one of the bot's own posts counts
    as a mention even when it carries no mention ping (Discord
    omits the ping when the sender's "mention on reply" setting is
    off). fetch_messages.py flags such messages "reply_to_bot",
    and replies to the bunshin's webhook notes in
    分身ちゃんのノート as "reply_to_note" (matched narrowly by
    that channel + the notes webhook_id in config, so replies to
    other webhook posts -- news pipeline posts etc. -- never
    qualify). Both are mention-class in every respect (confirmed
    trigger, role-filter bypass, cap/cooldown exempt, collected
    from any scope), exactly like pinged mentions. The decision's
    reason stays "mention"; the output adds "mention_kind"
    ("mention" | "reply_to_bot" | "reply_to_note" |
    "reply_to_webhook") and flags on the target, so the breakdown
    stays traceable. Replies to Muse news/function webhook posts
    (note excluded) are response-module triggers too and carry
    transfer_required=true so the cron also queues a notice with
    message URLs to ざつだん！; that notice is outside the hourly
    cap and consecutive-reply limit. Exception (あ〜る 2026-12-06
    12:22 JST): a content-less webhook reply (no text and no
    attachment/embed/sticker/poll/component) is answered in place
    only -- transfer_required=false and
    suppress_forward_fallback=true, so the poster also skips its
    ざつだん！ forward fallback if the in-place post is refused.
    When a snapshot predates the flags, the kind is derived from
    the embedded referenced_message, or from the referenced
    message found in the same snapshot; a reference that resolves
    neither way (original deleted) cannot be detected -- the same
    limitation as the reply context above.
  * image posts (spec change 2026-12-06 23:49 JST, あ〜る):
    fetch_messages.py records each message's "attachments"
    (url / content_type / filename). A message carrying an image
    attachment is a candidate even with empty text (random pool
    included; other text-less payloads stay excluded there), and
    the chosen target carries its image descriptors in full and
    in --brief output. The judge phase downloads the image and
    actually views it, then chooses the response shape: a text
    reply, a reaction only, or both. A reaction is queued as an
    outbox kind="reaction" item (see make_outbox.py /
    post_reply.py): at most one per message, deduped by the
    ledger's reacted_message_ids, and it consumes NOTHING from
    the recent/periodic/combined reply caps (it posts no message
    and is not a reply; cap_accounting counts kind="reply" only).
    The emoji is the judge's choice: a unicode emoji, or a guild
    custom emoji ("name:id") from the snapshot's guild_emojis.
  * otherwise: with probability random_probability, pick one candidate
    uniformly at random from the recent pool (the periodic pool is
    NOT random: it is the youngest non-empty age band above, oldest
    first within the band); with the remaining
    probability, reply to nothing (0 replies is a normal outcome).
    random_probability is 1.0 since 2026-12-06 00:06 JST (あ〜る:
    no extra randomness; the cooldown and hourly cap control the
    frequency), so an eligible candidate always gets a reply and the
    gate only silences when explicitly overridden below 1.0

  * consecutive-reply limit (spec change 2026-12-06 06:31 JST,
    あ〜る; this supersedes the earlier "record as a candidate
    only" decision): in a TEXT channel (threads under the forum
    target ラウンジ count as text, judged per thread), random
    candidates are excluded while the channel's latest messages
    end with two or more consecutive posts by this bot, so a
    random reply never becomes a third consecutive bot post.
    Exclusion happens during candidate collection, before the
    periodic age bands, so selection naturally falls back to another
    text channel or to the voice channel. The VOICE channel
    (りびんぐ＆寝室 VC text chat) has no consecutive limit and
    is the unrestricted fallback. A human message after the bot
    posts resets the trailing count. MENTIONS are exempt, exactly
    like the role filter and hourly cap.

  * two-stage reading (spec change 2026-12-06 04:24 JST, あ〜る):
    the worker agent no longer reads a whole snapshot (about 2,700
    messages with full text -- the bulk of the judge phase's token
    cost). snapshot_scan.py (same directory) provides an index
    mode (metadata-only candidate index, NO message text) and a
    detail mode (full text + context pack for ONE message id,
    recorded in a read ledger so nothing is ever read twice).
    Candidate collection lives in collect_candidates() below and
    is shared by decide() and snapshot_scan.py, so the index can
    never drift from the decision rules. This script's --brief
    flag fits the same flow: the decision JSON keeps only the
    target's metadata (no content, no context text), and the
    agent fetches the full text via the detail mode.

Usage:
  select_target.py --snapshot SNAP.json --ledger LEDGER.json \
      [--config CONFIG.json] [--now ISO] [--seed N] \
      [--random-probability P] [--brief]
Prints one JSON object: {"decision": "reply"|"none", "reason": ...,
                         "mention_kind": "mention"|"reply_to_bot"|
                             "reply_to_note"|null,
                         "stage_hours": <stage used>|null,
                         "target": {...}|null,
                         "context": {"referenced_message": {...}}|null}
With --brief, "target" is metadata only (no "content") and
"context" is reduced to {"referenced_message_id": ...,
"resolved": bool} -- no message text anywhere in the output.
"""

import argparse
import importlib.util
import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone


def _load_cap_accounting():
    """Load the shared cap-accounting module from the repo checkout.

    The module (responder/scripts/cap_accounting.py) is the single
    source of truth for cap/cooldown accounting and is also imported
    by post_reply.py on the Actions side. This script runs only on
    the Muse VM, where the repo lives at ~/workspace/vrc-news-
    discord (override with the RESPONDER_REPO environment variable).
    Failing to load it is a hard error: silently falling back to a
    local copy of the rules is exactly the divergence this module
    exists to prevent.
    """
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

DEFAULT_LIMITS = {
    # Fallbacks only; responder/config.json limits are the source
    # of truth and override these (recent/periodic split
    # 2026-12-06 09:13 JST; caps raised 2026-12-07 02:12 JST,
    # あ〜る: recent 30/hour, periodic 10/hour, combined 40/hour;
    # cooldown remains abolished).
    "recent_search_hours": 1,
    "recent_reference_hours": 3,
    "recent_max_posts_per_hour": 30,
    "periodic_max_posts_per_hour": 10,
    "combined_max_posts_per_hour": 40,
    "cooldown_minutes": 0,
    # Periodic age bands (corrected spec 2026-12-07 02:16 JST,
    # あ〜る): band edges in hours of age. The youngest band with
    # a candidate is the pool (expanding one band older at a
    # time); within the band the oldest candidate is picked
    # first. periodic_min_age_hours is the first edge, kept as a
    # fallback for deriving the edges when the list is absent.
    "periodic_min_age_hours": 4,
    "periodic_band_edges_hours": [4, 6, 12, 24, 72, 168],
    # Random gate probability. Set to 1.0 (always passes) on
    # 2026-12-06 00:06 JST at あ〜る's direction: he does not want
    # extra randomness; frequency is controlled by the cooldown and
    # the hourly cap instead. Which recent candidate is picked stays
    # a uniform random choice from the recent pool (the periodic
    # pool is a band pool, not a random choice).
    "random_probability": 1.0,
    # Consecutive-reply limit for text channels (spec 2026-12-06
    # 06:31 JST, あ〜る): at most two consecutive bot posts; while
    # a text channel already ends with this many, its random
    # candidates are excluded. Voice channels are unrestricted.
    # responder/config.json limits override this fallback.
    "max_consecutive_text_replies": 2,
}

# Stage boundaries (hours). The staged lookback is abolished,
# but these steps are re-read as the periodic AGE BAND edges
# (corrected spec 2026-12-07 02:16 JST, あ〜る): the start moves
# from 3h to 4h and the direction flips to age, giving the
# default band edges [4, 6, 12, 24, 72, 168] (see
# periodic_band_edges()). They also remain (a) the candidate
# eligibility bound -- nothing older than the largest boundary
# (168h = 7 days) is ever a candidate -- and (b) the stage_hours
# reporting value for mention decisions and for
# snapshot_scan.py's index display.
STAGE_BOUNDARIES_HOURS = [3, 6, 12, 24, 72, 168]


def parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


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
    """Image attachments of a message (spec 2026-12-06 23:49 JST).

    fetch_messages.py records an "attachments" list (url /
    content_type / filename) per message. An attachment counts as
    an image when Discord reports an image/* content_type, or --
    for snapshots/payloads without one -- when the filename ends
    in a known image extension. Returns the matching descriptors
    (possibly empty); the judge phase downloads the first image
    and actually looks at it before reacting.
    """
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
    """Return the reply context for a target message, or None.

    If the target is a reply to another message, the worker agent needs
    the original message as context. Prefer the embedded
    referenced_message (fetch side); fall back to a message with the
    referenced id in the same snapshot. An unresolved reference is
    reported as such instead of being silently dropped.
    """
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
    """True if a referenced-message dict is one of the bunshin's
    webhook notes (that channel AND that webhook; deliberately
    narrow, see the docstring's 2026-12-06 03:27 bullet). Works
    both for an embedded referenced_message and for a full message
    found in the snapshot -- both carry channel_id + webhook_id.
    """
    return bool(
        notes_channel_id and notes_webhook_id
        and isinstance(ref, dict)
        and str(ref.get("channel_id") or "") == notes_channel_id
        and ref.get("webhook_id")
        and str(ref["webhook_id"]) == notes_webhook_id
    )


def _is_news_webhook_reply(msg, ref, news_webhook_channel_ids):
    """True for a reply to a Muse news/function webhook post.

    Note replies are handled separately and never transfer. The
    management channel id is recorded in config
    news_webhook_channel_ids and classified by channel id, like
    the other news/function channels. Other guild webhooks are
    not response triggers.
    """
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
    return str(msg.get("parent_id") if msg.get("is_thread")
               else msg.get("channel_id") or "")


def _channel_kind(msg, config_by_id):
    """Classify an actual posting channel as "text" or "voice".

    The configured kind of the home channel decides, with two
    adjustments: a thread under a forum/container target (ラウンジ)
    is a text channel judged per thread, and any other thread
    inherits its parent's kind. Unknown channels default to text.
    """
    configured = config_by_id.get(_home_channel_id(msg)) or {}
    kind = str(configured.get("kind") or "text")
    if kind == "voice":
        return "voice"
    return "text"


def consecutive_channel_states(snapshot, config, limits, now, bot_id,
                               ignore_message_ids=None):
    """Trailing consecutive bot-post count per actual channel.

    Returns {channel_id: state} where state carries metadata only
    (no message text): channel/parent identity, channel_kind
    ("text"|"voice"), reply_target, trailing_bunshin_posts, the
    configured limit, and blocked (True only for a text channel
    already ending with at least `limit` consecutive posts by
    this bot). Voice channels are never blocked. Only messages
    at or before `now` count; any non-bot message (human, other
    bot, webhook) breaks the trailing run.
    """
    config_by_id = {
        str(c.get("id")): c for c in config.get("channels", [])
    }
    try:
        limit = int(limits.get("max_consecutive_text_replies", 2))
    except (TypeError, ValueError):
        limit = 2
    ignore_ids = {str(x) for x in (ignore_message_ids or [])}
    grouped = {}
    for msg in snapshot.get("messages", []):
        if str(msg.get("id")) in ignore_ids:
            # A forwarded 日記！ reply landed in ざつだん！ is not
            # counted in the consecutive trailing run (あ〜る
            # 2026-12-07 03:30 JST); it neither extends nor breaks
            # the run, so it is dropped from the sequence entirely.
            continue
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, ValueError):
            continue
        if ts > now:
            continue
        grouped.setdefault(str(msg.get("channel_id") or ""),
                           []).append((ts, msg))

    states = {}
    for channel_id, pairs in grouped.items():
        pairs.sort(key=lambda p: (p[0], str(p[1].get("id"))))
        trailing = 0
        for _ts, msg in reversed(pairs):
            if bot_id and str(msg.get("author_id") or "") == bot_id:
                trailing += 1
            else:
                break
        latest = pairs[-1][1]
        kind = _channel_kind(latest, config_by_id)
        states[channel_id] = {
            "channel_id": channel_id,
            "channel_name": latest.get("channel_name") or "",
            "is_thread": bool(latest.get("is_thread")),
            "parent_id": (str(latest["parent_id"])
                          if latest.get("parent_id") else None),
            "parent_name": latest.get("parent_name"),
            "channel_kind": kind,
            "reply_target": _home_channel_id(latest) in config_by_id,
            "trailing_bunshin_posts": trailing,
            "limit": limit if limit > 0 else None,
            "blocked": bool(
                kind == "text" and limit > 0 and trailing >= limit),
        }
    return states


def _is_human_message(msg, bot_application_id):
    """1.1 human extraction: only human-authored messages remain.

    Bot posts, webhook posts, and the bunshin's own posts are never
    candidates. This applies to random and response-module
    candidates alike; a human reply *to* a webhook remains eligible
    and is classified by mention_kind() below.
    """
    if msg.get("author_bot") or msg.get("webhook_id"):
        return False
    return str(msg.get("author_id")) != str(bot_application_id or "")


def _has_required_role(msg, required_role_id):
    """1.2 role extraction for random candidates.

    Missing author_roles is fail-closed. Response-module triggers
    bypass this component entirely.
    """
    if not required_role_id:
        return True
    author_roles = {str(r) for r in (msg.get("author_roles") or [])}
    return required_role_id in author_roles


def default_recent_log_path():
    """Repo path of the 1.33 recent-metadata log."""
    repo = os.environ.get(
        "RESPONDER_REPO",
        os.path.expanduser("~/workspace/vrc-news-discord"))
    return os.path.join(repo, "responder", "recent",
                        "metadata_log.json")


def snapshot_identity(snapshot):
    """Stable identity for one judge phase's snapshot."""
    return str(snapshot.get("fetched_at")
               or snapshot.get("snapshot_id") or "")


def recent_metadata_entries(snapshot, config, limits, now):
    """1.31/1.32 + 1.1/1.2: recent candidate metadata, no text.

    Only the eight configured channels (threads inherit their
    parent), only the last recent_search_hours, only human
    role-holders, and never response-module triggers. Ledger and
    consecutive-reply state deliberately do not filter this
    baseline: a candidate blocked or rejected as recent is seen
    as recent and may later resurface as periodic.
    """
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
        search_hours = float(limits.get("recent_search_hours", 1))
    except (TypeError, ValueError):
        search_hours = 1
    search_start = now - timedelta(hours=search_hours)
    entries = []
    for msg in snapshot.get("messages", []):
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, ValueError):
            continue
        if ts < search_start or ts > now:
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
            # Text-less posts stay out of the recent baseline,
            # except image posts (spec 2026-12-06 23:49 JST):
            # the woken judge views the image before reacting.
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


def load_recent_log(path):
    """Load the 1.33 log. A corrupt log is a hard error: silently
    resetting it would re-detect the whole last hour as new."""
    if not path or not os.path.exists(path):
        return {"version": 1, "entries": []}
    data = load_json(path)
    if not isinstance(data, dict) or not isinstance(
            data.get("entries"), list):
        raise ValueError(f"invalid recent metadata log: {path}")
    return data


def recent_reference_ids(log, limits, now, snapshot_id=None):
    """1.34 reference set: ids saved from the past reference window.

    Entries first recorded from the current snapshot are excluded,
    so the judgment/rejection loop can call selection repeatedly
    for one judge phase without the baseline moving under it.
    """
    try:
        reference_hours = float(
            limits.get("recent_reference_hours", 3))
    except (TypeError, ValueError):
        reference_hours = 3
    cutoff = now - timedelta(hours=reference_hours)
    ids = set()
    for entry in (log or {}).get("entries", []):
        if snapshot_id and str(
                entry.get("first_seen_snapshot") or "") == snapshot_id:
            continue
        try:
            ts = parse_ts(entry["timestamp"])
        except (KeyError, TypeError, ValueError):
            continue
        if cutoff <= ts <= now:
            ids.add(str(entry.get("id")))
    return ids


def truly_new_recent_ids(entries, reference_ids):
    """1.34 comparison: searched ids absent from the reference set.
    An edited message keeps its id, so it is never truly new."""
    reference = {str(x) for x in (reference_ids or [])}
    return {str(e["id"]) for e in entries
            if str(e["id"]) not in reference}


def update_recent_log(path, entries, now, snapshot_id):
    """Persist searched metadata once per judge phase.

    Existing ids keep their first-seen record; entries are never
    deleted, so older entries remain the past log while only the
    reference window is used for comparison.
    """
    log = load_recent_log(path)
    by_id = {str(e.get("id")): e for e in log.get("entries", [])}
    changed = False
    for entry in entries:
        mid = str(entry["id"])
        if mid in by_id:
            continue
        saved = dict(entry)
        saved["first_seen_at"] = now.isoformat()
        saved["first_seen_snapshot"] = snapshot_id or ""
        by_id[mid] = saved
        changed = True
    if not changed and os.path.exists(path):
        return False
    log = {
        "version": 1,
        "entries": sorted(
            by_id.values(),
            key=lambda e: (e.get("timestamp") or "",
                           str(e.get("id")))),
    }
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(log, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)
    return True


def collect_candidates(snapshot, ledger, config, limits, now,
                       excluded_ids=None):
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
    # Mention-class identities (spec 2026-12-06 03:27): the bot's
    # own id for reply_to_bot detection, and the notes channel +
    # webhook ids for reply_to_note detection.
    bot_id = str(config.get("bot_application_id")
                 or snapshot.get("bot_application_id") or "")
    notes_cfg = config.get("notes") or {}
    notes_channel_id = str(notes_cfg.get("channel_id") or "")
    notes_webhook_id = str(notes_cfg.get("webhook_id") or "")
    config_by_id = {
        str(c.get("id")): c for c in config.get("channels", [])
    }
    forwarded_bot_ids = {
        str(post.get("bot_message_id"))
        for post in ledger.get("posts", [])
        if post.get("forward_to_channel_id")
        and post.get("bot_message_id")
    }
    channel_states = consecutive_channel_states(
        snapshot, config, limits, now, bot_id,
        ignore_message_ids=forwarded_bot_ids)
    kinds = {}

    replied = {str(x) for x in ledger.get("replied_message_ids", [])}
    # Targets whose post failed permanently (post_reply.py records
    # them) are excluded exactly like already-replied ones.
    ledger_excluded = replied | {
        str(x) for x in ledger.get("failed_message_ids", [])
    }
    # excluded_ids is the judgment/rejection loop's per-run
    # exclusion set: rejected candidates are dropped only for this
    # judge phase, never written to the ledger, and may resurface
    # in a later poll.
    rejected_ids = {str(x) for x in (excluded_ids or [])}
    required_role_id = str(
        (config.get("required_role") or {}).get("id") or ""
    )
    max_start = now - timedelta(hours=stages[-1])
    empty_cutoff_raw = (config.get("response_module") or {}).get(
        "empty_content_trigger_cutoff")
    try:
        empty_content_cutoff = (
            parse_ts(empty_cutoff_raw) if empty_cutoff_raw else None)
    except (TypeError, ValueError, AttributeError):
        empty_content_cutoff = None
    candidates = []
    for msg in snapshot.get("messages", []):
        # 1. Metadata acquisition has already supplied the snapshot
        # index/flags. Classify response-module triggers from that
        # metadata so 1.2 can apply only to random candidates.
        kind = mention_kind(
            msg, snapshot_by_id, bot_id, notes_channel_id,
            notes_webhook_id,
            (config.get("response_module") or {}).get(
                "news_webhook_channel_ids"))
        # 1.1 Human extraction: Bot/webhook/self posts never become
        # candidates, including response-module candidates. A human
        # reply to a webhook passes here and is handled by kind.
        if not _is_human_message(
                msg, config.get("bot_application_id", "")):
            continue
        # 1.2 Role extraction: random candidates only. Mention /
        # reply triggers from the response module are role-exempt.
        if kind is None and not _has_required_role(
                msg, required_role_id):
            continue
        # 1.5 Ledger reference: replied/permanently failed targets
        # drop out. Per-run judgment rejections drop out here too,
        # without being written to the ledger.
        if str(msg.get("id")) in ledger_excluded | rejected_ids:
            continue
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        if ts < max_start or ts > now:
            continue
        if not (msg.get("content") or "").strip():
            # Random candidates still need text -- with one
            # exception (spec 2026-12-06 23:49 JST, あ〜る): an
            # image-only post is a valid random candidate, because
            # the judge phase downloads and actually views the
            # image and can answer with a reaction (which consumes
            # no reply cap) and/or a text reply. Other text-less
            # payloads (embed-only, sticker-only) stay excluded
            # from the random pool. A response-module trigger is
            # not dropped solely for empty text either: it may
            # carry attachments/embeds/stickers, and detail shows
            # that metadata. Empty-content triggers from before
            # the feedback-intake cutoff are historical backlog
            # (recorded in the feedback log), not reply candidates,
            # so enabling this cannot cause a reply flood.
            if kind is None and not has_image_attachment(msg):
                continue
            # The backlog cutoff guards response-module triggers
            # only; a random image candidate's eligibility is set
            # by the periodic age bands (or the recent diff),
            # never by this trigger backlog cutoff.
            if (kind is not None
                    and empty_content_cutoff is not None
                    and ts < empty_content_cutoff):
                continue
        if kind is not None:
            # Mention candidates (pinged mentions, ping-less
            # replies to the bot, replies to the bunshin's notes)
            # come from ANY channel in the snapshot (reply targets
            # + mention-scan channels), bypassing the role filter
            # (see docstring).
            kinds[str(msg.get("id"))] = kind
            candidates.append((ts, msg))
            continue
        # Random candidates: reply targets only. Snapshots taken
        # before scopes existed carry no "scope" field; for those,
        # membership in the target channel set is the test. Thread
        # messages (spec 2026-12-06 03:12) belong to their parent
        # channel for this test: a thread under a reply target
        # (e.g. under the forum target ラウンジ) is a reply-scope
        # candidate, a thread anywhere else is not.
        home_id = msg.get("parent_id") if msg.get("is_thread") \
            else msg.get("channel_id")
        if str(home_id) not in target_channels:
            continue
        scope = msg.get("scope")
        if scope is not None and scope != "reply":
            continue
        # Consecutive-reply limit (spec 2026-12-06 06:31 JST):
        # a text channel already ending with two consecutive bot
        # posts contributes no random candidates, so periodic
        # selection falls back to another channel (the voice
        # channel is never blocked). Mentions returned above and
        # are exempt.
        # Forwarded-reply channels (日記！ -> ざつだん！) are exempt
        # from the consecutive-reply limit (あ〜る 2026-12-07
        # 03:30 JST): their candidates are never dropped by it.
        home_cfg = config_by_id.get(str(home_id)) or {}
        if not home_cfg.get("reply_via_forward_channel_id"):
            state = channel_states.get(
                str(msg.get("channel_id") or ""))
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
    """Age-band edges (hours) for periodic selection.

    Corrected spec 2026-12-07 02:16 JST (あ〜る): the abolished
    staged lookback's steps [3, 6, 12, 24, 72, 168] re-read with
    the start moved to 4h and the direction flipped to age.
    responder/config.json may override the list via
    limits.periodic_band_edges_hours; when the list is absent the
    edges are derived from limits.periodic_min_age_hours (the
    first edge) plus the stage boundaries above it.
    """
    edges = limits.get("periodic_band_edges_hours")
    if not edges:
        min_age = limits.get("periodic_min_age_hours", 4)
        edges = [min_age] + [
            h for h in STAGE_BOUNDARIES_HOURS if h > min_age]
    return sorted(edges)


def periodic_band_pool(candidates, edges, now):
    """Group periodic candidates into age bands and return the
    youngest non-empty band as (band_upper_edge_hours, queue).

    Bands are the age intervals [edges[i], edges[i+1]) plus the
    final closed band [edges[-2], edges[-1]]. Candidates younger
    than edges[0] or older than edges[-1] are ineligible. The
    queue is oldest-first (timestamp, then message id), so the
    band is worked through from its oldest post. Returns None
    when no band holds a candidate.
    """
    if len(edges) < 2:
        return None
    by_band = {}
    for ts, msg in candidates:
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
        key=lambda p: (p[0], str(p[1].get("id"))))
    return edges[band + 1], queue


def annotate_forward_target(target, config):
    """Mark a chosen target whose home channel replies via forward.

    日記！ (config reply_via_forward_channel_id) replies are posted
    into ざつだん！ instead of in place (あ〜る 2026-12-07 03:29
    JST). The annotation travels decision -> judge worker ->
    make_outbox.py --forward-to-channel-id -> post_reply.py.
    """
    home_id = _home_channel_id(target)
    for channel in config.get("channels", []):
        if str(channel.get("id")) == home_id:
            forward_id = channel.get("reply_via_forward_channel_id")
            if forward_id:
                target["forward_to_channel_id"] = str(forward_id)
            break
    return target


def decide(snapshot, ledger, config, now, rng, probability,
           excluded_ids=None, recent_new_ids=None,
           recent_entries=None, selection_mode="all"):
    limits = dict(DEFAULT_LIMITS)
    limits.update(config.get("limits", {}))
    if probability is not None:
        limits["random_probability"] = probability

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
        collect_candidates(snapshot, ledger, config, limits, now,
                           excluded_ids=excluded_ids)
    new_ids = {str(x) for x in (recent_new_ids or [])}
    searched_ids = {
        str(e["id"]) for e in (recent_entries or [])}
    recent_diff = {
        "searched": len(searched_ids),
        "new": len(searched_ids & new_ids) if recent_entries is not None
               else len(new_ids),
        "seen": len(searched_ids - new_ids)
                if recent_entries is not None else 0,
        "search_hours": limits.get("recent_search_hours", 1),
        "reference_hours": limits.get("recent_reference_hours", 3),
    }

    def result(decision, reason, component=None, stage_hours=None,
               target=None, context=None, mention_kind_value=None,
               transfer_required=False,
               suppress_forward_fallback=False):
        return {
            "decision": decision,
            "reason": reason,
            "component": component,
            "mention_kind": mention_kind_value,
            "stage_hours": stage_hours,
            "target": target,
            "context": context,
            "transfer_required": transfer_required,
            "suppress_forward_fallback": suppress_forward_fallback,
            "cap_counts": cap_counts,
            "recent_diff": recent_diff,
        }

    if not candidates:
        return result("none", "no_candidates")

    # Response module first, regardless of random caps and of how
    # old the trigger is within the eligible lookback.
    mentions = sorted(
        ((ts, msg) for ts, msg in candidates
         if str(msg.get("id")) in kinds),
        key=lambda p: (p[0], str(p[1].get("id"))))
    if mentions and selection_mode != "periodic":
        ts, chosen = mentions[0]
        target, ctx = with_context(snapshot_by_id, chosen)
        annotate_forward_target(target, config)
        kind = kinds[str(chosen.get("id"))]
        target["component"] = "response"
        target["reply_to_bot"] = kind == "reply_to_bot"
        target["reply_to_note"] = kind == "reply_to_note"
        target["reply_to_webhook"] = bool(
            target.get("reply_to_webhook")
            or kind == "reply_to_webhook")
        target["reply_to_news_webhook"] = bool(
            target.get("reply_to_news_webhook")
            or kind == "reply_to_webhook")
        content_less = is_content_less(chosen)
        return result(
            "reply", "mention", component="response",
            stage_hours=_stage_of(ts, stages, now), target=target,
            context=ctx, mention_kind_value=kind,
            transfer_required=(
                kind == "reply_to_webhook" and not content_less),
            suppress_forward_fallback=(
                kind == "reply_to_webhook" and content_less))

    random_candidates = [
        (ts, msg) for ts, msg in candidates
        if str(msg.get("id")) not in kinds
    ]
    if not random_candidates:
        return result("none", "no_candidates")
    if cooldown_active:
        return result("none", "cooldown")
    if cap_counts["total"] >= limits["combined_max_posts_per_hour"]:
        return result("none", "hourly_cap")

    effective_new_ids = (
        set() if selection_mode == "periodic" else new_ids)
    recent_pool = [
        msg for _ts, msg in random_candidates
        if str(msg.get("id")) in effective_new_ids
    ]
    if recent_pool and cap_counts["recent"] < limits[
            "recent_max_posts_per_hour"]:
        if rng.random() >= limits["random_probability"]:
            return result("none", "random_gate", component="recent",
                          stage_hours=limits.get(
                              "recent_search_hours", 1))
        target, ctx = with_context(
            snapshot_by_id, rng.choice(recent_pool))
        annotate_forward_target(target, config)
        target["component"] = "recent"
        return result(
            "reply", "random", component="recent",
            stage_hours=limits.get("recent_search_hours", 1),
            target=target, context=ctx)

    if selection_mode == "recent":
        if recent_pool:
            return result("none", "hourly_cap", component="recent",
                          stage_hours=limits.get(
                              "recent_search_hours", 1))
        return result("none", "no_recent_candidates",
                      component="recent",
                      stage_hours=limits.get("recent_search_hours", 1))

    # Periodic fallback: truly-new recent candidates are excluded
    # here so a full recent cap cannot be bypassed by relabelling
    # the same candidate as periodic in this judge phase.
    periodic_candidates = [
        (ts, msg) for ts, msg in random_candidates
        if selection_mode == "periodic"
        or str(msg.get("id")) not in effective_new_ids
    ]
    # Periodic age bands (corrected spec 2026-12-07 02:16 JST,
    # あ〜る): start from the youngest band (ages from
    # periodic_band_edges_hours[0], default 4h); only when every
    # younger band is empty does selection expand one band older.
    # Within the chosen band the OLDEST candidate is picked.
    banded = periodic_band_pool(
        periodic_candidates, periodic_band_edges(limits), now)
    if banded:
        band_ceiling, queue = banded
        if cap_counts["periodic"] >= limits[
                "periodic_max_posts_per_hour"]:
            return result("none", "hourly_cap",
                          component="periodic",
                          stage_hours=band_ceiling)
        if rng.random() >= limits["random_probability"]:
            return result("none", "random_gate",
                          component="periodic",
                          stage_hours=band_ceiling)
        target, ctx = with_context(snapshot_by_id, queue[0][1])
        annotate_forward_target(target, config)
        target["component"] = "periodic"
        return result(
            "reply", "random", component="periodic",
            stage_hours=band_ceiling, target=target, context=ctx)

    if recent_pool:
        return result("none", "hourly_cap", component="recent",
                      stage_hours=limits.get(
                          "recent_search_hours", 1))
    return result("none", "no_candidates")


BRIEF_TARGET_KEYS = (
    "id", "channel_id", "channel_name", "author_id", "author_name",
    "author_bot", "timestamp", "mentions_bot", "reply_to_bot",
    "reply_to_note", "reply_to_webhook", "reply_to_news_webhook",
    "referenced_webhook_id", "reply_ping",
    "referenced_message_id", "is_thread",
    "parent_id", "parent_name", "scope", "webhook_id", "component",
    "forward_to_channel_id",
    "attachment_count", "embed_count", "sticker_count", "has_poll",
    "component_count",
    # Image descriptors (url/content_type/filename) are metadata,
    # not message text, so they survive --brief: the judge needs
    # them to download and view the image (spec 2026-12-06 23:49).
    "attachments",
)


def brief_result(result):
    """Strip every message text from a decide() result.

    Used with --brief in the two-stage reading flow (spec
    2026-12-06 04:24): the agent learns WHICH message was chosen
    (metadata only) and then reads its full text via
    snapshot_scan.py's detail mode.
    """
    out = dict(result)
    target = out.get("target")
    if target:
        out["target"] = {
            k: target[k] for k in BRIEF_TARGET_KEYS if k in target
        }
    ctx = out.get("context")
    if ctx:
        ref = ctx.get("referenced_message")
        out["context"] = {
            "referenced_message_id": (
                str(ref.get("id")) if ref
                else ctx.get("referenced_message_id")),
            "resolved": bool(ref),
        }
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
        "--selection-mode", choices=("all", "recent", "periodic"),
        default="all",
        help="recent = response triggers + truly-new recent only; "
             "periodic = periodic age bands only (youngest "
             "non-empty age band from periodic_band_edges_hours, "
             "oldest first within the band; no response/recent, "
             "and the recent metadata log is not touched)")
    parser.add_argument("--brief", action="store_true",
                        help="metadata-only output (no message text)")
    parser.add_argument(
        "--recent-log", default=default_recent_log_path(),
        help="1.33 recent metadata log path")
    parser.add_argument(
        "--no-recent-log-update", action="store_true",
        help="do not persist searched recent metadata (tests)")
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
    # With no explicit config, fall back to the snapshot's channel set.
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
    limits = dict(DEFAULT_LIMITS)
    limits.update(config.get("limits", {}))
    snapshot_id = snapshot_identity(snapshot)
    if args.selection_mode == "periodic":
        recent_entries = []
        new_ids = []
    else:
        recent_entries = recent_metadata_entries(
            snapshot, config, limits, now)
        recent_log = load_recent_log(args.recent_log)
        reference_ids = recent_reference_ids(
            recent_log, limits, now, snapshot_id=snapshot_id)
        new_ids = truly_new_recent_ids(recent_entries, reference_ids)
    result = decide(
        snapshot, ledger, config, now, rng, args.random_probability,
        excluded_ids=excluded_ids, recent_new_ids=new_ids,
        recent_entries=recent_entries,
        selection_mode=args.selection_mode
    )
    if (not args.no_recent_log_update
            and args.selection_mode != "periodic"):
        update_recent_log(
            args.recent_log, recent_entries, now, snapshot_id)
    if args.brief:
        result = brief_result(result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
