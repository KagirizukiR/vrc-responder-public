#!/usr/bin/env python3
"""Shared cap accounting for the Discord AI responder.

Single source of truth for "what counts against the hourly cap",
used by BOTH layers:
  * responder/scripts/post_reply.py (Actions side, posting guard)
  * select_target.py (Muse worker side, candidate selection; it loads
    this file from the repo checkout)

Rules (spec changes 2026-12-06 03:00 and 03:02 JST, あ〜る;
recent/periodic split 2026-12-06 09:13 JST):
  * The hourly caps apply ONLY to random (automatic) replies --
    both what is counted and what is blocked. Recent replies are
    capped at 30/hour, periodic replies at 20/hour (raised 2026-12-07 21:57 JST,
    あ〜る), and all together at 40/hour (combined unchanged;
    caps raised 2026-12-07 02:12 JST, あ〜る; long-term replies
    have no component-specific cap since 2026-12-08 06:08 JST and
    count only toward the combined cap;
    config limits.recent_max_posts_per_hour /
    periodic_max_posts_per_hour / combined_max_posts_per_hour).
    Attribution is the ledger post's "component" field ("recent" or
    "periodic"); legacy random posts without attribution count as
    periodic and toward the combined total. Mention replies and
    failsafe resends are never counted and never blocked by the
    caps. The cooldown was
    ABOLISHED on 2026-12-06 04:15 JST (あ〜る): config
    limits.cooldown_minutes is 0, and both layers only run their
    cooldown check when cooldown_minutes > 0, so no cooldown is in
    force. (While it existed it applied only to random replies and
    its clock was the last COUNTED random post.)
  * A post consumes exactly 1 from the cap only if it is a random
    reply that was delivered normally, exactly once. Counting is
    based strictly on the ledger's "posts" list:
      - unposted items (still in the outbox, or attempts recorded in
        outbox_attempts.json) are not in "posts", so they consume 0;
      - failed posts live in the separate "failed_posts" list and
        are never counted, so they consume 0;
      - posts flagged "resend": true (a failsafe resend delivering
        an already-queued reply) consume 0.
  * Duplicate incidents (あ〜る, 2026-12-06 03:02 JST: "not even 1
    count"): if the ledger's "posts" contains two or more records
    for the same target_message_id, that target was posted more
    than once (a duplicate-send incident). ALL of its posts are
    excluded from the count -- the target consumes 0, including the
    one legitimate delivery it should have consumed. The incident
    is recorded in the ledger's "duplicate_incidents" list (the
    writer side, post_reply.py, persists what new_incidents()
    returns here; this module itself is pure and writes nothing).
  * Posts with no "reason" recorded are treated as non-mention
    (random-side), matching the long-standing cooldown convention.
    Random posts with no "component" recorded are periodic-side.
  * Transfer notices (kind="transfer", response module) are not
    replies: they never consume the cap and never make their human
    target a duplicate incident merely by coexisting with its reply.
  * Reactions (kind="reaction", spec 2026-12-06 23:49 JST, あ〜る)
    are not replies either: a reaction-only response to an image
    post consumes NOTHING from the recent / periodic / combined
    caps (30 recent / 20 periodic / 40 combined per hour; no
    longterm-specific cap).
    Rationale: a reaction posts no message into the channel
    (no noise, no consecutive-post run, nothing for the crew to
    scroll past), so the flood the caps exist to prevent cannot
    happen; counting it would only suppress the lightweight
    acknowledgements あ〜る asked for. Mechanically this falls out
    of the kind filter: counted_random_posts() and
    duplicate_targets() only ever look at kind="reply" records,
    and post_reply.py records reactions with kind="reaction".
    A text reply queued alongside a reaction is counted as usual
    (as a reply), exactly once.
"""

from datetime import datetime, timedelta

CAP_WINDOW = timedelta(minutes=60)


def parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def duplicate_targets(ledger):
    """Target ids with two or more post records in the ledger."""
    counts = {}
    for post in ledger.get("posts", []):
        if post.get("kind", "reply") != "reply":
            continue
        target = str(post.get("target_message_id", ""))
        if target:
            counts[target] = counts.get(target, 0) + 1
    return {t for t, n in counts.items() if n >= 2}


