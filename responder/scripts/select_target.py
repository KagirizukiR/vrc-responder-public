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
    as a normal reply for ledger dedupe and the random caps, and
    since 2026-12-08 10:29 JST (あ〜る指摘) it is also subject to
    the consecutive-reply limit judged on the destination
    channel: 日記 candidates are excluded while ざつだん！ ends
    with the limit of consecutive bot posts, and forwarded diary
    replies count in that trailing run (the 2026-12-07 03:30
    exemption let るる flood ざつだん！). Only response-module
    items (mentions, dengon ack, transfers) stay exempt.
    部室（別ゲー部）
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
    JST; extraction redesigned 2026-12-07 21:54 JST, あ〜る):
    response-module triggers are first. Next, the recent
    component pools every random candidate in the eight
    configured channels (1.31) whose age is under
    limits.recent_window_hours (default 3h) and that the ledger
    (1.3) does not mark replied/failed. The old 1h-vs-3h
    truly-new diff against a saved metadata log is ABOLISHED:
    the ledger alone decides who was already answered, so an
    unchosen or judgment-rejected candidate stays in the recent
    pool until it ages past the window, then resurfaces through
    the periodic bands. One decision picks
    limits.recent_max_simultaneous_replies targets (default 1,
    configurable for future expansion), uniformly at random
    from the pool. If the pool is empty, or the recent cap is
    full, selection falls back to the periodic component.
  * periodic age bands (corrected spec 2026-12-07 02:16 JST,
    あ〜る; first edge moved 4h -> 3h on 2026-12-07 21:54 JST so
    the bands start exactly where the recent window ends):
    periodic candidates are grouped by AGE into bands whose
    edges are limits.periodic_band_edges_hours (default
    [3, 6, 12, 24, 72, 168] hours). The bands are ages [3,6),
    [6,12), [12,24), [24,72) and [72,168]. The YOUNGEST band
    containing at least one candidate is the only periodic pool;
    selection expands one band older only when every younger
    band is empty. Within the chosen band the OLDEST candidate
    is picked first (timestamp, then message id). Candidates
    younger than the first edge (3h) belong to the recent
    component, and nothing older than the last edge (168h =
    7 days) is eligible. The decision's stage_hours reports the
    chosen band's upper edge. The old stage boundaries also
    survive as the stage_hours reporting value for mentions /
    the snapshot index. Periodic selection runs on the same
    base as recent (VM hook poll 3min -> public workflow fetch
    + decision -> VM worker wake; 2026-12-07 21:54 JST).
  * long-term component (長期コンポーネント, 2026-12-07 21:57
    JST, あ〜る): --selection-mode longterm pools random
    candidates at least 1 week old in stages
    limits.longterm_band_edges_hours (default [168, 720, 2160,
    4320, 8760] = 1週間/1カ月/3カ月/6カ月/1年 stage starts,
    final stage open-ended); youngest non-empty stage, oldest
    first within it. Judgment is stricter than the usual 6
    rejection types: reply only when interesting and especially
    reference-worthy, with wording that shows deliberate reaction
    to something old (worker instruction). Same 3-min base as
    recent/periodic, with no longterm-specific wake interval
    (frequency suppression abolished 2026-12-08 06:08 JST,
    あ〜る). Fetch remains
    latest 100/channel, so old candidates exist only where the
    snapshot retains them (quiet channels/threads).
  * hourly caps (recent/periodic split 2026-12-06 09:13 JST;
    raised 2026-12-07 02:12 JST, あ〜る):
    recent+post 30/hour, periodic+longterm 20/hour,
    combined 50/hour (2026-12-08 10:33 JST, あ〜る). Caps apply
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
import re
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


