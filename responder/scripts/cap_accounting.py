#!/usr/bin/env python3

from datetime import datetime, timedelta

CAP_WINDOW = timedelta(minutes=60)

def parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

EXEMPT_KINDS=("pin","vc_greeting","dengon_reminder","internal_log")
CONSECUTIVE_EXEMPT_KINDS=("pin","vc_greeting","dengon_reminder")

def is_exempt_post(post):
    # cap免除。内部ログはcap消費0だが連続制限は免除しない。
    return bool(
        post.get("cap_exempt") or post.get("consecutive_exempt")
        or post.get("exempt_kind") in EXEMPT_KINDS
        or post.get("vc_participant_id"))

def is_consecutive_exempt_post(post):
    return bool(
        post.get("consecutive_exempt")
        or post.get("exempt_kind") in CONSECUTIVE_EXEMPT_KINDS
        or post.get("vc_participant_id"))

def consecutive_exempt_bot_message_ids(ledger):
    return {
        str(post.get("bot_message_id"))
        for post in (ledger or {}).get("posts", [])
        if is_consecutive_exempt_post(post) and post.get("bot_message_id")}

def duplicate_targets(ledger):
    counts = {}
    for post in ledger.get("posts", []):
        if post.get("kind", "reply") != "reply":
            continue
        target = str(post.get("target_message_id", ""))
        if target:
            counts[target] = counts.get(target, 0) + 1
    return {t for t, n in counts.items() if n >= 2}

def new_incidents(ledger, now):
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
    dup = duplicate_targets(ledger)
    # 再返信可で許可された2回目の投稿は重複事故ではない。
    try:
        import third_structure
        dup = {t for t in dup
               if not third_structure.re_replyable(ledger, t)}
    except ImportError:
        pass
    internal_targets = {
        str(x) for x in ledger.get("internal_log_target_ids") or []}
    counted = []
    for post in ledger.get("posts", []):
        if post.get("kind", "reply") != "reply":
            continue
        if post.get("reason") in ("mention", "transfer",
                                   "dengon_ack") or \
                post.get("component") == "response" or \
                post.get("api_label") in ("応答", "応答(曖昧)"):
            continue
        if is_exempt_post(post) or \
                str(post.get("target_message_id") or "") in internal_targets:
            continue
        if post.get("resend"):
            continue
        if str(post.get("target_message_id", "")) in dup:
            continue
        counted.append(post)
    return counted

def post_component(post):
    component = post.get("component")
    return component if component in ("recent", "longterm", "post") \
        else "periodic"

def random_posts_last_hour_by_component(ledger, now):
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
    limits = limits or {}
    c = counts or {}
    rp = limits.get("recent_post_max_per_hour", 50)
    pl = limits.get("periodic_longterm_max_per_hour",
                    limits.get("periodic_recent_max_per_hour", 40))
    combined = limits.get("combined_max_posts_per_hour", 50)
    recent_post = c.get("recent", 0) + c.get("post", 0)
    periodic_longterm = c.get("periodic", 0) + c.get("longterm", 0)
    total = c.get("total", 0)
    return {
        "recent_post": recent_post,
        "recent_post_cap": rp,
        "periodic_longterm": periodic_longterm,
        "periodic_longterm_cap": pl,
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