def new_incidents(ledger, now):
    """Duplicate incidents present in the posts but not yet recorded
    in ledger["duplicate_incidents"], shaped for appending there."""
    recorded = {
        str(i.get("target_message_id", ""))
        for i in ledger.get("duplicate_incidents", [])
    }
    try:
        import third_structure
        recorded |= {t for t in duplicate_targets(ledger)
                     if third_structure.re_replyable(ledger, t)}
    except ImportError:
        pass
    incidents = []
    for target in sorted(duplicate_targets(ledger)):
        if target in recorded:
            continue
        posts = [p for p in ledger.get("posts", [])
                 if p.get("kind", "reply") == "reply"
                 and str(p.get("target_message_id", "")) == target]
        incidents.append({
            "target_message_id": target,
            "detected_at": now.isoformat(),
            "posts": len(posts),
            "bot_message_ids": [str(p.get("bot_message_id", ""))
                                for p in posts],
            "channel_id": str(posts[0].get("channel_id", "")) if posts
            else "",
            "note": "duplicate-send incident: all posts for this "
                    "target are excluded from cap accounting "
                    "(consumption zero)",
        })
    return incidents


def counted_random_posts(ledger):
    """Ledger post records that consume from the hourly cap and
    start the cooldown clock: random replies delivered normally,
    exactly once. Mentions, resends, and every post belonging to a
    duplicate-incident target are excluded."""
    dup = duplicate_targets(ledger)
    # 再返信可で許可された2回目の投稿は重複事故ではない。
    try:
        import third_structure
        dup = {t for t in dup
               if not third_structure.re_replyable(ledger, t)}
    except ImportError:
        pass
    counted = []
    for post in ledger.get("posts", []):
        if post.get("kind", "reply") != "reply":
            continue
        if post.get("reason") in ("mention", "transfer",
                                   "dengon_ack"):
            continue
        if post.get("resend"):
            continue
        if str(post.get("target_message_id", "")) in dup:
            continue
        counted.append(post)
    return counted


def post_component(post):
    """Cap attribution for a counted random post.

    Explicit "recent"/"longterm" attributions are their own side;
    every other random post, including legacy ledger entries
    written before the split, is periodic-side.
    """
    component = post.get("component")
    return component if component in ("recent", "longterm", "post") \
        else "periodic"


def random_posts_last_hour_by_component(ledger, now):
    """Counted random posts in the last hour, split by component."""
    cutoff = now - CAP_WINDOW
    counts = {"recent": 0, "periodic": 0, "longterm": 0, "post": 0, "total": 0}
    for post in counted_random_posts(ledger):
        try:
            ts = parse_ts(post["posted_at"])
        except (KeyError, ValueError):
            continue
        # 上限窓は (now-60m, now]。未来の記録は数えない。
        if ts <= cutoff or ts > now:
            continue
        counts[post_component(post)] += 1
        counts["total"] += 1
    return counts


def component_posts_last_hour(ledger, now, component):
    """How much of one component's hourly cap is consumed."""
    return random_posts_last_hour_by_component(
        ledger, now).get(component, 0)


def random_posts_last_hour(ledger, now):
    """Combined counted random posts in the last hour."""
    return random_posts_last_hour_by_component(ledger, now)["total"]


def last_counted_random_time(ledger):
    """Latest posted_at among counted random posts (cooldown clock),
    or None."""
    latest = None
    for post in counted_random_posts(ledger):
        try:
            ts = parse_ts(post["posted_at"])
        except (KeyError, ValueError):
            continue
        if latest is None or ts > latest:
            latest = ts
    return latest


def cap_status_from_counts(counts, limits=None):
    """上限式の正本（2026-12-08 10:33 JST あ〜る変更）:
    直近+投稿<=30/h、定期+長期<=20/h。合算安全上限は
    30+20=50/h に整合させた（旧40/hのままだと合算が先に
    効いて群上限が実質無効になるため）。応答制限なし。"""
    limits = limits or {}
    c = counts or {}
    rp = limits.get("recent_post_max_per_hour", 30)
    pl = limits.get("periodic_longterm_max_per_hour",
                    limits.get("periodic_recent_max_per_hour", 20))
    combined = limits.get("combined_max_posts_per_hour", 50)
    recent_post = c.get("recent", 0) + c.get("post", 0)
    periodic_longterm = c.get("periodic", 0) + c.get("longterm", 0)
    total = c.get("total", 0)
    return {
        "recent_post": recent_post,
        "recent_post_cap": rp,
        "periodic_longterm": periodic_longterm,
        "periodic_longterm_cap": pl,
        # 旧キー互換（値は新式）。
        "periodic_recent": periodic_longterm,
        "periodic_recent_cap": pl,
        "combined": total,
        "combined_cap": combined,
        "recent_blocked": recent_post >= rp or total >= combined,
        "periodic_blocked": periodic_longterm >= pl
        or total >= combined,
        "post_blocked": recent_post >= rp or total >= combined,
        "longterm_blocked": periodic_longterm >= pl
        or total >= combined,
        "response_blocked": False,
    }


def cap_status_b2(ledger, now, limits=None):
    counts = random_posts_last_hour_by_component(ledger, now)
    return {"counts": counts,
            **cap_status_from_counts(counts, limits)}