def _load_components():
    """Load the shared mechanical component layer.

    components.py is the code-side boundary for MODULES.md's
    component design (practical JSON/Python API, 2026-12-07).  It
    sits beside this script in every checkout (private, public
    shell, and the VM judge-side copy); failing to load it is a hard
    error rather than a silent fallback to duplicated rules.
    """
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
    # Fallbacks only; responder/config.json limits are the source
    # of truth and override these (recent/periodic split
    # 2026-12-06 09:13 JST; caps raised 2026-12-07 02:12 JST,
    # あ〜る: recent+post 30/hour, periodic+longterm 20/hour,
    # combined 50/hour (2026-12-08 10:33 JST);
    # cooldown remains abolished).
    # Recent window (redesign 2026-12-07 21:54 JST, あ〜る): the
    # 1h-vs-3h diff is abolished; unreplied (ledger-checked)
    # candidates younger than this are the recent pool. The
    # value matches the periodic bands' first edge.
    "recent_window_hours": 3,
    # Simultaneous recent replies per decision (default 1;
    # configurable so the count can grow later without a
    # redesign -- decision targets/contexts are lists).
    "recent_max_simultaneous_replies": 1,
    "recent_max_posts_per_hour": 30,
    "periodic_max_posts_per_hour": 20,
    # Long-term component (2026-12-07 21:57 JST): stage start
    # ages 1週間/1カ月/3カ月/6カ月/1年, final stage open-ended.
    "longterm_band_edges_hours": [168, 720, 2160, 4320, 8760, 26280, 43800, 87600],
    "recent_post_max_per_hour": 30,
    "periodic_longterm_max_per_hour": 20,
    "interval_seconds": 0,
    "combined_max_posts_per_hour": 50,
    "cooldown_minutes": 0,
    # Periodic age bands (corrected spec 2026-12-07 02:16 JST,
    # あ〜る; first edge 4h -> 3h on 2026-12-07 21:54 JST):
    # band edges in hours of age. The youngest band with a
    # candidate is the pool (expanding one band older at a
    # time); within the band the oldest candidate is picked
    # first. periodic_min_age_hours is the first edge, kept as a
    # fallback for deriving the edges when the list is absent.
    "periodic_min_age_hours": 3,
    "periodic_band_edges_hours": [3, 6, 12, 24, 72, 168],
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
    # Component pacing (2026-12-08 10:29 JST, あ〜る指摘):
    # periodic/longterm run on the 3-minute base, but a component
    # may not post again until this many minutes after its last
    # delivered random post. Without it the longterm queue head
    # (oldest-first) marched through 日記！ every wake and flooded
    # ざつだん！ with forwarded diary replies ~9 minutes apart.
    "periodic_min_interval_minutes": 10,
    "longterm_min_interval_minutes": 30,
}

# Stage boundaries (hours). The staged lookback is abolished,
# but these steps are re-read as the periodic AGE BAND edges
# (corrected spec 2026-12-07 02:16 JST, あ〜る; first edge back
# to 3h on 2026-12-07 21:54 JST, matching the recent window):
# the default band edges are [3, 6, 12, 24, 72, 168] (see
# periodic_band_edges()). They also remain (a) the candidate
# eligibility bound -- nothing older than the largest boundary
# (168h = 7 days) is ever a candidate -- and (b) the stage_hours
# reporting value for mention decisions and for
# snapshot_scan.py's index display.
STAGE_BOUNDARIES_HOURS = [3, 6, 12, 24, 72, 168]

# 伝言受付の最優先応答 (2026-12-08 08:33 JST, あ〜る): a message
# that mechanically looks like a relay request (伝言意図) in a reply
# target channel is treated at response-module priority: it is
# selected before every other candidate and is exempt from the
# role filter, the consecutive-reply limit, the hourly caps and
# the random gate, so the sender always gets an acknowledgement
# (宛先と内容の復唱) and can tell the relay was understood. The
# worker LLM makes the final dengon judgement; a false positive
# is recorded in the rejection ledger so it never re-wakes.
# Only fresh relays get this treatment (ack is その場で); older
# ones stay ordinary random candidates for periodic/longterm.
DENGON_ACK_MAX_AGE_HOURS = 24
# 2026-12-08 08:44 JST あ〜る指摘で拡張し、08:49 JST 指示で
# フラグ分類化して大幅拡充: 検出パターンは数多くあるが、LLMを
# いちいち呼ぶとトークンが洒落にならないため、Git側（機械層）で
# 引っ掛けるフラグの種類を増やす。フラグは種類ごとに分類し、
# decision の target.dengon_flags にどのフラグで引っ掛かったかを
# 残す。LLM判断は引っ掛かったものだけに絞る現行形を維持し、
# 単独の弱い語（よろしく／寝る／リマインド／連絡して等）では
# 拾わず、依頼表現・宛先・条件・不在内容との組み合わせで拾う。
_DENGON_RELAY = (
    r"(?:伝えて|伝達して|取り次いで|中継して|言っておいて|"
    r"言っといて|知らせておいて|知らせといて|教えておいて|"
    r"教えといて|共有しておいて|共有しといて|連絡しておいて|"
    r"連絡しといて|声を?かけておいて|声を?かけといて|"
    r"回しておいて|流しておいて|渡しておいて|届けておいて|"
    r"アナウンスしておいて)")
