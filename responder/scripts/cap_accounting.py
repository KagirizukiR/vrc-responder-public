#!/usr/bin/env python3

from datetime import datetime, timedelta

CAP_WINDOW = timedelta(minutes=60)

def parse_ts(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))

EXEMPT_KINDS=("pin","vc_greeting","dengon_reminder","heart")

def is_exempt_post(post):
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
        # 消費済みタグでも正規の再返信は事故ではない
        # (re_replyableは消費後にFalseになるため使わない)。
        recorded |= {t for t in duplicate_targets(ledger)
                     if third_structure.re_reply_authorized(ledger, t)}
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

def counted_random_posts(ledger, internal_log_target_ids=None):
    dup = duplicate_targets(ledger)
    # 再返信可で許可された2回目の投稿は重複事故ではない。
    try:
        import third_structure
        dup = {t for t in dup
               if not third_structure.re_reply_authorized(ledger, t)}
    except ImportError:
        pass
    counted = []
    for post in ledger.get("posts", []):
        if post.get("kind", "reply") != "reply":
            continue
        if post.get("reason") in ("mention", "transfer",
                                   "dengon_ack") or \
                post.get("component") == "response" or \
                post.get("api_label") in ("応答", "応答(曖昧)"):
            continue
        if is_exempt_post(post) or post.get("internal_log") or \
                str(post.get("target_message_id", "")) in \
                (internal_log_target_ids or ()):
            continue
        if post.get("resend"):
            continue
        if str(post.get("target_message_id", "")) in dup:
            continue
        counted.append(post)
    return counted

LANE_CAPS = {
    "most_recent_primary": ("most_recent_primary_max_per_hour", 100),
    "most_recent_fallback": ("most_recent_fallback_max_per_hour", 50),
    "recent_primary": ("recent_primary_max_per_hour", 80),
    "recent_fallback": ("recent_fallback_max_per_hour", 50),
    "periodic": ("periodic_max_posts_per_hour", 50),
    "longterm": ("longterm_max_posts_per_hour", 50),
    "post": ("post_max_posts_per_hour", 50),
}
RECENT_LANES = tuple(k for k in LANE_CAPS
                     if k not in ("periodic", "longterm", "post"))

def _target_age_seconds(post, now=None):
    # api_label欠落分は対象snowflake時刻と投稿時刻の差で帯判定。
    try:
        target_ms = (int(post.get("target_message_id")
                         or post.get("id")) >> 22) + 1420070400000
        posted = parse_ts(post["posted_at"]) if post.get("posted_at") else now
        return posted.timestamp() - target_ms / 1000
    except (TypeError, ValueError, KeyError):
        return None

def post_lane(post, now=None):
    """実配送をcapレーンへ機械分類する単一正本。"""
    component = post.get("component")
    if component in ("periodic", "longterm"):
        return component
    if component == "post" or post.get("api_label") == "投稿":
        return "post"
    lane = str(post.get("lane") or "")
    if lane in ("most_recent_primary", "most_recent_fallback"):
        return lane
    label = post.get("api_label")
    if label == "最直近":
        most = True
    elif label == "直近":
        most = False
    else:
        age = _target_age_seconds(post, now)
        most = age is not None and age <= 300
    # lane不明分は小さいfallback枠へ数え、cap迂回を防ぐ。
    route = "primary" if lane == "primary" else "fallback"
    return ("most_recent_" if most else "recent_") + route

def random_posts_last_hour_by_component(ledger, now, internal_log_target_ids=None):
    cutoff = now - CAP_WINDOW
    counts = {k: 0 for k in LANE_CAPS}
    counts.update({"recent": 0, "total": 0})
    for post in counted_random_posts(ledger, internal_log_target_ids):
        try:
            ts = parse_ts(post["posted_at"])
        except (KeyError, ValueError):
            continue
        if ts <= cutoff or ts > now:
            continue
        lane = post_lane(post, now)
        counts[lane] += 1
        if lane in RECENT_LANES:
            counts["recent"] += 1
        counts["total"] += 1
    return counts

def last_counted_random_time(ledger, internal_log_target_ids=None):
    latest = None
    for post in counted_random_posts(ledger, internal_log_target_ids):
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
    caps = {lane: limits.get(key, default)
            for lane, (key, default) in LANE_CAPS.items()}
    # 旧counts互換: レーン内訳が無ければ直近分をprimaryへ。
    lane_counts = {lane: c.get(lane, 0) for lane in LANE_CAPS}
    if not any(lane_counts[l] for l in RECENT_LANES) and c.get("recent"):
        lane_counts["recent_primary"] = c["recent"]
    combined = limits.get("combined_max_posts_per_hour",
                          sum(caps.values()))
    total = c.get("total", sum(lane_counts.values()))
    combined_room = max(0, combined - total)
    # レーン別cap独立。合算安全capは最直近を止めない
    # (最直近P/Fは自レーンcapのみ、他レーンは合算も受ける)。
    rooms = {lane: max(0, caps[lane] - lane_counts[lane]
                       if lane.startswith("most_recent_")
                       else min(caps[lane] - lane_counts[lane],
                                combined_room))
             for lane in LANE_CAPS}
    recent = sum(lane_counts[l] for l in RECENT_LANES)
    recent_cap = sum(caps[l] for l in RECENT_LANES)
    periodic_longterm = lane_counts["periodic"] + lane_counts["longterm"]
    pl_cap = caps["periodic"] + caps["longterm"]
    status = {
        "lane_counts": lane_counts, "lane_caps": caps,
        "lane_rooms": rooms,
        "recent": recent, "recent_cap": recent_cap,
        "recent_room": sum(rooms[l] for l in RECENT_LANES),
        "recent_post": recent, "recent_post_cap": recent_cap,
        "periodic": lane_counts["periodic"],
        "periodic_cap": caps["periodic"],
        "periodic_room": rooms["periodic"],
        "longterm": lane_counts["longterm"],
        "longterm_cap": caps["longterm"],
        "longterm_room": rooms["longterm"],
        "periodic_longterm": periodic_longterm,
        "periodic_longterm_cap": pl_cap,
        "periodic_longterm_effective_cap": pl_cap,
        "periodic_longterm_room": rooms["periodic"] + rooms["longterm"],
        "periodic_recent": periodic_longterm,
        "periodic_recent_cap": pl_cap,
        "combined": total, "combined_cap": combined,
        "combined_room": combined_room,
        "recent_blocked": all(rooms[l] <= 0 for l in RECENT_LANES),
        "periodic_blocked": rooms["periodic"] <= 0,
        "longterm_blocked": rooms["longterm"] <= 0,
        "post_blocked": rooms["post"] <= 0,
        "response_blocked": False,
    }
    for lane in LANE_CAPS:
        status[lane + "_blocked"] = rooms[lane] <= 0
        status[lane + "_room"] = rooms[lane]
        status[lane + "_cap"] = caps[lane]
        status[lane] = lane_counts[lane]
    return status

def cap_status_b2(ledger, now, limits=None, internal_log_target_ids=None):
    counts = random_posts_last_hour_by_component(ledger, now, internal_log_target_ids)
    return {"counts": counts,
            **cap_status_from_counts(counts, limits)}
