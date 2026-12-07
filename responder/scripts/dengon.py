#!/usr/bin/env python3
"""伝言モジュール (message relay) for reply/response workers.

Spec: MODULES.md 伝言モジュール
(2026-12-08 07:57 JST, あ〜る指示).  When someone says
something with relay intent (「○○に伝えて」「○○が来たら
言っておいて」等) during reply/response judgment, the worker
saves the message here; when the addressee next speaks (reply
candidate / response trigger), the worker checks for pending
relays and passes it on naturally (「○○がこう言ってたよ〜」).

Mechanical boundary (this script):
  record(recipient, sender, content, ...)
      Append the relay to the knowledge module's 伝言 component
      (responder/knowledge/dengon/YYYY-MM-DD.md) with addressee,
      sender, content and timestamp.  The addressee name is
      resolved against the permanent module's crew components
      (filename slug / profile heading / 呼び名) by exact match;
      an ambiguous or unknown name is stored unresolved and is
      never force-delivered to a guessed person.
  pending(author, author_id)
      List undelivered relays addressed to this author.  Match
      is by Discord author ID, by resolved crew slug, or by
      exact addressee-name equality -- never by fuzzy guessing.
  delivered(id)
      Append a delivery marker so the same relay is never
      passed on twice.  Markers live in the knowledge store's
      day file even when the relay entry itself has rotated to
      the log module, so old relays stay deliverable exactly
      once.

Intent detection and the natural wording (both the receipt
acknowledgement and the relay itself) are LLM work and stay in
the worker instructions.  A relay request is not a judgment
rejection target: it is saved and acknowledged in place.

Broadcast relays (2026-12-08 08:06 JST, あ〜る指示): a relay
addressed to 「みんな」 is announced first in text (the VC text
chat when recent VC joiners are visible, otherwise ざつだん！),
then reminded 2-3 times at 1-2 hour intervals for people who
joined VC or recently took part in chat that day.  Notification
count and last-notification time are recorded; wording is varied
naturally by the worker, never mechanically repeated.

CLI:
  dengon.py record --recipient NAME --sender NAME --content TEXT
      [--recipient-id ID] [--sender-id ID]
      [--source-message-id ID] [--broadcast]
      [--reminder-max 2|3] [--reminder-interval-minutes 60..120]
      [--component recent|periodic|longterm|response]
  dengon.py pending --author NAME [--author-id ID]
  dengon.py delivered --id ID [--delivered-to NAME]
  dengon.py broadcast-due [--snapshot PATH]
  dengon.py broadcast-notified --id ID [--channel-id ID]
      [--audience TEXT]
"""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))

COMPONENTS = ("recent", "periodic", "longterm", "response")
DENGON_COMPONENT = "dengon"
BROADCAST_RECIPIENTS = {"みんな", "みんなに", "全員", "everyone"}
TEXT_CHANNEL_ID = "1449210377912061992"  # ざつだん！
VC_TEXT_CHANNEL_ID = "1449169222050648169"  # りびんぐ＆寝室
CHAT_CHANNEL_IDS = {
    TEXT_CHANNEL_ID, "1541575013696806982", "1515948358328389654",
    VC_TEXT_CHANNEL_ID, "1578822265477275900",
    "1575402674193436744", "1541829247629533324",
    "1449205987587133592",
}
DEFAULT_REMINDER_MAX = 3
DEFAULT_REMINDER_INTERVAL_MINUTES = 90

_ENTRY_RE = re.compile(
    r"^- 伝言ID: (?P<id>[0-9a-f]{12}) / 宛先: (?P<recipient>.+?)"
    r" / 宛先slug: (?P<slug>\S+) / 宛先ID: (?P<recipient_id>\S+)"
    r" / 送信者: (?P<sender>.+?) / 送信者ID: (?P<sender_id>\S+)"
    r" / 内容: (?P<content>.+?) / 日時: (?P<at>\S+)"
    r"(?: / 種別: (?P<kind>\S+))?"
    r"(?: / リマインド上限: (?P<reminder_max>\d+))?"
    r"(?: / リマインド間隔分: (?P<reminder_interval>\d+))?"
    r"(?: / component=(?P<component>\S+))?$")
