#!/usr/bin/env python3
"""Shared hourly-cap accounting (canonical; post_reply + select_target).

Caps apply only to random replies, counting and blocking alike:
recent+post 30/h, periodic+longterm 20/h, combined 50/h
(config limits.*_max_posts_per_hour). Attribution is ledger
post "component"; legacy unattributed random posts are periodic.
Mentions, response, transfers, reactions, pin/VC-greeting exempt
posts, failsafe resends, unposted and failed items consume 0 and
are never cap-blocked. Cooldown is abolished (cooldown_minutes=0;
checks run only when >0).

A post consumes 1 only if a random reply delivered normally
exactly once, judged from ledger "posts" (kind="reply" only).
If a target has >=2 reply records (duplicate incident), ALL its
posts consume 0; new_incidents() shapes records for the writer
to persist in duplicate_incidents (this module writes nothing).
Missing "reason" is treated as random-side."""

from datetime import datetime, timedelta

CAP_WINDOW = timedelta(minutes=60)


def parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


EXEMPT_KINDS = ("pin", "vc_greeting")


def is_exempt_post(post):
    """ピン反応・VC挨拶はcapにも連続数にも含めない。"""
    return bool(
        post.get("cap_exempt") or post.get("consecutive_exempt")
        or post.get("exempt_kind") in EXEMPT_KINDS
        or post.get("vc_participant_id"))


def consecutive_exempt_bot_message_ids(ledger):
    return {
        str(post.get("bot_message_id"))
        for post in (ledger or {}).get("posts", [])
        if is_exempt_post(post) and post.get("bot_message_id")}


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
        if is_exempt_post(post):
            continue
        if post.get("resend"):
            continue
        if str(post.get("target_message_id", "")) in dup:
            continue
        counted.append(post)
    return counted


def post_component(post):
    """Cap attribution for a counted random post."""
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
