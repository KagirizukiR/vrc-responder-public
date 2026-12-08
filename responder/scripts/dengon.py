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
    r"(?: / 開始: (?P<reminder_start>\S+))?"
    r"(?: / 終了: (?P<reminder_end>\S+))?"
    r"(?: / component=(?P<component>\S+))?$")
_MARKER_RE = re.compile(r"^- 配送済: 伝言ID: ([0-9a-f]{12})\b")
_SKIP_RE = re.compile(
    r"^- 見送り: 伝言ID: (?P<id>[0-9a-f]{12}) / 回数: (?P<count>\d+)"
    r" / 種別: (?P<kind>\S+) / 日時: (?P<at>\S+)"
    r"(?: / チャンネルID: (?P<channel_id>\S+))?"
    r"(?: / 対象ID: (?P<participant_id>\S+))?"
    r"(?: / セッションID: (?P<session_id>\S+))?"
    r"(?: / 参加種別: (?P<session_kind>\S+))?"
    r"(?: / 通知キー: (?P<notification_key>\S+))?"
    r"(?: / 直上ID: (?P<latest_message_id>\S+))?"
    r"(?: / 対象: (?P<audience>.+))?$")
_NOTIFY_RE = re.compile(
    r"^- 通知: 伝言ID: (?P<id>[0-9a-f]{12}) / 回数: (?P<count>\d+)"
    r" / 種別: (?P<kind>\S+) / 日時: (?P<at>\S+)"
    r"(?: / チャンネルID: (?P<channel_id>\S+))?"
    r"(?: / 対象ID: (?P<participant_id>\S+))?"
    r"(?: / セッションID: (?P<session_id>\S+))?"
    r"(?: / 参加種別: (?P<session_kind>\S+))?"
    r"(?: / 参加日時: (?P<joined_at>\S+))?"
    r"(?: / 通知キー: (?P<notification_key>\S+))?"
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

_KANJI_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_NUM = r"(?:\d+|[一二三四五六七八九十]+)"
_TIME_EXPR_RE = re.compile(
    r"(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?)?"
    r"|(?:\d{4}年)?\d{1,2}月\d{1,2}日"
    r"(?:\s*(?:午前|午後|朝|昼|夕方|夜|深夜)?\s*"
    r"(?:\d{1,2}(?:時(?:\d{1,2}分|半)?|:\d{2})))?"
    r"|(?:今日|明日|明後日|今夜|明朝|翌朝|今朝)"
    r"(?:の)?\s*(?:午前|午後|朝|昼|夕方|夜|深夜)?\s*"
    r"(?:\d{1,2}(?:時(?:\d{1,2}分|半)?|:\d{2}))?"
    r"|今から\s*(?:" + _NUM + r"\s*時間(?:\s*" + _NUM +
    r"\s*分)?|" + _NUM + r"\s*分|半時間|1時間半)\s*後"
    r"|(?:" + _NUM + r"\s*時間(?:\s*" + _NUM + r"\s*分)?|"
    + _NUM + r"\s*分|半時間|1時間半)\s*後"
    r"|(?:" + _NUM + r"\s*時間(?:\s*" + _NUM + r"\s*分)?|"
    + _NUM + r"\s*分|半時間|1時間半)(?!後)"
    r"|(?:午前|午後|朝|昼|夕方|夜|深夜)?\s*"
    r"\d{1,2}(?:時(?:\d{1,2}分|半)?|:\d{2})"
    r"|今から|今すぐ|すぐ)")


def _number(text):
    text = str(text or "").strip()
    if text.isdigit():
        return int(text)
    if text in _KANJI_NUM:
        return _KANJI_NUM[text]
    if text.startswith("十") and len(text) == 2:
        return 10 + _KANJI_NUM.get(text[1], 0)
    if text.endswith("十") and len(text) == 2:
        return _KANJI_NUM.get(text[0], 0) * 10
    if len(text) == 3 and text[1] == "十":
        return (_KANJI_NUM.get(text[0], 0) * 10
                + _KANJI_NUM.get(text[2], 0))
    raise ValueError("bad number: " + text)


def _relative_delta(text):
    text = re.sub(r"\s+", "", str(text or ""))
    if "半時間" in text:
        return timedelta(minutes=30)
    if "1時間半" in text or "一時間半" in text:
        return timedelta(minutes=90)
    hours = re.search(r"(" + _NUM + r")時間", text)
    minutes = re.search(r"(" + _NUM + r")分", text)
    if not hours and not minutes:
        return None
    return timedelta(
        hours=_number(hours.group(1)) if hours else 0,
        minutes=_number(minutes.group(1)) if minutes else 0)


def _parse_time_expr(text, now, base_date=None):
    """Parse one Japanese time expression without guessing.

    Returns moment plus provenance flags, or an ambiguity reason.
    Bare 1-12時 is ambiguous unless a daypart/date context makes
    the meridiem explicit; callers may still resolve an end time
    from an unambiguous start (21時から1時まで).
    """
    raw = _clean(text, "reminder_time", 200, required=False)
    if not raw:
        return {"ok": False, "reason": "missing"}
    compact = re.sub(r"\s+", "", raw)
    if compact in ("今から", "今すぐ", "すぐ"):
        return {"ok": True, "moment": now, "relative": True,
                "explicit_date": True, "explicit_meridiem": True,
                "text": raw}
    delta = _relative_delta(compact)
    if delta is not None and compact.endswith("後"):
        return {"ok": True, "moment": now + delta,
                "relative": True, "explicit_date": True,
                "explicit_meridiem": True, "text": raw}
    iso = re.fullmatch(
        r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})"
        r"(?:[T ](\d{1,2}):(\d{2})(?::(\d{2}))?)?", compact)
    if iso:
        if iso.group(4) is None:
            return {"ok": False, "reason": "date_without_time",
                    "text": raw}
        try:
            moment = datetime(
                int(iso.group(1)), int(iso.group(2)),
                int(iso.group(3)), int(iso.group(4)),
                int(iso.group(5)), int(iso.group(6) or 0),
                tzinfo=JST)
        except ValueError:
            return {"ok": False, "reason": "invalid_time",
                    "text": raw}
        return {"ok": True, "moment": moment, "relative": False,
                "explicit_date": True, "explicit_meridiem": True,
                "text": raw}

    day = base_date or now.date()
    explicit_date = base_date is not None
    date_match = re.search(
        r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日", compact)
    if date_match:
        year = int(date_match.group(1) or now.year)
        try:
            day = datetime(year, int(date_match.group(2)),
                           int(date_match.group(3)),
                           tzinfo=JST).date()
        except ValueError:
            return {"ok": False, "reason": "invalid_time",
                    "text": raw}
        # A month/day already past with no year usually means
        # next year only at year boundary; otherwise ask back
        # through the past-start check instead of guessing.
        explicit_date = True
    else:
        for word, offset in (("明後日", 2), ("明日", 1),
                             ("明朝", 1), ("翌朝", 1),
                             ("今日", 0), ("今夜", 0),
                             ("今朝", 0)):
            if word in compact:
                day = now.date() + timedelta(days=offset)
                explicit_date = True
                break

    clock = re.search(
        r"(午前|午後|朝|昼|夕方|夜|深夜)?(\d{1,2})"
        r"(?:時(\d{1,2})分|時半|:(\d{2})|時)", compact)
    if not clock:
        return {"ok": False, "reason": "date_without_time",
                "text": raw}
    daypart = clock.group(1) or ""
    if not daypart:
        for word in ("今夜", "明朝", "翌朝", "今朝"):
            if word in compact:
                daypart = word
                break
    hour = int(clock.group(2))
    minute = 30 if "時半" in compact else int(
        clock.group(3) or clock.group(4) or 0)
    if hour > 23 or minute > 59:
        return {"ok": False, "reason": "invalid_time",
                "text": raw}
    explicit_meridiem = hour == 0 or hour > 12
    if daypart in ("午後", "夕方", "夜", "今夜"):
        if hour < 12:
            hour += 12
        explicit_meridiem = True
    elif daypart in ("午前", "朝", "昼", "深夜", "明朝",
                     "翌朝", "今朝"):
        if daypart == "昼" and hour < 12:
            hour += 12
        explicit_meridiem = True
    moment = datetime(day.year, day.month, day.day, hour,
                      minute, tzinfo=JST)
    return {"ok": True, "moment": moment, "relative": False,
            "explicit_date": explicit_date,
            "explicit_meridiem": explicit_meridiem,
            "bare_hour": int(clock.group(2)), "text": raw}


def _window_clarification(reason):
    questions = {
        "missing": "リマインドの開始と終了を教えて？",
        "missing_start": "リマインドは何時から始める？",
        "missing_end": "リマインドは何時まで続ける？",
        "ambiguous_meridiem":
            "その時刻は午前・午後どっち？開始と終了を教えて？",
        "date_without_time":
            "日付は分かったけど、何時から何時まで？",
        "invalid_time": "時刻が読み取れなかった。開始と終了を教えて？",
        "past": "その開始時刻は過ぎてる。いつから始める？",
        "too_long": "期間が長すぎる。開始と終了を確認して？",
        "relative_end":
            "終了の相対時刻は、今から数える？開始から数える？",
    }
    return questions.get(reason, questions["missing"])


def parse_reminder_window(start_text="", end_text="",
                          window_text="", now=None):
    """Resolve a reminder window from the requester's wording."""
    moment = _moment(now)
    start_text = _clean(start_text, "reminder_start", 500,
                        required=False)
    end_text = _clean(end_text, "reminder_end", 500,
                      required=False)
    window_text = _clean(window_text, "reminder_window", 1000,
                         required=False)
    if window_text and not (start_text and end_text):
        now_range = re.search(
            r"今から\s*((?:" + _NUM + r"\s*時間(?:\s*" + _NUM +
            r"\s*分)?|" + _NUM +
            r"\s*分|半時間|1時間半)\s*後)\s*まで", window_text)
        if now_range:
            start_text = start_text or "今から"
            end_text = end_text or now_range.group(1)
        matches = list(_TIME_EXPR_RE.finditer(window_text))
        # Prefer the pair joined by から/〜/-; this keeps other
        # times in the sentence from becoming the window.
        pair = None
        for first, second in zip(matches, matches[1:]):
            between = window_text[first.end():second.start()]
            if re.search(r"から|〜|~|–|—|-", between):
                pair = (first, second)
                break
        if pair is None and len(matches) >= 2:
            pair = (matches[0], matches[1])
        if pair is not None:
            start_text = start_text or pair[0].group(0)
            end_text = end_text or pair[1].group(0)
            # 「21時から2時間まで」: bare duration after から is
            # a length from the start, not a clock time.
            tail = window_text[pair[1].end():pair[1].end() + 4]
            if (not end_text.endswith("後")
                    and _relative_delta(end_text) is not None
                    and "まで" in tail):
                end_text += "後"
                end_is_duration = True
            else:
                end_is_duration = False
        else:
            end_is_duration = False
            if matches and not start_text:
                start_text = matches[0].group(0)
    else:
        end_is_duration = False
    if not start_text:
        reason = "missing_start" if end_text else "missing"
        return {"ok": False, "needs_clarification": True,
                "reason": reason,
                "clarification_question":
                    _window_clarification(reason)}
    if not end_text:
        reason = "missing_end"
        return {"ok": False, "needs_clarification": True,
                "reason": reason,
                "clarification_question":
                    _window_clarification(reason)}
    start = _parse_time_expr(start_text, moment)
    if not start.get("ok"):
        reason = start.get("reason") or "invalid_time"
        return {"ok": False, "needs_clarification": True,
                "reason": reason,
                "clarification_question":
                    _window_clarification(reason)}
    # End inherits the start's date when it only names a clock.
    base_date = (start["moment"].date()
                 if not start.get("relative") else None)
    end = _parse_time_expr(end_text, moment, base_date=base_date)
    if not end.get("ok"):
        reason = end.get("reason") or "invalid_time"
        return {"ok": False, "needs_clarification": True,
                "reason": reason,
                "clarification_question":
                    _window_clarification(reason)}
    start_at, end_at = start["moment"], end["moment"]
    if end_is_duration:
        end_at = start_at + _relative_delta(end_text)
    elif (end.get("relative") and not start.get("relative")
            and start_at > moment + timedelta(minutes=1)):
        # 「21時から2時間後まで」 can count from now or start.
        duration_end = start_at + _relative_delta(end_text)
        if duration_end != end_at and end_at > start_at:
            reason = "relative_end"
            return {"ok": False, "needs_clarification": True,
                    "reason": reason,
                    "clarification_question":
                        _window_clarification(reason)}
        if end_at <= start_at:
            end_at = duration_end
    if not start.get("explicit_meridiem"):
        # A bare end can be resolved by an unambiguous start
        # (21時から1時まで), but a bare start cannot.
        reason = "ambiguous_meridiem"
        return {"ok": False, "needs_clarification": True,
                "reason": reason,
                "clarification_question":
                    _window_clarification(reason)}
    if not end.get("explicit_meridiem"):
        # Try the other meridiem only when it makes a same-day
        # end after the start; otherwise overnight rule below
        # resolves 21時から1時まで to 01:00 next day.
        alt = end_at + timedelta(hours=12)
        if start_at < alt <= start_at + timedelta(hours=12):
            end_at = alt
    if end_at <= start_at:
        end_at += timedelta(days=1)
    if start_at < moment - timedelta(minutes=1):
        reason = "past"
        return {"ok": False, "needs_clarification": True,
                "reason": reason,
                "clarification_question":
                    _window_clarification(reason)}
    if end_at - start_at > timedelta(days=31):
        reason = "too_long"
        return {"ok": False, "needs_clarification": True,
                "reason": reason,
                "clarification_question":
                    _window_clarification(reason)}
    return {
        "ok": True, "needs_clarification": False,
        "start": start_at.isoformat(timespec="seconds"),
        "end": end_at.isoformat(timespec="seconds"),
        "start_text": start_text, "end_text": end_text,
    }


def _format_window(start, end):
    def fmt(value):
        item = _moment(value)
        return "%d月%d日%d:%02d" % (
            item.month, item.day, item.hour, item.minute)
    return fmt(start) + "から" + fmt(end) + "まで"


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
            notify = _NOTIFY_RE.match(line) or _SKIP_RE.match(line)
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


def _record_ack(recipient, content, start="", end=""):
    if start and end:
        return ("了解、%s宛てに%s、VCに来た人へ「%s」って"
                "リマインドするね" % (
                    recipient, _format_window(start, end),
                    content))
    return "了解、%s宛てに「%s」って伝えるね" % (
        recipient, content)


def record(repo, recipient, sender, content, recipient_id="",
           sender_id="", source_message_id="", component="",
           broadcast=False,
           reminder_max=DEFAULT_REMINDER_MAX,
           reminder_interval_minutes=
           DEFAULT_REMINDER_INTERVAL_MINUTES,
           reminder_start="", reminder_end="",
           reminder_window="", vc_reminder=False,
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
    wants_vc_reminder = bool(
        vc_reminder or reminder_start or reminder_end
        or reminder_window)
    window = None
    if wants_vc_reminder:
        window = parse_reminder_window(
            start_text=reminder_start, end_text=reminder_end,
            window_text=reminder_window, now=moment)
        if not window.get("ok"):
            question = window.get("clarification_question") or ""
            return {
                "id": "", "recorded": False, "duplicate": False,
                "needs_clarification": True,
                "clarification_reason": window.get("reason"),
                "clarification_question": question,
                "ack_text": question,
                "recipient": recipient, "sender": sender,
                "content": content, "broadcast": is_broadcast,
                "kind": "vc_reminder", "publish_paths": [],
            }
    if is_broadcast and not wants_vc_reminder:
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
    if wants_vc_reminder and not is_broadcast and not (
            recipient_id or slug):
        question = "宛先が特定できなかった。誰宛てのリマインド？"
        return {
            "id": "", "recorded": False, "duplicate": False,
            "needs_clarification": True,
            "clarification_reason": "ambiguous_recipient",
            "clarification_question": question,
            "ack_text": question,
            "recipient": recipient, "sender": sender,
            "content": content, "broadcast": False,
            "kind": "vc_reminder",
            "reminder_start": window["start"],
            "reminder_end": window["end"],
            "publish_paths": [],
        }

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
                "broadcast": entry["kind"] in (
                    "broadcast", "vc_reminder")
                and entry["recipient"] == "みんな",
                "kind": entry["kind"],
                "reminder_max": entry["reminder_max"],
                "reminder_interval_minutes":
                    entry["reminder_interval"],
                "reminder_start": entry.get("reminder_start") or "",
                "reminder_end": entry.get("reminder_end") or "",
                "needs_clarification": False,
                "ack_text": _record_ack(
                    entry["recipient"], entry["content"],
                    entry.get("reminder_start"),
                    entry.get("reminder_end")),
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
    if wants_vc_reminder:
        parts.extend([
            "種別: vc_reminder",
            "開始: " + window["start"],
            "終了: " + window["end"],
        ])
    elif is_broadcast:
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
        "kind": ("vc_reminder" if wants_vc_reminder else
                 "broadcast" if is_broadcast else "personal"),
        "reminder_max": (reminder_max if is_broadcast
                         and not wants_vc_reminder else 0),
        "reminder_interval_minutes": (
            reminder_interval_minutes if is_broadcast
            and not wants_vc_reminder else 0),
        "reminder_start": window["start"] if window else "",
        "reminder_end": window["end"] if window else "",
        "needs_clarification": False,
        "ack_text": _record_ack(
            recipient, content,
            window["start"] if window else "",
            window["end"] if window else ""),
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
        if entry["kind"] in ("broadcast", "vc_reminder"):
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
    if entry["kind"] in ("broadcast", "vc_reminder"):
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



def _snapshot_data(repo, snapshot=""):
    path = _latest_snapshot(repo, snapshot)
    if not path:
        return "", {}
    try:
        with open(path, encoding="utf-8") as fh:
            return path, json.load(fh)
    except (OSError, ValueError):
        return path, {}


def _voice_config(repo):
    try:
        with open(os.path.join(
                repo, "responder", "config.json"),
                encoding="utf-8") as fh:
            cfg = (json.load(fh).get("voice_greeting") or {})
    except (OSError, ValueError):
        cfg = {}
    return {
        "source_id": str(cfg.get("source_channel_id") or ""),
        "source_name": str(
            cfg.get("source_channel_name") or "voice-log"),
        "target_name": str(
            cfg.get("target_voice_channel_name")
            or "りびんぐ＆寝室"),
        "target_channel_id": str(
            cfg.get("target_channel_id") or VC_TEXT_CHANNEL_ID),
    }


def _voice_events(repo, data, moment):
    """Target-VC join/leave events from voice-log embeds."""
    cfg = _voice_config(repo)
    participants = data.get("voice_participants") or {}
    authors = {}
    for msg in data.get("messages") or []:
        if isinstance(msg, dict) and msg.get("author_id"):
            authors[str(msg["author_id"])] = msg
    events = []
    for msg in data.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        if cfg["source_id"]:
            if str(msg.get("channel_id") or "") != cfg["source_id"]:
                continue
        elif msg.get("channel_name") != cfg["source_name"]:
            continue
        for index, embed in enumerate(msg.get("embeds") or []):
            if not isinstance(embed, dict):
                continue
            title = str(embed.get("title") or "").lower()
            description = str(embed.get("description") or "")
            target = cfg["target_name"]
            action = ""
            if "joined voice" in title and target in description:
                action = "join"
            elif "left voice" in title and target in description:
                action = "leave"
            elif "changed voice" in title:
                before = [line for line in description.splitlines()
                          if "before" in line.lower()]
                after = [line for line in description.splitlines()
                         if "after" in line.lower()]
                if after and target in after[0]:
                    action = "join"
                elif before and target in before[0]:
                    action = "leave"
            if not action:
                continue
            footer = str((embed.get("footer") or {}).get(
                "text") or "")
            match = re.search(r"ID:\s*(\d+)|(\d{5,})", footer)
            if not match:
                continue
            participant_id = match.group(1) or match.group(2)
            at = _parse_moment(
                embed.get("timestamp") or msg.get("timestamp"))
            if at is None or at > moment + timedelta(minutes=1):
                continue
            info = participants.get(participant_id)
            if info is None and participant_id in authors:
                author = authors[participant_id]
                info = {"name": author.get("author_name", ""),
                        "bot": bool(author.get("author_bot"))}
            name = str((embed.get("author") or {}).get("name")
                       or (info or {}).get("name") or "")
            name = re.sub(r"#\d{4}$", "", name).strip()
            events.append({
                "action": action,
                "participant_id": participant_id,
                "participant_name": name,
                "message_id": str(msg.get("id") or ""),
                "embed_index": index,
                "at": at,
                "bot": (bool(info.get("bot"))
                        if isinstance(info, dict) else None),
            })
    events.sort(key=lambda e: (
        e["at"], e["message_id"], e["embed_index"]))
    return events


def _active_voice_sessions(repo, data, moment, notifications,
                           entry):
    """Current target-VC sessions, incl. marker-backed ones.

    A session is one join until leave/move-away.  Notification
    markers can restore a session whose join aged out of the
    snapshot, unless a later leave is visible.
    """
    events = _voice_events(repo, data, moment)
    active = {}
    last_leave = {}
    for event in events:
        pid = event["participant_id"]
        if event["action"] == "leave":
            active.pop(pid, None)
            last_leave[pid] = event["at"]
            continue
        active[pid] = {
            "session_id": "%s-%s" % (
                event["message_id"], pid),
            "participant_id": pid,
            "participant_name": event["participant_name"],
            "joined_at": event["at"],
            "bot": event["bot"],
            "restored": False,
        }
    for notice in notifications.get(entry["id"], []):
        pid = notice.get("participant_id") or ""
        session_id = notice.get("session_id") or ""
        if (not pid or not session_id or pid in active
                or session_id == "zatsudan"):
            continue
        notice_at = _parse_moment(notice.get("at"))
        joined_at = (_parse_moment(notice.get("joined_at"))
                     or notice_at)
        if notice_at is None or joined_at is None:
            continue
        if last_leave.get(pid) and last_leave[pid] >= joined_at:
            continue
        # Only restore recent sessions; an old marker with no
        # visible join/leave is not proof of connection.
        if moment - notice_at > timedelta(hours=3):
            continue
        audience = notice.get("audience") or ""
        active[pid] = {
            "session_id": session_id,
            "participant_id": pid,
            "participant_name": audience.split(",")[0],
            "joined_at": joined_at,
            "bot": False,
            "restored": True,
        }
    return active



def _zatsudan_latest_is_same(repo, entry, data, slot):
    """Latest ざつだん！ message is this relay's reminder?"""
    messages = [
        m for m in data.get("messages") or []
        if isinstance(m, dict)
        and str(m.get("channel_id") or "") == TEXT_CHANNEL_ID]
    if not messages:
        return None
    latest = max(messages, key=lambda m: (
        _parse_moment(m.get("timestamp")) or _moment(0),
        str(m.get("id") or "")))
    latest_id = str(latest.get("id") or "")
    # Ledger target IDs are the deterministic notification keys'
    # hashes, so varied wording still identifies the reminder.
    try:
        with open(os.path.join(
                repo, "responder", "state", "ledger.json"),
                encoding="utf-8") as fh:
            posts = json.load(fh).get("posts") or []
    except (OSError, ValueError):
        posts = []
    target_ids = set()
    for past in range(slot + 1):
        key = "%s:zatsudan:%d" % (entry["id"], past)
        target_ids.add("dengon-" + hashlib.sha256(
            key.encode()).hexdigest()[:20])
    for post in posts:
        if (str(post.get("bot_message_id") or "") == latest_id
                and str(post.get("target_message_id") or "")
                in target_ids):
            return latest
    bot_id = str(data.get("bot_application_id") or "")
    content = str(latest.get("content") or "")
    if (latest.get("author_bot")
            and (not bot_id
                 or str(latest.get("author_id") or "") == bot_id)
            and entry["content"] and entry["content"] in content):
        return latest
    return None


def _record_zatsudan_skip(repo, entry, slot, latest, moment,
                          notices):
    key = "%s:zatsudan:%d:skip:%s" % (
        entry["id"], slot, latest.get("id") or "")
    if any(n.get("notification_key") == key for n in notices):
        return {"id": entry["id"], "kind": "vc_reminder",
                "notification_kind": "channel_reminder_skip",
                "slot": slot, "latest_message_id":
                str(latest.get("id") or ""),
                "notification_key": key, "duplicate": True,
                "publish_paths": []}
    line = ("- 見送り: 伝言ID: %s / 回数: %d / 種別: "
            "channel_reminder_skip / 日時: %s"
            " / チャンネルID: %s / 対象ID: %s"
            " / セッションID: zatsudan / 参加種別: channel"
            " / 通知キー: %s / 直上ID: %s / 対象: ざつだん！" % (
                entry["id"], slot,
                moment.isoformat(timespec="seconds"),
                TEXT_CHANNEL_ID, TEXT_CHANNEL_ID, key,
                latest.get("id") or ""))
    rel = _append_line(repo, moment.date(), line)
    return {"id": entry["id"], "kind": "vc_reminder",
            "notification_kind": "channel_reminder_skip",
            "slot": slot, "latest_message_id":
            str(latest.get("id") or ""),
            "notification_key": key, "duplicate": False,
            "path": rel, "publish_paths": [rel]}

def _vc_reminder_due(repo, entry, data, snapshot_path, moment,
                     notifications):
    start = _parse_moment(entry.get("reminder_start"))
    end = _parse_moment(entry.get("reminder_end"))
    recorded = _parse_moment(entry.get("at"))
    if start is None or end is None or not start <= moment < end:
        return [], []
    notices = notifications.get(entry["id"], [])
    due = []
    skipped = []
    snapshot_rel = (
        os.path.relpath(snapshot_path, repo).replace(os.sep, "/")
        if snapshot_path else "")

    # ざつだん！: start, then every two hours inside window.
    channel_notices = [
        n for n in notices if n.get("session_id") == "zatsudan"
        and n.get("kind") == "channel_reminder"]
    done_slots = {n.get("notification_key") for n in channel_notices}
    slot = int((moment - start).total_seconds() // 7200)
    slot_at = start + timedelta(hours=2 * slot)
    key = "%s:zatsudan:%d" % (entry["id"], slot)
    latest_same = (
        _zatsudan_latest_is_same(repo, entry, data, slot)
        if slot_at < end and key not in done_slots else None)
    if latest_same is not None:
        skipped.append({
            "id": entry["id"], "kind": "vc_reminder",
            "notification_kind": "channel_reminder_skip",
            "skipped": True,
            "skip": _record_zatsudan_skip(
                repo, entry, slot, latest_same, moment, notices),
        })
    elif slot_at < end and key not in done_slots:
        participant = {"id": TEXT_CHANNEL_ID, "name": "ざつだん！",
                       "last_seen_at": moment.isoformat(
                           timespec="seconds")}
        due.append({
            "id": entry["id"], "kind": "vc_reminder",
            "sender": entry["sender"],
            "sender_id": entry["sender_id"],
            "recipient": entry["recipient"],
            "content": entry["content"], "at": entry["at"],
            "reminder_start": entry["reminder_start"],
            "reminder_end": entry["reminder_end"],
            "notification_count": len(channel_notices),
            "next_notification_count": len(channel_notices) + 1,
            "notification_kind": "channel_reminder",
            "reminder_number": slot,
            "reminder_max": None,
            "reminder_interval_minutes": 120,
            "scheduled_at": slot_at.isoformat(timespec="seconds"),
            "last_notified_at": "",
            "recommended_channel_id": TEXT_CHANNEL_ID,
            "participant_id": TEXT_CHANNEL_ID,
            "participant_name": "ざつだん！",
            "session_id": "zatsudan",
            "session_kind": "channel",
            "joined_at": "",
            "notification_key": key,
            "wake_key": key,
            "target_id": "dengon-" + hashlib.sha256(
                key.encode()).hexdigest()[:20],
            "cap_exempt": True, "consecutive_exempt": True,
            "recommended_reason": "dengon_ack",
            "recommended_component": "response",
            "audience": {
                "snapshot": snapshot_rel,
                "text_participants": [],
                "vc_participants": [],
                "participants": [participant]},
            "path": entry["path"],
        })

    sessions = _active_voice_sessions(
        repo, data, moment, notifications, entry)
    for session in sessions.values():
        pid = session["participant_id"]
        if session.get("bot") is not False:
            continue
        if recorded and session["joined_at"] < recorded:
            continue
        if entry["recipient"] == "みんな":
            if entry["sender_id"] and pid == entry["sender_id"]:
                continue
        elif entry["recipient_id"]:
            if pid != entry["recipient_id"]:
                continue
        else:
            slug = resolve_recipient(
                repo, session["participant_name"])["matched"]
            if not (entry["slug"] and slug == entry["slug"]) and \
                    entry["recipient"].lower() != \
                    session["participant_name"].lower():
                continue
        own = [n for n in notices
               if n.get("participant_id") == pid
               and n.get("session_id") != "zatsudan"]
        prior_sessions = {
            n.get("session_id") for n in own
            if n.get("session_id") != session["session_id"]}
        current = [n for n in own
                   if n.get("session_id") == session["session_id"]]
        session_kind = (
            current[0].get("session_kind") if current else
            "rejoin" if prior_sessions else "first")
        if session_kind not in ("first", "rejoin"):
            session_kind = "rejoin" if prior_sessions else "first"
        reminder_max = 3 if session_kind == "first" else 2
        interval = 60 if session_kind == "first" else 120
        count = len(current)
        reminder_number = count
        if count and reminder_number >= reminder_max:
            continue
        last_at = None
        if current:
            last_at = max(
                (_parse_moment(n.get("at")) for n in current),
                default=None)
            if (last_at is None or moment - last_at
                    < timedelta(minutes=interval)):
                continue
        next_count = count + 1
        key = "%s:%s:%s:%d" % (
            entry["id"], pid, session["session_id"], next_count)
        if any(n.get("notification_key") == key for n in notices):
            continue
        participant = {
            "id": pid, "name": session["participant_name"],
            "last_seen_at": moment.isoformat(timespec="seconds")}
        due.append({
            "id": entry["id"], "kind": "vc_reminder",
            "sender": entry["sender"],
            "sender_id": entry["sender_id"],
            "recipient": entry["recipient"],
            "content": entry["content"], "at": entry["at"],
            "reminder_start": entry["reminder_start"],
            "reminder_end": entry["reminder_end"],
            "notification_count": count,
            "next_notification_count": next_count,
            "notification_kind": (
                "initial" if count == 0 and session_kind == "first"
                else "rejoin_initial" if count == 0
                else "reminder"),
            "reminder_number": reminder_number,
            "reminder_max": reminder_max,
            "reminder_interval_minutes": interval,
            "last_notified_at": (
                last_at.isoformat(timespec="seconds")
                if last_at else ""),
            "recommended_channel_id": VC_TEXT_CHANNEL_ID,
            "participant_id": pid,
            "participant_name": session["participant_name"],
            "session_id": session["session_id"],
            "session_kind": session_kind,
            "joined_at": session["joined_at"].isoformat(
                timespec="seconds"),
            "notification_key": key,
            "wake_key": key,
            "target_id": "dengon-" + hashlib.sha256(
                key.encode()).hexdigest()[:20],
            "cap_exempt": True, "consecutive_exempt": True,
            "recommended_reason": "dengon_ack",
            "recommended_component": "response",
            "audience": {
                "snapshot": snapshot_rel,
                "text_participants": [],
                "vc_participants": [participant],
                "participants": [participant]},
            "path": entry["path"],
        })
    return due, skipped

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
    snapshot_path, snapshot_data = _snapshot_data(repo, snapshot)
    entries, delivered_ids, notifications = _scan(repo)
    due = []
    skipped = []
    for entry in entries:
        if entry["id"] in delivered_ids:
            continue
        if entry["kind"] == "vc_reminder":
            entry_due, entry_skipped = _vc_reminder_due(
                repo, entry, snapshot_data, snapshot_path,
                moment, notifications)
            due.extend(entry_due)
            skipped.extend(entry_skipped)
            continue
        if entry["kind"] != "broadcast":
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
            "notification_key": "%s:broadcast:%d" % (
                entry["id"], next_count),
            "wake_key": "%s:broadcast:%d" % (
                entry["id"], next_count),
            "target_id": "dengon-" + hashlib.sha256(
                ("%s:broadcast:%d" % (
                    entry["id"], next_count)).encode()
            ).hexdigest()[:20],
            "cap_exempt": True, "consecutive_exempt": True,
            "recommended_reason": "dengon_ack",
            "recommended_component": "response",
            "audience": audience,
            "path": entry["path"],
        })
    return {"count": len(due), "due": due,
            "skipped": skipped, "audience": audience}


def broadcast_notified(repo, relay_id, channel_id="", audience="",
                       participant_id="", session_id="",
                       session_kind="", joined_at="",
                       notification_key="", now=None):
    """Record one initial/reminder broadcast notification."""
    relay_id = _clean(relay_id, "id", 30)
    channel_id = _clean(channel_id, "channel_id", 30,
                        required=False)
    audience = _clean(audience, "audience", 500, required=False)
    participant_id = _clean(participant_id, "participant_id", 30,
                            required=False)
    session_id = _clean(session_id, "session_id", 100,
                        required=False)
    session_kind = _clean(session_kind, "session_kind", 20,
                          required=False)
    joined_at = _clean(joined_at, "joined_at", 50,
                       required=False)
    notification_key = _clean(
        notification_key, "notification_key", 200,
        required=False)
    moment = _moment(now)
    entries, _delivered, notifications = _scan(repo)
    entry = next((item for item in entries
                  if item["id"] == relay_id), None)
    if entry is None:
        raise ValueError("unknown dengon id: " + relay_id)
    if entry["kind"] not in ("broadcast", "vc_reminder"):
        raise ValueError("not a broadcast relay: " + relay_id)
    notices = notifications.get(relay_id, [])
    if notification_key and any(
            item.get("notification_key") == notification_key
            for item in notices):
        existing = next(
            item for item in notices
            if item.get("notification_key") == notification_key)
        return {
            "id": relay_id, "notified": False, "duplicate": True,
            "finished": False,
            "notification_count": existing["count"],
            "notification_kind": existing["kind"],
            "notification_key": notification_key,
            "publish_paths": [],
        }
    if entry["kind"] == "vc_reminder":
        if not participant_id or not session_id:
            raise ValueError(
                "vc reminder notification requires "
                "participant_id and session_id")
        if session_kind not in ("first", "rejoin", "channel"):
            raise ValueError(
                "session_kind must be first|rejoin|channel")
        current = [
            item for item in notices
            if item.get("participant_id") == participant_id
            and item.get("session_id") == session_id]
        count = len(current)
        if session_kind == "channel":
            reminder_max = None
            kind = "channel_reminder"
            finished = False
        else:
            reminder_max = 3 if session_kind == "first" else 2
            if count and count - 1 >= reminder_max:
                return {
                    "id": relay_id, "notified": False,
                    "duplicate": True, "finished": True,
                    "notification_count": count,
                    "reminder_max": reminder_max,
                    "publish_paths": [],
                }
            kind = ("initial" if count == 0
                    and session_kind == "first"
                    else "rejoin_initial" if count == 0
                    else "reminder")
            finished = count >= reminder_max
        next_count = count + 1
        line = ("- 通知: 伝言ID: %s / 回数: %d / 種別: %s "
                "/ 日時: %s" % (
                    relay_id, next_count, kind,
                    moment.isoformat(timespec="seconds")))
        if channel_id:
            line += " / チャンネルID: " + channel_id
        line += " / 対象ID: " + participant_id
        line += " / セッションID: " + session_id
        line += " / 参加種別: " + session_kind
        if joined_at:
            line += " / 参加日時: " + joined_at
        if notification_key:
            line += " / 通知キー: " + notification_key
        if audience:
            line += " / 対象: " + audience
        rel = _append_line(repo, moment.date(), line)
        return {
            "id": relay_id, "notified": True, "duplicate": False,
            "finished": finished,
            "notification_count": next_count,
            "notification_kind": kind,
            "reminder_number": count,
            "reminder_max": reminder_max,
            "participant_id": participant_id,
            "session_id": session_id,
            "session_kind": session_kind,
            "notification_key": notification_key,
            "last_notified_at": moment.isoformat(
                timespec="seconds"),
            "path": rel, "publish_paths": [rel],
        }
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
    rec.add_argument("--reminder-start", default="")
    rec.add_argument("--reminder-end", default="")
    rec.add_argument("--reminder-window", default="")
    rec.add_argument("--vc-reminder", action="store_true")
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
    notified.add_argument("--participant-id", default="")
    notified.add_argument("--session-id", default="")
    notified.add_argument("--session-kind", default="")
    notified.add_argument("--joined-at", default="")
    notified.add_argument("--notification-key", default="")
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
                args.reminder_interval_minutes,
                reminder_start=args.reminder_start,
                reminder_end=args.reminder_end,
                reminder_window=args.reminder_window,
                vc_reminder=args.vc_reminder)
        elif args.command == "pending":
            result = pending(args.repo, args.author,
                             author_id=args.author_id)
        elif args.command == "broadcast-due":
            result = broadcast_due(args.repo,
                                   snapshot=args.snapshot)
        elif args.command == "broadcast-notified":
            result = broadcast_notified(
                args.repo, args.id, channel_id=args.channel_id,
                audience=args.audience,
                participant_id=args.participant_id,
                session_id=args.session_id,
                session_kind=args.session_kind,
                joined_at=args.joined_at,
                notification_key=args.notification_key)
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