_MARKER_RE = re.compile(r"^- 配送済: 伝言ID: ([0-9a-f]{12})\b")
_NOTIFY_RE = re.compile(
    r"^- 通知: 伝言ID: (?P<id>[0-9a-f]{12}) / 回数: (?P<count>\d+)"
    r" / 種別: (?P<kind>\S+) / 日時: (?P<at>\S+)"
    r"(?: / チャンネルID: (?P<channel_id>\S+))?"
    r"(?: / 対象: (?P<audience>.+))?$")


def _clean(value, field, limit, required=True):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(field + " must be a string")
    # One physical line per field: a recorded entry must not be
    # able to forge further dengon entries or delivery markers.
    # The " / " separator is also flattened so field parsing
    # stays unambiguous.
    value = re.sub(r"\s+", " ", value).strip()
    value = value.replace(" / ", "／")
    if required and not value:
        raise ValueError(field + " must not be empty")
    if len(value) > limit:
        raise ValueError(
            field + " must be at most %d characters" % limit)
    return value


def _moment(now):
    if now:
        moment = now
        if isinstance(moment, str):
            moment = datetime.fromisoformat(
                moment.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=JST)
        return moment.astimezone(JST)
    return datetime.now(JST)


def crew_aliases(repo):
    """slug -> set of exact names from permanent crew profiles.

    Aliases are the filename slug, the profile heading name
    (「# 恒久：<slug>（<呼び名>）」) and any 「呼び名は「X」」
    declaration.  Exact match only; no fuzzy matching, so an
    ambiguous addressee is never guessed.
    """
    permanent = os.path.join(repo, "responder", "permanent")
    out = {}
    if not os.path.isdir(permanent):
        return out
    for name in sorted(os.listdir(permanent)):
        if not name.endswith(".md") or name == "INDEX.md":
            continue
        slug = name[:-3]
        aliases = {slug}
        try:
            with open(os.path.join(permanent, name),
                      encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            text = ""
        head = re.search(r"^#\s*恒久[:：]\s*(\S+?)(?:（(.+?)）)?\s*$",
                         text, re.M)
        if head:
            aliases.add(head.group(1))
            if head.group(2):
                aliases.add(head.group(2))
        for call in re.findall(r"呼び名は「(.+?)」", text):
            aliases.add(call)
        out[slug] = aliases
    return out


def resolve_recipient(repo, name):
    """Resolve an addressee name to a crew slug by exact match.

    Returns {"matched": slug or None, "ambiguous": bool,
    "candidates": [slug, ...]}.  Multiple exact matches are
    ambiguous and must not be force-delivered.
    """
    name = _clean(name, "recipient", 100)
    hits = [slug for slug, aliases in crew_aliases(repo).items()
            if any(name.lower() == alias.lower()
                   for alias in aliases)]
    return {
        "matched": hits[0] if len(hits) == 1 else None,
        "ambiguous": len(hits) > 1,
        "candidates": hits,
    }


def _dengon_files(repo):
    files = []
    for store in ("knowledge", "logarchive"):
        comp_dir = os.path.join(
            repo, "responder", store, DENGON_COMPONENT)
        if not os.path.isdir(comp_dir):
            continue
        for name in sorted(os.listdir(comp_dir)):
            if name.endswith(".md"):
                files.append((store, os.path.join(
                    "responder", store, DENGON_COMPONENT, name)))
    return files


def _scan(repo):
    """All relay entries and delivered IDs across both stores."""
    entries = []
    delivered_ids = set()
    notifications = {}
    for store, rel in _dengon_files(repo):
        try:
            with open(os.path.join(repo, rel),
                      encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            continue
        for line in lines:
            marker = _MARKER_RE.match(line)
            if marker:
                delivered_ids.add(marker.group(1))
                continue
            notify = _NOTIFY_RE.match(line)
            if notify:
                item = notify.groupdict()
                item["count"] = int(item["count"])
                notifications.setdefault(item["id"], []).append(item)
                continue
            match = _ENTRY_RE.match(line)
            if match:
                entry = match.groupdict()
                entry["store"] = store
                entry["path"] = rel.replace(os.sep, "/")
                for key in ("slug", "recipient_id", "sender_id"):
                    if entry[key] == "-":
                        entry[key] = ""
                entry["kind"] = entry.get("kind") or "personal"
                entry["reminder_max"] = int(
                    entry.get("reminder_max") or 0)
                entry["reminder_interval"] = int(
                    entry.get("reminder_interval") or 0)
                entries.append(entry)
    for items in notifications.values():
        items.sort(key=lambda item: item["count"])
    return entries, delivered_ids, notifications


def _append_line(repo, day, line):
    rel = os.path.join(
        "responder", "knowledge", DENGON_COMPONENT,
        day.isoformat() + ".md")
    path = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            body = fh.read()
        if body and not body.endswith("\n"):
            body += "\n"
        body += line + "\n"
    else:
        body = ("# 知見：伝言（伝言モジュール。宛先が来た時に"
                "「○○がこう言ってたよ〜」と伝える） %s\n\n%s\n"
                % (day.isoformat(), line))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    return rel.replace(os.sep, "/")


def record(repo, recipient, sender, content, recipient_id="",
           sender_id="", source_message_id="", component="",
           broadcast=False,
           reminder_max=DEFAULT_REMINDER_MAX,
           reminder_interval_minutes=
           DEFAULT_REMINDER_INTERVAL_MINUTES,
           now=None):
    """Save a relay into the knowledge 伝言 component.

    Idempotent for the same source message (or the same
    sender + addressee + content when no source ID is given),
    so a re-woken worker never stores the same relay twice.
    """
    recipient = _clean(recipient, "recipient", 100)
    sender = _clean(sender, "sender", 100)
    content = _clean(content, "content", 1000)
    recipient_id = _clean(recipient_id, "recipient_id", 30,
                          required=False)
    sender_id = _clean(sender_id, "sender_id", 30, required=False)
    source_message_id = _clean(source_message_id,
                               "source_message_id", 30,
                               required=False)
    component = _clean(component, "component", 20, required=False)
    if component and component not in COMPONENTS:
        raise ValueError(
            "component must be one of: " + ", ".join(COMPONENTS))
    moment = _moment(now)
    is_broadcast = bool(broadcast) or recipient in BROADCAST_RECIPIENTS
    if is_broadcast:
        recipient = "みんな"
        recipient_id = ""
        if reminder_max not in (2, 3):
            raise ValueError("reminder_max must be 2 or 3")
        if not 60 <= int(reminder_interval_minutes) <= 120:
            raise ValueError(
                "reminder_interval_minutes must be 60..120")
        reminder_interval_minutes = int(reminder_interval_minutes)

    resolution = ({"matched": None, "ambiguous": False}
                  if is_broadcast else
                  resolve_recipient(repo, recipient))
    slug = resolution["matched"] or ""

    key = source_message_id or "|".join(
        [sender_id or sender, recipient_id or slug or recipient,
         content])
    relay_id = hashlib.sha256(
        ("dengon:" + key).encode("utf-8")).hexdigest()[:12]

    entries, _delivered, _notifications = _scan(repo)
    for entry in entries:
        if entry["id"] == relay_id:
            return {
                "id": relay_id,
                "recorded": False,
                "duplicate": True,
                "recipient": recipient,
                "recipient_slug": entry["slug"],
                "recipient_resolved": bool(entry["slug"]),
                "ambiguous": resolution["ambiguous"],
                "broadcast": entry["kind"] == "broadcast",
                "kind": entry["kind"],
                "reminder_max": entry["reminder_max"],
                "reminder_interval_minutes":
                    entry["reminder_interval"],
                "path": entry["path"],
                "publish_paths": [],
            }

    parts = [
        "伝言ID: " + relay_id,
        "宛先: " + recipient,
        "宛先slug: " + (slug or "-"),
        "宛先ID: " + (recipient_id or "-"),
        "送信者: " + sender,
        "送信者ID: " + (sender_id or "-"),
        "内容: " + content,
        "日時: " + moment.isoformat(timespec="seconds"),
    ]
    if is_broadcast:
        parts.extend([
            "種別: broadcast",
            "リマインド上限: %d" % reminder_max,
            "リマインド間隔分: %d" % reminder_interval_minutes,
        ])
    if component:
        parts.append("component=" + component)
    rel = _append_line(repo, moment.date(), "- " + " / ".join(parts))
    return {
        "id": relay_id,
        "recorded": True,
        "duplicate": False,
        "recipient": recipient,
        "recipient_slug": slug,
        "recipient_resolved": bool(slug),
        "ambiguous": resolution["ambiguous"],
        "broadcast": is_broadcast,
        "kind": "broadcast" if is_broadcast else "personal",
        "reminder_max": reminder_max if is_broadcast else 0,
        "reminder_interval_minutes":
            reminder_interval_minutes if is_broadcast else 0,
        "path": rel,
        "publish_paths": [rel],
    }


def pending(repo, author, author_id=""):
    """Undelivered relays addressed to this author.

    Match by Discord author ID, by resolved crew slug, or by
    exact addressee-name equality.  An unresolved/ambiguous
    addressee only matches on exact name or ID, never by guess.
    """
    author = _clean(author, "author", 100)
    author_id = _clean(author_id, "author_id", 30, required=False)
    author_slug = resolve_recipient(repo, author)["matched"] or ""
    entries, delivered_ids, _notifications = _scan(repo)
    out = []
    for entry in entries:
        if entry["id"] in delivered_ids:
            continue
        if entry["kind"] == "broadcast":
            continue
        if author_id and entry["recipient_id"] == author_id:
            pass
        elif author_slug and entry["slug"] == author_slug:
            pass
        elif entry["recipient"].lower() == author.lower():
            pass
        else:
            continue
        out.append({
            "id": entry["id"],
            "recipient": entry["recipient"],
            "sender": entry["sender"],
            "content": entry["content"],
            "at": entry["at"],
            "path": entry["path"],
        })
    return {"author": author, "count": len(out), "pending": out}


def delivered(repo, relay_id, delivered_to="", now=None):
    """Mark a relay delivered so it is never passed on twice."""
    relay_id = _clean(relay_id, "id", 30)
    delivered_to = _clean(delivered_to, "delivered_to", 100,
                          required=False)
    moment = _moment(now)
    entries, delivered_ids, _notifications = _scan(repo)
    if relay_id in delivered_ids:
        return {
            "id": relay_id,
            "delivered": False,
            "duplicate": True,
            "publish_paths": [],
        }
    entry = next((item for item in entries
                  if item["id"] == relay_id), None)
    if entry is None:
        raise ValueError("unknown dengon id: " + relay_id)
    if entry["kind"] == "broadcast":
        raise ValueError(
            "broadcast relay uses broadcast_notified, not delivered")
    line = "- 配送済: 伝言ID: %s / 配送日時: %s" % (
        relay_id, moment.isoformat(timespec="seconds"))
    if delivered_to:
        line += " / 配送先: " + delivered_to
    rel = _append_line(repo, moment.date(), line)
    return {
        "id": relay_id,
        "delivered": True,
        "duplicate": False,
        "path": rel,
        "publish_paths": [rel],
    }

def _parse_moment(value):
    try:
        return _moment(value)
    except (TypeError, ValueError):
        return None


def _latest_snapshot(repo, snapshot=""):
    if snapshot:
        path = snapshot
        if not os.path.isabs(path):
            path = os.path.join(repo, path)
        return path if os.path.isfile(path) else ""
    inbox = os.path.join(repo, "responder", "inbox")
    if not os.path.isdir(inbox):
        return ""
    names = [name for name in os.listdir(inbox)
             if name.startswith("snapshot-") and name.endswith(".json")]
    return os.path.join(inbox, sorted(names)[-1]) if names else ""


def _embed_text(message):
    parts = []
    for embed in message.get("embeds") or []:
        if not isinstance(embed, dict):
            continue
        parts.extend([
            str(embed.get("title") or ""),
            str(embed.get("description") or ""),
            str((embed.get("author") or {}).get("name") or ""),
            str((embed.get("footer") or {}).get("text") or ""),
        ])
        for field in embed.get("fields") or []:
            if isinstance(field, dict):
                parts.append(str(field.get("name") or ""))
                parts.append(str(field.get("value") or ""))
    return "\n".join(part for part in parts if part)


def broadcast_audience(repo, snapshot="", now=None):
    """People visible recently today in chat and/or VC join logs.

    Text participants are human authors in reply-target channels
    during the last three hours of the same JST day.  VC joiners
    are extracted only when voice-log embed bodies are present
    and explicitly say join/参加/入室; otherwise this degrades to
    text participants only.  Names are for natural wording, not
    for forced mentions.
    """
    moment = _moment(now)
    path = _latest_snapshot(repo, snapshot)
    text_people = {}
    vc_people = {}
    if not path:
        return {"snapshot": "", "text_participants": [],
                "vc_participants": [], "participants": []}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = {}
    join_words = ("joined", "join", "参加", "入室", "接続")
    leave_words = ("left", "leave", "退出", "切断")
    for message in data.get("messages") or []:
        at = _parse_moment(message.get("timestamp"))
        if (at is None or at.date() != moment.date()
                or at > moment
                or moment - at > timedelta(hours=3)):
            continue
        channel_id = str(message.get("channel_id") or "")
        parent_id = str(message.get("parent_id") or "")
        if (not message.get("author_bot")
                and not message.get("webhook_id")
                and (channel_id in CHAT_CHANNEL_IDS
                     or parent_id in CHAT_CHANNEL_IDS)):
            author_id = str(message.get("author_id") or "")
            name = str(message.get("author_name") or "")
            if name:
                text_people[author_id or name] = {
                    "id": author_id, "name": name,
                    "last_seen_at": at.isoformat(timespec="seconds"),
                }
        if message.get("channel_name") == "voice-log":
            text = _embed_text(message)
            lowered = text.lower()
            if (not any(word in lowered for word in join_words)
                    or any(word in lowered for word in leave_words)):
                continue
            mentioned_ids = re.findall(r"<@!?(\d+)>", text)
            # Carl-bot-style embeds may put the member in author.
            author_names = []
            for embed in message.get("embeds") or []:
                name = str((embed.get("author") or {}).get(
                    "name") or "").strip()
                if name and name.lower() not in (
                        "carl-bot", "carl-bot logging"):
                    author_names.append(name)
            for index, user_id in enumerate(mentioned_ids):
                vc_people[user_id] = {
                    "id": user_id,
                    "name": (author_names[index]
                             if index < len(author_names) else ""),
                    "last_seen_at": at.isoformat(timespec="seconds"),
                }
            if not mentioned_ids:
                for name in author_names:
                    vc_people.setdefault(name, {
                        "id": "", "name": name,
                        "last_seen_at": at.isoformat(
                            timespec="seconds"),
                    })
    # Fill VC names from text participants when IDs match.
    for person in vc_people.values():
        match = text_people.get(person["id"])
        if match and not person["name"]:
            person["name"] = match["name"]
    participants = {}
    for person in list(text_people.values()) + list(
            vc_people.values()):
        key = person["id"] or person["name"]
        if key:
            participants[key] = person
    return {
        "snapshot": os.path.relpath(path, repo).replace(os.sep, "/"),
        "text_participants": list(text_people.values()),
        "vc_participants": list(vc_people.values()),
        "participants": list(participants.values()),
    }


def broadcast_due(repo, snapshot="", now=None):
    """Broadcast relays whose initial/reminder notice is due.

    The first notice is due immediately when an audience is
    visible (VC joiners or recent text participants today).
    Later reminders are due after the recorded 60-120 minute
    interval, up to the recorded 2-3 reminders.  If nobody is
    visible, the notice stays due rather than being spent into
    an empty room.
    """
    moment = _moment(now)
    audience = broadcast_audience(repo, snapshot=snapshot, now=moment)
    entries, delivered_ids, notifications = _scan(repo)
    due = []
    for entry in entries:
        if entry["kind"] != "broadcast" or entry["id"] in delivered_ids:
            continue
        notices = notifications.get(entry["id"], [])
        count = max([item["count"] for item in notices], default=0)
        reminder_max = entry["reminder_max"] or DEFAULT_REMINDER_MAX
        interval = (entry["reminder_interval"]
                    or DEFAULT_REMINDER_INTERVAL_MINUTES)
        if count > reminder_max:
            continue
        last_at = None
        if notices:
            last = max(notices, key=lambda item: item["count"])
            last_at = _parse_moment(last["at"])
            if (last_at is None or moment - last_at
                    < timedelta(minutes=interval)):
                continue
        if not audience["participants"]:
            continue
        next_count = count + 1
        due.append({
            "id": entry["id"],
            "kind": "broadcast",
            "sender": entry["sender"],
            "sender_id": entry["sender_id"],
            "recipient": entry["recipient"],
            "content": entry["content"],
            "at": entry["at"],
            "notification_count": count,
            "next_notification_count": next_count,
            "notification_kind": (
                "initial" if count == 0 else "reminder"),
            "reminder_number": count,
            "reminder_max": reminder_max,
            "reminder_interval_minutes": interval,
            "last_notified_at": (
                last_at.isoformat(timespec="seconds")
                if last_at else ""),
            "recommended_channel_id": (
                VC_TEXT_CHANNEL_ID if audience["vc_participants"]
                else TEXT_CHANNEL_ID),
            "audience": audience,
            "path": entry["path"],
        })
    return {"count": len(due), "due": due, "audience": audience}


def broadcast_notified(repo, relay_id, channel_id="", audience="",
                       now=None):
    """Record one initial/reminder broadcast notification."""
    relay_id = _clean(relay_id, "id", 30)
    channel_id = _clean(channel_id, "channel_id", 30,
                        required=False)
    audience = _clean(audience, "audience", 500, required=False)
    moment = _moment(now)
    entries, _delivered, notifications = _scan(repo)
    entry = next((item for item in entries
                  if item["id"] == relay_id), None)
    if entry is None:
        raise ValueError("unknown dengon id: " + relay_id)
    if entry["kind"] != "broadcast":
        raise ValueError("not a broadcast relay: " + relay_id)
    notices = notifications.get(relay_id, [])
    count = max([item["count"] for item in notices], default=0)
    reminder_max = entry["reminder_max"] or DEFAULT_REMINDER_MAX
    if count > reminder_max:
        return {
            "id": relay_id, "notified": False, "duplicate": True,
            "finished": True, "notification_count": count,
            "reminder_max": reminder_max, "publish_paths": [],
        }
    next_count = count + 1
    kind = "initial" if count == 0 else "reminder"
    line = ("- 通知: 伝言ID: %s / 回数: %d / 種別: %s / 日時: %s"
            % (relay_id, next_count, kind,
               moment.isoformat(timespec="seconds")))
    if channel_id:
        line += " / チャンネルID: " + channel_id
    if audience:
        line += " / 対象: " + audience
    rel = _append_line(repo, moment.date(), line)
    return {
        "id": relay_id,
        "notified": True,
        "duplicate": False,
        "finished": next_count > reminder_max,
        "notification_count": next_count,
        "notification_kind": kind,
        "reminder_number": count,
        "reminder_max": reminder_max,
        "last_notified_at": moment.isoformat(timespec="seconds"),
        "path": rel,
        "publish_paths": [rel],
    }



def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--recipient", required=True)
    rec.add_argument("--sender", required=True)
    rec.add_argument("--content", required=True)
    rec.add_argument("--recipient-id", default="")
    rec.add_argument("--sender-id", default="")
    rec.add_argument("--source-message-id", default="")
    rec.add_argument("--component", default="")
    rec.add_argument("--broadcast", action="store_true")
    rec.add_argument("--reminder-max", type=int,
                     default=DEFAULT_REMINDER_MAX)
    rec.add_argument("--reminder-interval-minutes", type=int,
                     default=DEFAULT_REMINDER_INTERVAL_MINUTES)
    pen = sub.add_parser("pending")
    pen.add_argument("--author", required=True)
    pen.add_argument("--author-id", default="")
    dele = sub.add_parser("delivered")
    dele.add_argument("--id", required=True)
    dele.add_argument("--delivered-to", default="")
    due = sub.add_parser("broadcast-due")
    due.add_argument("--snapshot", default="")
    notified = sub.add_parser("broadcast-notified")
    notified.add_argument("--id", required=True)
    notified.add_argument("--channel-id", default="")
    notified.add_argument("--audience", default="")
    for item in (rec, pen, dele, due, notified):
        item.add_argument(
            "--repo",
            default=os.path.abspath(os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "..", "..")))
    args = parser.parse_args(argv)
    try:
        if args.command == "record":
            result = record(
                args.repo, args.recipient, args.sender,
                args.content, recipient_id=args.recipient_id,
                sender_id=args.sender_id,
                source_message_id=args.source_message_id,
                component=args.component,
                broadcast=args.broadcast,
                reminder_max=args.reminder_max,
                reminder_interval_minutes=
                args.reminder_interval_minutes)
        elif args.command == "pending":
            result = pending(args.repo, args.author,
                             author_id=args.author_id)
        elif args.command == "broadcast-due":
            result = broadcast_due(args.repo,
                                   snapshot=args.snapshot)
        elif args.command == "broadcast-notified":
            result = broadcast_notified(
                args.repo, args.id, channel_id=args.channel_id,
                audience=args.audience)
        else:
            result = delivered(args.repo, args.id,
                               delivered_to=args.delivered_to)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)},
                         ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, "output": result},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