# 第三者への行為であることが語形で分かる依頼（〜てあげて）。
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
# よろしく／お願いと組んでも拾う強い不在表現（寝る＋よろしく等の
# 通常会話は拾わない）。
_DENGON_ABSENCE_STRONG = (
    r"(?:不在|いないこと|ここにいない|ダウンして|"
    r"参加できない|行けない|遅れる|帰れない)")
_DENGON_KEEP = (
    r"(?:覚えておいて|覚えといて|メモしておいて|"
    r"記録しておいて|預かって|保持しておいて)")
_DENGON_VERB_LOOSE = (
    r"(?:伝えて|知らせて|教えて|言っておいて|言っといて|"
    r"共有して|連絡して|声を?かけて|リマインド)")

# フラグ分類: flag id -> 機械層パターン。
DENGON_FLAGS = {
    # 伝達依頼: 伝えて／言っておいて／知らせておいて／
    # 教えてあげて／声かけてあげて／○○に連絡して 等。
    "relay_request": re.compile(
        _DENGON_RELAY + r"|" + _DENGON_THIRD_PARTY +
        r"|伝言(?:を|があれば)?(?:お願い|頼む|よろしく|預か)" +
        r"|(?:伝言|メッセージ)を(?:渡して|届けて)" +
        # 宛先明示の連絡・声かけ依頼（自分宛ては直接依頼なので除外）
        r"|(?:^|[、。\s])(?!俺に|私に|僕に|自分に)"
        r"[^、。\s]{1,16}に(?:連絡|声を?かけ)して"),
    # リマインド依頼: リマインドよろしく／思い出させて／
    # 忘れないよう伝えて 等。
    "reminder_request": re.compile(
        _DENGON_REMIND +
        r"|忘れないよう.{0,24}(?:伝|言|知らせ|リマインド|"
        r"声を?かけ|教えて)"),
    # 条件付き宛先: ○○が来たら／会ったら／参加したら＋伝達依頼。
    "conditional_recipient": re.compile(
        _DENGON_CONDITION + r".{0,32}(?:" + _DENGON_RELAY + r"|" +
        _DENGON_THIRD_PARTY + r"|" + _DENGON_VERB_LOOSE + r")"),
    # みんな宛て: みんなに／全員に／来た人に＋伝達依頼。
    "broadcast_recipient": re.compile(
        _DENGON_BROADCAST + r"に.{0,16}(?:" + _DENGON_RELAY +
        r"|" + _DENGON_THIRD_PARTY + r"|" + _DENGON_VERB_LOOSE +
        r")"),
    # 不在・予定連絡: ダウンする／いない／遅れる等＋依頼表現。
    "absence_notice": re.compile(
        _DENGON_ABSENCE + r".{0,48}(?:" + _DENGON_RELAY + r"|" +
        _DENGON_REMIND + r")" +
        r"|(?:" + _DENGON_RELAY + r"|" + _DENGON_REMIND +
        r").{0,48}" + _DENGON_ABSENCE +
        r"|" + _DENGON_ABSENCE_STRONG +
        r".{0,40}(?:よろしく|お願い)"),
    # るる宛て呼びかけ＋依頼の組み合わせ。
    "ruru_addressed": re.compile(
        r"るる.{0,24}(?:" + _DENGON_RELAY + r"|" +
        _DENGON_THIRD_PARTY + r"|" + _DENGON_REMIND + r"|" +
        _DENGON_KEEP + r"|伝言|" + _DENGON_BROADCAST + r"に)"),
    # 預かり依頼: 覚えておいて／預かって＋条件・宛先・不在内容。
    "keep_request": re.compile(
        _DENGON_KEEP + r".{0,32}(?:" + _DENGON_CONDITION + r"|" +
        _DENGON_BROADCAST + r"|" + _DENGON_ABSENCE + r")" +
        r"|(?:" + _DENGON_CONDITION + r"|" + _DENGON_BROADCAST +
        r").{0,32}" + _DENGON_KEEP),
}

# 後方互換: 全フラグの和集合。
DENGON_PATTERN = re.compile(
    "|".join("(?:%s)" % pat.pattern
             for pat in DENGON_FLAGS.values()))


