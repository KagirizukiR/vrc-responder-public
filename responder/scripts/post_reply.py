#!/usr/bin/env python3
"""Post queued replies and transfer notices with the bot token.

Runs ONLY inside GitHub Actions, where the bot token is available as the
DISCORD_BOT_TOKEN secret. Input is one or more outbox JSON files written
by the Muse worker, each shaped as:

  {
    "kind": "reply" | "transfer",
    "dedupe_key": "reply:<id>" | "transfer:<id>",
    "target_message_id": "...",
    "channel_id": "...",
    "content": "reply text",
    "reason": "mention" | "random" | "transfer",
    "component": "response" | "recent" | "periodic" | "longterm",
    "created_at": "ISO-8601"
  }
Transfer notices (response module) are plain messages to ざつだん！
about a reply to a news/function webhook post. They have their own
dedupe key and ledger lists, never mark the human message replied,
and are outside the hourly cap and consecutive-reply limit. The
same failsafe sweep / resend / permanent-failure handling applies.

Reaction items (spec 2026-12-06 23:49 JST, あ〜る) carry
"kind": "reaction" and an "emoji" (a unicode emoji, or a guild
custom emoji as "name:id") instead of "content". This script adds
the reaction with PUT .../reactions/{emoji}/@me. At most one
reaction per message: the ledger's "reacted_message_ids" is the
guard, and failures land in "reaction_failed_ids" (never in
failed_message_ids, so a failed reaction cannot block a later
text reply to the same message). Reactions post no message, so
they are outside the hourly caps, the cooldown and the
consecutive-reply limit, and consume nothing from any cap
(cap_accounting.py counts kind="reply" posts only). A reaction
and a text reply to the same message may coexist.
A reply item may carry "forward_to_channel_id" (日記！ forwarded
replies, あ〜る 2026-12-07 03:29 JST): the reply is then posted as
a PLAIN message into that channel (ざつだん！) with the target
message URL attached, never in place in 日記！, so the diary's
archive character is preserved. It stays kind="reply" for ledger
dedupe and the random caps, and the ledger post records
forward_to_channel_id; since 2026-12-08 10:29 JST (あ〜る指摘)
it IS counted in the destination channel's consecutive-reply
trailing run and this script rechecks that limit on the
destination channel before posting (the old exemption flooded
ざつだん！). Only response-module items stay exempt.
A reply item may carry "suppress_forward_fallback": true (content-
less webhook-reply target, あ〜る 2026-12-06 12:22 JST): the plain
in-place fallback still runs, but the ざつだん！ forward fallback
never does; a refused in-place post is a permanent failure.

Safety guards (enforced here, on top of the Muse-side selection, so a
stale or duplicated outbox file can never cause a duplicate or an
over-limit post):
  * a target_message_id already in responder/state/ledger.json is skipped
  * hourly caps and cooldown (recent/periodic split 2026-12-06
    09:13 JST, accounting shared with select_target.py via
    cap_accounting.py): recent+post 30/hour,
    periodic+longterm 20/hour, combined 50/hour
    (2026-12-08 10:33 JST, あ〜る), applying ONLY
    to random replies -- counting and
    blocking alike. Attribution is the outbox/ledger "component"
    field; legacy random items without it are periodic-side. What
    counts is defined by cap_accounting.counted_random_posts():
    random replies delivered normally, exactly once. Mentions,
    failsafe resends, unposted/failed items, and every post of a
    duplicate-incident target consume 0 and are never blocked by
    the caps or the cooldown. A "resend" here means the outbox
    file was already processed at least once before (an entry in
    outbox_attempts.json) or carries a "requeued_at" marker; a
    delivered resend is recorded in the ledger with "resend": true
    so the accounting can exclude it. Duplicate incidents detected
    in the ledger are recorded under "duplicate_incidents".
  * on success the target id and the post record (including the bot's own
    new message id) are appended to the ledger, and the outbox file is
    moved to responder/posted/ so it is never processed twice
  * permanent post failures (spec change 2026-12-06 01:51 JST): if
    Discord answers HTTP 401/403/404 -- e.g. a mention detected in a
    channel the bot can read but not post to, now that mentions are
    answered in any readable channel -- retrying will never succeed.
    The failure is recorded in the ledger ("failed_posts" list +
    "failed_message_ids" set) and the outbox file is moved to
    responder/failed/, so neither this script nor select_target.py
    ever queues that target again. Other errors (network, 5xx, 429)
    stay transient: the file is left in place and the run exits
    non-zero as before.
  * failsafe sweep (spec change 2026-12-06 02:11 JST): the workflow
    now hands this script EVERY pending outbox file on every run
    (push, schedule and manual alike), not just the files changed by
    one push. A file skipped by a transient guard (hourly cap /
    cooldown) or hit by a transient send error used to be stranded
    forever, because no later push ever re-included it (this is what
    stranded reply-1578780543322161183 on 2026-12-06: the hourly cap
    was full at its push, the guard skipped it, and nothing retried
    it). Guard skips and transient errors are now recorded in
    responder/state/outbox_attempts.json (attempt count, first/last
    attempt, last reason), so the next sweep picks the file up again
    once the guard opens. Retries are bounded: a file still unposted
    after config "failsafe".max_pending_hours since its created_at,
    or after max_attempts recorded attempts, is retired like a
    permanent failure (ledger failed_posts entry + move to failed/),
    so a stale reply is never posted days later and a broken target
    is never retried forever. Mentions are processed before random
    replies (then oldest first), matching their priority in
    select_target.py.

Replies are sent with message_reference pointing at the target message.
For the voice channel (りびんぐ＆寝室), channel_id is the voice channel's
own id, which posts into its built-in text chat (VC chat).

Usage:
  DISCORD_BOT_TOKEN=... python3 post_reply.py outbox1.json [outbox2.json]
  python3 post_reply.py --dry-run outbox1.json   # no network, fake ids
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API_BASE = "https://discord.com/api/v10"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cap_accounting  # noqa: E402  (shared with select_target.py)
import third_structure  # noqa: E402
CONFIG_PATH = os.path.join(HERE, "..", "config.json")
DEFAULT_LEDGER = os.path.join(HERE, "..", "state", "ledger.json")
DEFAULT_ARCHIVE_DIR = os.path.join(HERE, "..", "posted")
DEFAULT_FAILED_DIR = os.path.join(HERE, "..", "failed")
PERMANENT_HTTP_CODES = (401, 403, 404)


parse_ts = cap_accounting.parse_ts


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")


def send_message(token, channel_id, content, target_id=None,
                 guild_id=None):
    url = f"{API_BASE}/channels/{channel_id}/messages"
    payload = {
        "content": content,
        "allowed_mentions": {"parse": [], "replied_user": True},
    }
    if target_id:
        # Mention/response replies must be real Discord replies.
        # fail_if_not_exists=False silently degraded to a plain
        # post when the reference was invalid (VC mention
        # 1579940619126702101指摘); fail instead so the sweep
        # records/retries rather than posting non-reply form.
        payload["message_reference"] = {
            "type": 0,
            "message_id": str(target_id),
            "channel_id": str(channel_id),
            "fail_if_not_exists": True,
        }
        if guild_id:
            payload["message_reference"]["guild_id"] = str(guild_id)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": "VRC-Responder/0.1 (GitHub Actions)",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if target_id:
        ref = body.get("message_reference") or {}
        referenced = body.get("referenced_message") or {}
        if str(ref.get("message_id") or referenced.get("id")
               or "") != str(target_id):
            raise RuntimeError(
                "Discord reply reference missing in response: "
                f"target={target_id} bot={body.get('id')}")
    return str(body["id"])


def send_reply(token, channel_id, target_id, content,
               guild_id=None):
    return send_message(token, channel_id, content, target_id,
                        guild_id=guild_id)


def add_reaction(token, channel_id, message_id, emoji):
    """Add one emoji reaction with the bot token (spec 2026-12-06
    23:49 JST). PUT /channels/{id}/messages/{id}/reactions/{emoji}/
    @me; the emoji segment is URL-encoded, using Discord's
    "name:id" form for guild custom emojis and the raw character
    for unicode emojis. Returns nothing (Discord answers 204)."""
    segment = urllib.parse.quote(str(emoji), safe="")
    url = (f"{API_BASE}/channels/{channel_id}/messages/"
           f"{message_id}/reactions/{segment}/@me")
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bot {token}",
            "User-Agent": "VRC-Responder/0.1 (GitHub Actions)",
        },
        method="PUT",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()
    return None


def http_error_detail(exc):
    """Discord error body as a short, secret-free string.

    HTTP 400 alone does not say why a post was rejected (26 empty-
    content webhook-reply answers stalled on 2026-12-06 with only
    the status recorded). Discord's JSON body carries a numeric
    "code" and a human "message" (plus nested "errors" for form
    validation); keep those, truncated, for attempts/ledger/stderr.
    """
    detail = f"HTTP {exc.code}"
    try:
        raw = exc.read()
    except Exception:  # noqa: BLE001 - body may be absent (tests)
        raw = b""
    if not raw:
        return detail
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        body = None
    if isinstance(body, dict):
        parts = []
        if body.get("code") is not None:
            parts.append(f"code={body['code']}")
        if body.get("message"):
            parts.append(f"message={body['message']}")
        if body.get("errors"):
            parts.append(
                "errors=" + json.dumps(body["errors"],
                                       ensure_ascii=False))
        if parts:
            return (detail + " " + " ".join(parts))[:500]
    text = raw.decode("utf-8", "replace").strip()
    return (detail + " " + text)[:500] if text else detail


def trailing_bot_posts(token, channel_id, bot_id, limit=20,
                       ignore_message_ids=None):
    """最新メッセージ列の末尾連続bot投稿数（投稿直前再判定用）。

    ピン反応・VC挨拶など免除投稿は数えず、その先も見る。
    """
    url = f"{API_BASE}/channels/{channel_id}/messages?limit={limit}"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bot {token}",
        "User-Agent": "VRC-Responder/0.1 (GitHub Actions)"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        messages = json.loads(resp.read().decode("utf-8"))
    ignore = {str(x) for x in (ignore_message_ids or [])}
    trailing = 0
    for msg in messages:  # newest first
        if str(msg.get("id") or "") in ignore:
            continue
        author = str((msg.get("author") or {}).get("id") or "")
        if bot_id and author == str(bot_id):
            trailing += 1
        else:
            break
    return trailing


def item_kind(item):
    kind = item.get("kind")
    return kind if kind in ("reply", "transfer", "reaction") \
        else "reply"


def dedupe_key(item):
    return str(item.get("dedupe_key")
               or f"{item_kind(item)}:{item.get('target_message_id','')}")


def retire_file(ledger, failed_ids, attempts, path, item, now, error):
    """Retire an outbox file like a permanent failure.

    Reply failures go to failed_message_ids (candidate exclusion);
    transfer failures go to transfer_failed_ids so they never block
    the human message's own reply. Attempts are keyed by dedupe_key.
    """
    target = str(item.get("target_message_id", ""))
    kind = item_kind(item)
    key = dedupe_key(item)
    if kind == "transfer":
        ledger.setdefault("transfer_failed_ids", []).append(target)
    elif kind == "reaction":
        # A failed reaction must not block a later text reply to
        # the same message, so it gets its own failed list rather
        # than failed_message_ids (which excludes candidates).
        ledger.setdefault("reaction_failed_ids", []).append(target)
    else:
        ledger["failed_message_ids"].append(target)
    failed_ids.add(key)
    ledger["failed_posts"].append({
        "failed_at": now.isoformat(),
        "kind": kind,
        "dedupe_key": key,
        "channel_id": str(item.get("channel_id", "")),
        "target_message_id": target,
        "reason": item.get("reason", ""),
        "component": item.get("component", ""),
        "error": error,
        "dry_run": False,
    })
    attempts.pop(key, None)
    attempts.pop(target, None)
    return target


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("files", nargs="+")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ledger", default=DEFAULT_LEDGER)
    parser.add_argument("--archive-dir", default=DEFAULT_ARCHIVE_DIR)
    parser.add_argument("--failed-dir", default=DEFAULT_FAILED_DIR)
    parser.add_argument("--attempts-file", default=None,
                        help="default: outbox_attempts.json next to "
                             "the ledger file")
    parser.add_argument("--now", default=None,
                        help="override current time (ISO-8601, tests only)")
    args = parser.parse_args()
    if args.dry_run and (
            os.path.abspath(args.ledger)
            == os.path.abspath(DEFAULT_LEDGER)
            or os.path.abspath(args.archive_dir)
            == os.path.abspath(DEFAULT_ARCHIVE_DIR)):
        # A dry run still records into the ledger it is given and
        # archives outbox files; against the real ledger that
        # would mark targets replied and consume cap. Tests pass
        # explicit temp paths.
        print("ERROR: --dry-run requires explicit --ledger and "
              "--archive-dir outside the real state",
              file=sys.stderr)
        return 2

    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token and not args.dry_run:
        print("DISCORD_BOT_TOKEN is not set", file=sys.stderr)
        return 1

    config = load_json(CONFIG_PATH, {})
    limits_cfg = config.get("limits", {})
    # 上限式の正本は cap_accounting.cap_status_b2（B2式）。
    cooldown_minutes = config.get("limits", {}).get(
        "cooldown_minutes", 0)
    interval_seconds = limits_cfg.get("interval_seconds", 0)
    failsafe = config.get("failsafe", {})
    max_pending_hours = failsafe.get("max_pending_hours", 24)
    max_attempts = failsafe.get("max_attempts", 48)
    now = parse_ts(args.now) if args.now else datetime.now(timezone.utc)
    ledger = load_json(args.ledger, {"replied_message_ids": [], "posts": []})
    ledger.setdefault("replied_message_ids", [])
    ledger.setdefault("posts", [])
    ledger.setdefault("failed_message_ids", [])
    ledger.setdefault("failed_posts", [])
    ledger.setdefault("transfer_message_ids", [])
    ledger.setdefault("transfer_failed_ids", [])
    ledger.setdefault("reacted_message_ids", [])
    ledger.setdefault("reaction_failed_ids", [])
    replied = set(str(x) for x in ledger["replied_message_ids"])
    transferred = set(str(x) for x in ledger["transfer_message_ids"])
    reacted = set(str(x) for x in ledger["reacted_message_ids"])
    failed_ids = {f"reply:{x}" for x in ledger["failed_message_ids"]}
    failed_ids |= {
        f"transfer:{x}" for x in ledger["transfer_failed_ids"]}
    failed_ids |= {
        f"reaction:{x}" for x in ledger["reaction_failed_ids"]}
    ledger.setdefault("duplicate_incidents", [])

    attempts_path = args.attempts_file or os.path.join(
        os.path.dirname(os.path.abspath(args.ledger)),
        "outbox_attempts.json")
    attempts = load_json(attempts_path, {})
    if not isinstance(attempts, dict):
        attempts = {}
    attempts_changed = False

    def record_attempt(target, reason):
        nonlocal attempts_changed
        entry = attempts.get(target) or {}
        entry["attempts"] = int(entry.get("attempts", 0)) + 1
        entry.setdefault("first_attempt_at", now.isoformat())
        entry["last_attempt_at"] = now.isoformat()
        entry["last_reason"] = reason
        attempts[target] = entry
        attempts_changed = True

    def drop_attempt(target):
        nonlocal attempts_changed
        if target in attempts:
            del attempts[target]
            attempts_changed = True

    # Load every queued item up front and process mentions first
    # (their priority in select_target.py), then oldest first, so a
    # sweep with room for only one post spends it on the mention.
    queue = []
    for path in args.files:
        item = load_json(path, None)
        if not item:
            print(f"WARNING: unreadable outbox file {path}; skipped")
            continue
        queue.append((path, item))

    def queue_key(entry):
        _, item = entry
        try:
            created = parse_ts(str(item.get("created_at", "")))
        except ValueError:
            created = now
        priority = {"mention": 0, "dengon_ack": 0,
                    "transfer": 1}.get(
            item.get("reason"), 2)
        return (priority, created)

    queue.sort(key=queue_key)

    failed = False
    changed = False
    # Duplicate-incident accounting (spec 2026-12-06 03:02): record
    # any target posted more than once; cap_accounting excludes all
    # of its posts from the cap from now on (consumption zero).
    for incident in cap_accounting.new_incidents(ledger, now):
        ledger["duplicate_incidents"].append(incident)
        changed = True
        print(f"duplicate incident recorded: target "
              f"{incident['target_message_id']} posted "
              f"{incident['posts']} times; excluded from cap "
              f"accounting")
    for path, item in queue:
        target = str(item.get("target_message_id", ""))
        channel_id = str(item.get("channel_id", ""))
        content = (item.get("content") or "").strip()
        kind = item_kind(item)
        key = dedupe_key(item)
        # Attempts keep the legacy target-id key for replies;
        # transfers use their dedupe key so the two never collide.
        attempt_key = target if kind == "reply" else key
        if kind == "reaction":
            # Reaction items (spec 2026-12-06 23:49 JST): no text
            # is posted, so none of the reply machinery applies --
            # no hourly cap, no cooldown, no consecutive limit,
            # and cap consumption is zero (cap_accounting counts
            # kind="reply" only). Dedupe is the ledger's
            # reacted_message_ids: at most one reaction per
            # message, ever. The same failsafe bounds (pending
            # age / attempt count) retire stale items.
            emoji = str(item.get("emoji") or "").strip()
            if not target or not channel_id or not emoji:
                print(f"WARNING: incomplete reaction file {path}; "
                      f"skipped")
                continue
            if target in reacted:
                print(f"skip {path}: target {target} already "
                      f"reacted")
                drop_attempt(attempt_key)
                continue
            if key in failed_ids and not item.get("requeued_at"):
                print(f"skip {path}: {key} previously failed; "
                      f"not retrying")
                drop_attempt(attempt_key)
                continue
            try:
                r_created = parse_ts(str(item.get("created_at", "")))
            except ValueError:
                r_created = None
            r_expired = (
                r_created is not None
                and now - r_created > timedelta(
                    hours=max_pending_hours))
            r_over = int((attempts.get(attempt_key) or {})
                         .get("attempts", 0)) >= max_attempts
            if r_expired or r_over:
                retire_file(
                    ledger, failed_ids, attempts, path, item, now,
                    f"expired: pending over {max_pending_hours}h "
                    f"without reacting" if r_expired else
                    f"retry limit reached ({max_attempts} attempts)")
                changed = True
                attempts_changed = True
                os.makedirs(args.failed_dir, exist_ok=True)
                dest = os.path.join(
                    args.failed_dir, os.path.basename(path))
                os.replace(path, dest)
                print(f"retired {path}: reaction bounds reached; "
                      f"archived to {dest}", file=sys.stderr)
                continue
            r_resend = (
                int((attempts.get(attempt_key) or {})
                    .get("attempts", 0)) >= 1
                or "requeued_at" in item)
            try:
                if not args.dry_run:
                    add_reaction(token, channel_id, target, emoji)
            except urllib.error.HTTPError as exc:
                detail = http_error_detail(exc)
                # 400 here means the emoji itself was rejected
                # (unknown custom emoji): retrying cannot fix it,
                # so it is permanent for reactions, like 401/403/
                # 404. Other codes stay transient.
                if exc.code in PERMANENT_HTTP_CODES \
                        or exc.code == 400:
                    retire_file(ledger, failed_ids, attempts, path,
                                item, now, detail)
                    changed = True
                    attempts_changed = True
                    os.makedirs(args.failed_dir, exist_ok=True)
                    dest = os.path.join(
                        args.failed_dir, os.path.basename(path))
                    os.replace(path, dest)
                    print(f"ERROR reacting {path}: {detail}; "
                          f"recorded as permanent failure, "
                          f"archived to {dest}", file=sys.stderr)
                    continue
                print(f"ERROR reacting {path}: {detail}",
                      file=sys.stderr)
                record_attempt(attempt_key, f"send_error: {detail}")
                failed = True
                continue
            except Exception as exc:  # noqa: BLE001
                print(f"ERROR reacting {path}: {exc}",
                      file=sys.stderr)
                record_attempt(attempt_key, f"send_error: {exc}")
                failed = True
                continue
            drop_attempt(attempt_key)
            ledger["reacted_message_ids"].append(target)
            reacted.add(target)
            ledger["posts"].append({
                "posted_at": now.isoformat(),
                "kind": "reaction",
                "dedupe_key": key,
                "channel_id": channel_id,
                "target_message_id": target,
                "emoji": emoji,
                "reason": item.get("reason", ""),
                "component": item.get("component", ""),
                "resend": bool(r_resend),
                "dry_run": bool(args.dry_run),
            })
            changed = True
            os.makedirs(args.archive_dir, exist_ok=True)
            dest = os.path.join(
                args.archive_dir, os.path.basename(path))
            os.replace(path, dest)
            print(f"reacted {emoji} to {target} in {channel_id}")
            continue
        if not target or not channel_id or not content:
            print(f"WARNING: incomplete outbox file {path}; skipped")
            continue
        if kind == "reply" and target in replied and not \
                third_structure.re_replyable(ledger, target):
            print(f"skip {path}: target {target} already replied")
            drop_attempt(attempt_key)
            continue
        if kind == "transfer" and target in transferred:
            print(f"skip {path}: transfer {target} already posted")
            drop_attempt(attempt_key)
            continue
        if key in failed_ids and not item.get("requeued_at"):
            print(f"skip {path}: {key} previously failed; "
                  f"not retrying")
            drop_attempt(attempt_key)
            continue
        # A requeued_at marker is an explicit operator requeue of a
        # permanently-failed file (e.g. after a poster fix); the
        # ledger failure record stays as history, the retry runs.
        # Failsafe bounds: a reply that has been pending too long, or
        # retried too many times, is retired instead of posted late /
        # retried forever. Checked before the transient guards so an
        # expired file leaves the outbox even while a guard is shut.
        try:
            created_at = parse_ts(str(item.get("created_at", "")))
        except ValueError:
            created_at = None
        if created_at is not None and now - created_at > timedelta(
            hours=max_pending_hours
        ):
            retire_file(ledger, failed_ids, attempts, path, item, now,
                        f"expired: pending over {max_pending_hours}h "
                        f"without posting")
            changed = True
            attempts_changed = True
            os.makedirs(args.failed_dir, exist_ok=True)
            dest = os.path.join(args.failed_dir, os.path.basename(path))
            os.replace(path, dest)
            print(f"retired {path}: pending over {max_pending_hours}h; "
                  f"archived to {dest}", file=sys.stderr)
            continue
        if int((attempts.get(attempt_key) or {})
               .get("attempts", 0)) >= max_attempts:
            retire_file(ledger, failed_ids, attempts, path, item, now,
                        f"retry limit reached ({max_attempts} attempts)")
            changed = True
            attempts_changed = True
            os.makedirs(args.failed_dir, exist_ok=True)
            dest = os.path.join(args.failed_dir, os.path.basename(path))
            os.replace(path, dest)
            print(f"retired {path}: retry limit reached; "
                  f"archived to {dest}", file=sys.stderr)
            continue
        # A failsafe resend (this file was already processed in an
        # earlier run, or was explicitly re-queued) and mention
        # replies are exempt from the hourly cap and the cooldown,
        # and consume nothing from either (spec 2026-12-06 03:00).
        # 再送免除は送信試行失敗・requeue のみ。上限/cooldown
        # 待ちで記録された attempt は免除対象にしない（上限迂回防止）。
        _att = attempts.get(attempt_key) or {}
        is_resend = (
            str(_att.get("last_reason", "")).startswith("send_error")
            or "requeued_at" in item
        )
        component = None
        if kind == "reply":
            if item.get("reason") in ("mention", "dengon_ack"):
                component = "response"
            elif item.get("component") in ("recent", "longterm",
                                           "post"):
                component = item["component"]
            else:
                component = "periodic"
        exempt = cap_accounting.is_exempt_post(item)
        if (kind == "reply" and not exempt
                and item.get("reason") not in ("mention",
                                               "dengon_ack")
                and not is_resend):
            cap_counts = cap_accounting \
                .random_posts_last_hour_by_component(ledger, now)
            b2 = cap_accounting.cap_status_b2(
                ledger, now, limits_cfg)
            if b2.get(f"{component}_blocked"):
                print(f"skip {path}: hourly cap B2 ({component}, "
                      f"counts={cap_counts}) reached; "
                      f"will retry on a later sweep")
                record_attempt(attempt_key, "hourly_cap")
                continue
            last_random = cap_accounting.last_counted_random_time(ledger)
            # cooldown_minutes == 0 means the cooldown is abolished
            # (spec change 2026-12-06 04:15 JST, あ〜る): skip the
            # check entirely so no interval can ever block.
            cooldown_blocked = (
                interval_seconds > 0 and last_random is not None
                and last_random >= now - timedelta(
                    seconds=interval_seconds)
            ) or (
                cooldown_minutes > 0
                and last_random is not None
                and last_random >= now - timedelta(
                    minutes=cooldown_minutes)
            )
            if cooldown_blocked:
                print(f"skip {path}: cooldown active "
                      f"(last counted random reply at "
                      f"{last_random.isoformat()}); "
                      f"will retry on a later sweep")
                record_attempt(attempt_key, "cooldown")
                continue
        if kind == "transfer":
            # Append the bunshin reply URL when that reply is
            # already in the ledger (normally queued just before
            # this notice in the same sweep). The notice itself
            # carries the original + human-reply URLs from cron.
            guild_id = str(item.get("guild_id")
                           or config.get("guild_id") or "")
            for post in reversed(ledger.get("posts", [])):
                if (str(post.get("target_message_id")) == target
                        and post.get("kind", "reply") == "reply"
                        and post.get("bot_message_id")
                        and guild_id):
                    reply_channel = str(
                        post.get("channel_id")
                        or item.get("original_channel_id") or "")
                    url = (f"https://discord.com/channels/{guild_id}/"
                           f"{reply_channel}/{post['bot_message_id']}")
                    if url not in content:
                        content = f"{content}\n分身の返信: {url}"
                    break
        # 投稿直前の連続再判定（ランダム系＋投稿ラベル、応答系
        # のみ除外）。転送投稿も対象で、判定は宛先チャンネル
        # （日記！転送ならざつだん！）で行う（2026-12-08 10:29
        # JST あ〜る指摘: 転送免除でざつだん！が連続投稿だらけ
        # になっていた）。
        dest_channel_id = str(
            item.get("forward_to_channel_id") or channel_id)
        if (kind == "reply" and not exempt
                and item.get("reason") not in ("mention",
                                               "dengon_ack")
                and not args.dry_run and token):
            try:
                trailing = trailing_bot_posts(
                    token, dest_channel_id,
                    str(config.get("bot_application_id") or ""),
                    ignore_message_ids=cap_accounting
                    .consecutive_exempt_bot_message_ids(ledger))
            except Exception as exc:  # noqa: BLE001
                print(f"WARNING: consecutive recheck failed: {exc}",
                      file=sys.stderr)
                trailing = 0
            limit = int(limits_cfg.get(
                "max_consecutive_text_replies", 2) or 0)
            chan_cfg = next((c for c in config.get("channels", [])
                             if str(c.get("id")) == dest_channel_id),
                            {})
            if (limit > 0 and trailing >= limit
                    and chan_cfg.get("kind") != "voice"):
                print(f"skip {path}: consecutive limit recheck "
                      f"({trailing} trailing bot posts); "
                      f"will retry on a later sweep")
                record_attempt(attempt_key, "consecutive")
                continue
        fallback = ""
        posted_channel = channel_id
        forward_to = str(item.get("forward_to_channel_id") or "")
        if kind != "reply":
            forward_to = ""
        try:
            if args.dry_run:
                bot_message_id = f"dry-run-{target}"
                if forward_to:
                    posted_channel = forward_to
                    fallback = "forwarded_reply"
            elif forward_to and forward_to != channel_id:
                # 日記！ forwarded reply: plain post into the
                # forward channel with the target URL, never an
                # in-place message_reference reply.
                guild_id = str(item.get("guild_id")
                               or config.get("guild_id") or "")
                plain = content
                if guild_id:
                    url = (f"https://discord.com/channels/"
                           f"{guild_id}/{channel_id}/{target}")
                    if url not in plain:
                        plain = f"{plain}\n対象: {url}"
                bot_message_id = send_message(
                    token, forward_to, plain)
                posted_channel = forward_to
                fallback = "forwarded_reply"
            elif kind == "transfer" or component == "post":
                # 投稿ラベルは自発発言（返信参照なし）。
                bot_message_id = send_message(
                    token, channel_id, content)
            else:
                try:
                    bot_message_id = send_reply(
                        token, channel_id, target, content,
                        guild_id=item.get("guild_id")
                        or config.get("guild_id"))
                except urllib.error.HTTPError as exc:
                    detail = http_error_detail(exc)
                    if ("REPLIES_CANNOT_REPLY_TO_SYSTEM_MESSAGE"
                            not in detail):
                        # Body already consumed; carry the detail
                        # out so the outer handler can record it.
                        exc.discord_detail = detail
                        raise
                    # The target is a system message (the empty-
                    # content webhook "replies" of 2026-12-06):
                    # Discord refuses a message_reference to it,
                    # permanently. Answer with a plain message in
                    # the same channel carrying the target URL, so
                    # the response still lands where it belongs.
                    guild_id = str(item.get("guild_id")
                                   or config.get("guild_id") or "")
                    plain = content
                    if guild_id:
                        plain = (
                            f"{content}\n対象: https://discord.com"
                            f"/channels/{guild_id}/{channel_id}/"
                            f"{target}")
                    print(f"reply reference refused for {target} "
                          f"({detail}); posting plain fallback",
                          file=sys.stderr)
                    try:
                        bot_message_id = send_message(
                            token, channel_id, plain)
                        fallback = "plain_system_message"
                    except urllib.error.HTTPError as exc2:
                        # Bot may lack Send Messages in that
                        # channel (fortune channel, 2026-12-06:
                        # HTTP 403 code=50013). Last resort: the
                        # response module's forward channel, with
                        # the target URL already in the text.
                        forward_id = str(
                            (config.get("response_module") or {})
                            .get("forward_channel_id") or "")
                        if exc2.code != 403 or not forward_id \
                                or forward_id == channel_id \
                                or item.get(
                                    "suppress_forward_fallback"):
                            raise
                        print(f"plain fallback refused in "
                              f"{channel_id} "
                              f"({http_error_detail(exc2)}); "
                              f"posting to forward channel",
                              file=sys.stderr)
                        bot_message_id = send_message(
                            token, forward_id, plain)
                        fallback = "plain_system_message_forwarded"
                        posted_channel = forward_id
        except urllib.error.HTTPError as exc:
            detail = (getattr(exc, "discord_detail", None)
                      or http_error_detail(exc))
            if exc.code in PERMANENT_HTTP_CODES:
                # Permanent failure (e.g. no post permission in a
                # mention-scan channel): record it and archive the
                # outbox file under failed/ so it is never retried.
                retire_file(ledger, failed_ids, attempts, path, item,
                            now, detail)
                changed = True
                attempts_changed = True
                os.makedirs(args.failed_dir, exist_ok=True)
                dest = os.path.join(args.failed_dir,
                                    os.path.basename(path))
                os.replace(path, dest)
                print(f"ERROR posting {path}: {detail}; "
                      f"recorded as permanent failure, archived to "
                      f"{dest}", file=sys.stderr)
                continue
            print(f"ERROR posting {path}: {detail}", file=sys.stderr)
            record_attempt(attempt_key, f"send_error: {detail}")
            failed = True
            continue
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR posting {path}: {exc}", file=sys.stderr)
            record_attempt(attempt_key, f"send_error: {exc}")
            failed = True
            continue
        drop_attempt(attempt_key)
        if kind == "transfer":
            ledger["transfer_message_ids"].append(target)
            transferred.add(target)
        else:
            ledger["replied_message_ids"].append(target)
            replied.add(target)
        ledger["posts"].append({
            "posted_at": now.isoformat(),
            "kind": kind,
            "dedupe_key": key,
            "channel_id": posted_channel,
            "target_message_id": target,
            "bot_message_id": bot_message_id,
            "reason": item.get("reason", ""),
            "component": component or "",
            "resend": bool(is_resend),
            "dry_run": bool(args.dry_run),
            **({"fallback": fallback} if fallback else {}),
            **({k: item[k] for k in (
                "vc_participant_id", "vc_participant_name",
                "vc_event_message_id", "vc_event_at",
                "exempt_kind", "cap_exempt",
                "consecutive_exempt")
               if item.get(k)}),
            **({"forward_to_channel_id": forward_to,
                "target_channel_id": channel_id}
               if forward_to else {}),
        })
        changed = True
        # Persist per post, before archiving: a crash later in the
        # sweep must not leave a posted reply with no ledger record
        # (the next sweep would post it again).
        save_json(args.ledger, ledger)
        os.makedirs(args.archive_dir, exist_ok=True)
        dest = os.path.join(args.archive_dir, os.path.basename(path))
        os.replace(path, dest)
        print(f"posted {kind} for {target} in {channel_id} "
              f"(bot message {bot_message_id})")

    if changed:
        save_json(args.ledger, ledger)
        print("ledger updated")
    if attempts_changed:
        save_json(attempts_path, attempts)
        print("attempts updated")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