def dengon_flags(msg):
    """Mechanical dengon flag ids hit by a message (content only).

    Returns the flag classification list recorded on the decision
    target; empty means the message is not a dengon candidate and
    never reaches an LLM judgement for dengon purposes.
    """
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
        # Pin notifications are system messages, never human
        # speech.  Only a pin of るる's own bot/note post is a
        # dedicated response trigger; other pins stay excluded.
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
    """1.31/1.32 + 1.1/1.2/1.3: recent candidate metadata.

    Only the eight configured channels (threads inherit their
    parent), only the last recent_window_hours (default 3h),
    only human role-holders, never response-module triggers,
    and -- since the 2026-12-07 21:54 JST redesign abolished
    the 1h-vs-3h diff -- only messages the ledger does not mark
    replied/failed (pass ``ledger``; without one, no ledger
    filtering is applied). No message text is included.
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
            # Text-less posts stay out of the recent pool,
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
    # Forwarded diary replies landed in ざつだん！ ARE counted in
    # the trailing run (2026-12-08 10:29 JST, あ〜る指摘: the old
    # exemption let るる post 3+ in a row in ざつだん！ forever).
    # Only response-module items (mentions/dengon ack/transfers)
    # stay exempt, and they never pass through this filter.
    # ピン反応・VC挨拶は後続通常返信の連続数にも含めない。
    channel_states = consecutive_channel_states(
        snapshot, config, limits, now, bot_id,
        ignore_message_ids=cap_accounting
        .consecutive_exempt_bot_message_ids(ledger))
    kinds = {}

    # 1.3 ledger reference, including the judgment/rejection
    # loop's per-run exclusion set (rejected candidates are dropped
    # only for this judge phase, never written to the ledger, and
    # may resurface in a later poll).
    ledger_excluded = components.ledger_excluded_ids(
        ledger, excluded_ids=excluded_ids)
    rejected_ids = {str(x) for x in (excluded_ids or [])}
    required_role_id = str(
        (config.get("required_role") or {}).get("id") or ""
    )
    # Eligibility bound: 168h by default; the long-term component
    # passes max_age_hours=None explicitly via decide() to lift
    # it (stages[-1] is only the periodic ceiling).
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
        # A type-6 pin of るる's own post is the sole system-message
        # exception, and only as its dedicated response trigger.
        pin_trigger = kind in ("pin_to_bot", "pin_to_note")
        if pin_trigger:
            if (msg.get("author_bot") or msg.get("webhook_id")
                    or str(msg.get("author_id") or "") == bot_id):
                continue
        elif not _is_human_message(
                msg, config.get("bot_application_id", "")):
            continue
        # 伝言受付 (dengon ack, 2026-12-08 08:33 JST): a relay-
        # request look-alike in a reply target channel, at most
        # DENGON_ACK_MAX_AGE_HOURS old, is response-module class.
        home_id = msg.get("parent_id") if msg.get("is_thread") \
            else msg.get("channel_id")
        scope = msg.get("scope")
        dengon_ack = (
            kind is None
            and str(home_id) in target_channels
            and (scope is None or scope == "reply")
            and is_dengon_candidate(msg))
        # 1.2 Role extraction: random candidates only. Mention /
        # reply triggers from the response module are role-exempt,
        # and so is a dengon-ack candidate.
        if kind is None and not dengon_ack and not _has_required_role(
                msg, required_role_id):
            continue
        # 1.5 Ledger reference: replied/permanently failed targets
        # drop out. Per-run judgment rejections drop out here too,
        # without being written to the ledger.
        if str(msg.get("id")) in ledger_excluded:
            continue
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        # 応答（メンション系）に年齢上限は無い。168h bound は
        # ランダム候補のみ。伝言受付は24h以内だけ最優先扱いし、
        # それより古いものは通常のランダム候補に戻す。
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
            if (kind is not None and not pin_trigger
                    and empty_content_cutoff is not None
                    and ts < empty_content_cutoff):
                continue
        if kind is not None or dengon_ack:
            # Mention candidates (pinged mentions, ping-less
            # replies to the bot, replies to the bunshin's notes)
            # come from ANY channel in the snapshot (reply targets
            # + mention-scan channels), bypassing the role filter
            # (see docstring). Dengon-ack candidates likewise
            # bypass the consecutive-reply limit below.
            kinds[str(msg.get("id"))] = kind or "dengon_ack"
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
        # The limit is judged on the DESTINATION channel: a
        # forwarded 日記！ reply lands in ざつだん！, so it is
        # dropped while ざつだん！ ends with the limit of
        # consecutive bot posts (2026-12-08 10:29 JST, あ〜る;
        # supersedes the 2026-12-07 03:30 exemption).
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
    """Age-band edges (hours) for periodic selection.

    Corrected spec 2026-12-07 02:16 JST (あ〜る), first edge
    4h -> 3h on 2026-12-07 21:54 JST: the abolished staged
    lookback's steps [3, 6, 12, 24, 72, 168] re-read by age.
    responder/config.json may override the list via
    limits.periodic_band_edges_hours; when the list is absent the
    edges are derived from limits.periodic_min_age_hours (the
    first edge) plus the stage boundaries above it.
    """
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


def _recent_random_posts(ledger, count=20):
    """Latest delivered random reply posts, newest first."""
    posts = [
        p for p in (ledger or {}).get("posts", [])
        if p.get("kind", "reply") == "reply"
        and p.get("reason") == "random" and not p.get("resend")]
    posts.sort(key=lambda p: str(p.get("posted_at") or ""))
    return list(reversed(posts[-count:]))


def component_interval_blocked(ledger, component, limits, now):
    """True while the component's minimum posting interval runs.

    Pacing guard (2026-12-08 10:29 JST): periodic/longterm share
    the 3-minute base, so without a per-component interval the
    longterm head posted every wake. Only delivered random posts
    of the same component start the clock.
    """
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
    """Reorder a periodic/longterm queue against channel/author bias.

    Oldest-first alone marched through the oldest cluster (日記！
    entries from 2026-11-11 headed the whole longterm queue), so
    every pick quoted the diary. Candidates whose home channel /
    author already dominate the latest random posts are pushed
    back; oldest-first still decides within equal bias. As other
    channels get picked their counts rise and the diary returns,
    so nothing starves permanently.
    """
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
    max_simultaneous = max(1, max_simultaneous)

    cap_counts = cap_accounting.random_posts_last_hour_by_component(
        ledger, now)
    last_random_time = cap_accounting.last_counted_random_time(ledger)
    cooldown_active = (
        limits["cooldown_minutes"] > 0
        and last_random_time is not None
        and last_random_time >= now - timedelta(
            minutes=limits["cooldown_minutes"])
    )
    # 1.3 ledger reference happens inside collect_candidates:
    # replied/failed ids never reach either pool (the abolished
    # 1h-vs-3h diff is replaced by this ledger check alone).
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
            "fallback_post": decision == "none" and reason in (
                "no_candidates", "no_recent_candidates",
                "no_periodic_candidates",
                "no_longterm_candidates"),
        }

    if not candidates:
        return result("none", "no_candidates")

    # 伝言受付 first of all (2026-12-08 08:33 JST, あ〜る):
    # before mentions, random candidates, caps and the random
    # gate, so the acknowledgement never drops. Oldest first.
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

    # Response module first, regardless of random caps and of how
    # old the trigger is within the eligible lookback.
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
    if b2caps["longterm_blocked"] and selection_mode == "longterm":
        return result("none", "hourly_cap", component="longterm")
    if cap_counts["total"] >= limits["combined_max_posts_per_hour"]:
        return result("none", "hourly_cap")

    if pool and not b2caps["recent_blocked"]:
        # Simultaneous count is configurable (default 1) and is
        # also bounded by the remaining hourly caps.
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
        # No longterm-specific hourly cap: the combined cap check
        # above is the only hourly limit for this component.
        if not components.random_gate(
                rng, limits["random_probability"]):
            return result("none", "random_gate",
                          component="longterm",
                          stage_hours=stage_start)
        target, ctx = with_context(snapshot_by_id, queue[0][1])
        annotate_forward_target(target, config)
        target["component"] = "longterm"
        return result(
            "reply", "random", component="longterm",
            stage_hours=stage_start, target=target, context=ctx)

    # Periodic age bands (corrected spec 2026-12-07 02:16 JST,
    # あ〜る; first edge 3h since 2026-12-07 21:54 JST): start
    # from the youngest band; only when every younger band is
    # empty does selection expand one band older. Within the
    # chosen band the OLDEST candidate is picked. The recent
    # pool (age < window) and the bands (age >= first edge) are
    # disjoint, so no relabelling guard is needed.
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
        target, ctx = with_context(snapshot_by_id, queue[0][1])
        annotate_forward_target(target, config)
        target["component"] = "periodic"
        return result(
            "reply", "random", component="periodic",
            stage_hours=band_ceiling, target=target, context=ctx)

    if pool:
        return result("none", "hourly_cap", component="recent",
                      stage_hours=recent_window)
    if selection_mode == "periodic":
        return result("none", "no_candidates")
    # all モード: ちょうど168h以上は長期側で拾う（二重所属回避）。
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
            target, ctx = with_context(snapshot_by_id, queue[0][1])
            annotate_forward_target(target, config)
            target["component"] = "longterm"
            return result(
                "reply", "random", component="longterm",
                stage_hours=stage_start, target=target, context=ctx)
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
    snapshot_scan.py's detail mode. The targets/contexts lists
    (simultaneous-reply expansion room) are stripped the same
    way, element by element.
    """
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
