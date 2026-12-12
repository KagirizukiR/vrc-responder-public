#!/usr/bin/env python3
import re
from datetime import datetime, timedelta, timezone
from components import parse_ts  # noqa: F401
API_LABELS = ("最直近", "直近", "定期", "長期", "応答", "応答(曖昧)", "投稿")
LABEL_BY_COMPONENT = {
  "recent": "直近", "periodic": "定期", "longterm": "長期",
  "response": "応答", "response_ambiguous": "応答(曖昧)",
  "post": "投稿", "note": "ノート",
}
COMPONENT_BY_LABEL = {v: k for k, v in LABEL_BY_COMPONENT.items()}
# 最直近は直近より新しい帯。component/cap/レーンは直近と共通で、
# DBS送付ラベルだけを分ける。
COMPONENT_BY_LABEL["最直近"] = "recent"
TAG_NAMES = ("再返信可", "再返信済", "ノート済", "再ノート可",
      "投稿済", "再言及可", "再言及済")
TAG_RE = re.compile(
  r"(?:タグ\s*[:：]?\s*)?[\[\(（]?"
  r"(再返信可|再返信済|ノート済|再ノート可|投稿済|再言及可|再言及済)[\]\)）]?\s*"
  r"(\d+)回\s*[:：/]?\s*"
  r"([0-9]{4}/[0-9]{2}/[0-9]{2}/[0-9]{2}:[0-9]{2}:[0-9]{2})")
def tag_region(text):
  lines = (text or "").splitlines()
  if len(lines) <= 1:
    return text or ""
  head = []
  for line in lines:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") \
        or TAG_RE.search(line) \
        or stripped.startswith(("タグ", "リコール")):
      head.append(line)
    else:
      break
  tail = []
  for line in reversed(lines[len(head):]):
    stripped = line.strip()
    if stripped and (TAG_RE.search(line)
            or stripped.startswith(("タグ", "リコール"))):
      tail.append(line)
    elif not stripped:
      continue
    else:
      break
  return "\n".join(head + list(reversed(tail)))
def fmt_tag_time(dt):
  jst = timezone(timedelta(hours=9))
  return dt.astimezone(jst).strftime("%Y/%m/%d/%H:%M:%S")
def parse_tags(text, header_only=False):
  if header_only:
    text = tag_region(text)
  out = []
  for name, count, when in TAG_RE.findall(text or ""):
    try:
      datetime.strptime(when, "%Y/%m/%d/%H:%M:%S")
    except ValueError:
      continue
    out.append({"name": name, "count": int(count), "at": when})
  return out
def tag_count(tags, name):
  counts = [t["count"] for t in tags if t["name"] == name]
  return max(counts) if counts else 0
def _tag_dt(tag):
  return datetime.strptime(
      tag["at"], "%Y/%m/%d/%H:%M:%S").replace(
          tzinfo=timezone(timedelta(hours=9)))
def _reply_posts(ledger, message_id):
  out = []
  for p in (ledger or {}).get("posts", []):
    if not isinstance(p, dict) \
        or str(p.get("target_message_id")) != str(message_id) \
        or p.get("kind", "reply") != "reply" \
        or not p.get("posted_at"):
      continue
    try:
      out.append((parse_ts(p["posted_at"]), p))
    except (TypeError, ValueError):
      continue
  return sorted(out, key=lambda x: x[0])
def re_replyable(ledger, message_id):
  rec = ledger_records(ledger)
  tags = parse_tags(rec["tags"].get(str(message_id), ""))
  if tag_count(tags, "再返信可") <= tag_count(tags, "再返信済"):
    return False
  latest_dt = max(_tag_dt(t) for t in tags
                  if t["name"] == "再返信可")
  # タグ後の実投稿は消費済み。タグ直前(7日以内)の実投稿も、
  # 台帳欠落時にdigest吸収と誤認して付けたタグを無効化する
  # (dup24: recovered_archive復元後もタグが残り再投稿)。
  # 7日超前の実投稿へのタグだけが正規の復活(再返信)経路。
  return not any(
      posted_at > latest_dt - timedelta(days=7)
      for posted_at, _p in _reply_posts(ledger, message_id))
def re_reply_authorized(ledger, message_id):
  """複数実投稿が全て正規の再返信タグで許可されていたか。
  2件目以降は、直前投稿から7日超後に発行され当該投稿前に
  ある未使用の再返信可タグを1件ずつ消費した場合のみ正規。"""
  posts = _reply_posts(ledger, message_id)
  if len(posts) < 2:
    return False
  rec = ledger_records(ledger)
  tags = sorted(_tag_dt(t) for t in
      parse_tags(rec["tags"].get(str(message_id), ""))
      if t["name"] == "再返信可")
  used = 0
  for (prev_at, _), (posted_at, _) in zip(posts, posts[1:]):
    while used < len(tags) and tags[used] <= prev_at + timedelta(days=7):
      used += 1
    if used >= len(tags) or tags[used] >= posted_at:
      return False
    used += 1
  return True
def note_eligible_tags(tags):
  return tag_count(tags, "ノート済") <= tag_count(tags, "再ノート可")
def append_tag(text, name, now):
  if name not in TAG_NAMES:
    raise ValueError("unknown tag name: " + str(name))
  existing = [t for t in parse_tags(text) if t["name"] == name]
  count = (max(t["count"] for t in existing) + 1) if existing else 1
  sep = ", " if (text or "").strip() else ""
  return f"{text or ''}{sep}タグ:{name} {count}回:{fmt_tag_time(now)}"
def ledger_records(ledger):
  ledger = ledger if isinstance(ledger, dict) else {}
  return {
    "tags": {str(k): str(v) for k, v in
        (ledger.get("tags") or {}).items()},
    "rejected": {str(x) for x in
          ledger.get("rejected_message_ids", [])},
    "replied": {str(x) for x in
          ledger.get("replied_message_ids", [])},
    "failed": {str(x) for x in
         ledger.get("failed_message_ids", [])},
    "noted": {str(x) for x in ledger.get("noted_message_ids", [])},
  }
def ledger_excluded_ids_b2(ledger, excluded_ids=None):
  rec = ledger_records(ledger)
  succeeded = {
    str(p.get("target_message_id") or "")
    for p in (ledger or {}).get("posts", [])
    if p.get("kind", "reply") == "reply"
    and p.get("target_message_id")}
  reacted = {str(x) for x in
      (ledger or {}).get("reacted_message_ids", [])}
  excluded = set(rec["rejected"]) | (set(rec["failed"]) - succeeded)
  # reactionのみで閉じた応答を最古候補として再選出し続けない。
  excluded |= {m for m in reacted if not re_replyable(ledger, m)}
  excluded |= {str(x) for x in (excluded_ids or [])}
  intent = {str(k).split(":", 1)[-1] for k, v in
       ((ledger or {}).get("posting_intents") or {}).items() if v}
  for mid in rec["replied"] | succeeded | intent:
    if mid not in intent and re_replyable(ledger, mid):
      continue
    excluded.add(mid)
  for mid, tag_text in rec["tags"].items():
    if not note_eligible_tags(parse_tags(tag_text)):
      excluded.add(mid)
  excluded |= {m for m in rec["noted"]
        if not note_eligible_tags(
          parse_tags(rec["tags"].get(m, "")))}
  return excluded
def _similar(a, b):
  ta = re.sub(r"\s+", "", (a or "").lower())
  tb = re.sub(r"\s+", "", (b or "").lower())
  if not ta or not tb:
    return False
  if ta == tb:
    return True
  short, long = sorted((ta, tb), key=len)
  return len(short) >= 4 and short in long
def build_digest(snapshot_by_id, candidate):
  by_id = {str(k): v for k, v in (snapshot_by_id or {}).items()}
  by_id[str(candidate.get("id"))] = candidate
  channels = {}
  for msg in by_id.values():
    channels.setdefault(str(msg.get("channel_id")), []).append(msg)
  for msgs in channels.values():
    msgs.sort(key=lambda m: (str(m.get("timestamp")),
                str(m.get("id"))))
  def around(msg, count=2):
    chan = channels.get(str(msg.get("channel_id")), [])
    idx = next((i for i, m in enumerate(chan)
          if str(m.get("id")) == str(msg.get("id"))), None)
    if idx is None:
      return [], []
    return (chan[max(0, idx - count):idx],
        chan[idx + 1:idx + 1 + count])
  picked = {str(candidate.get("id")): candidate}
  reasons = {str(candidate.get("id")): ["target"]}
  def mark(msg, reason):
    picked[str(msg.get("id"))] = msg
    reasons.setdefault(str(msg.get("id")), [])
    if reason not in reasons[str(msg.get("id"))]:
      reasons[str(msg.get("id"))].append(reason)
  def strong_neighbor(msg, base):
    if str(msg.get("referenced_message_id") or "") == str(base.get("id")):
      return "reply_to_target"
    if str(msg.get("author_id") or "") == str(base.get("author_id") or ""):
      return "same_author_adjacent"
    if _similar(base.get("content"), msg.get("content")):
      return "similar_adjacent"
    return None
  before, after = around(candidate)
  for msg in before + after:
    picked[str(msg.get("id"))] = msg
    r = strong_neighbor(msg, candidate)
    if r:
      mark(msg, r)
  for initial, step in ((before, -1), (after, 1)):
    edge = initial[0] if step < 0 and initial else \
      initial[-1] if initial else candidate
    for _ in range(2):
      chan = channels.get(str(edge.get("channel_id")), [])
      idx = next((i for i, m in enumerate(chan)
            if str(m.get("id")) == str(edge.get("id"))),
           None)
      if idx is None:
        break
      nxt_idx = idx + step
      if not 0 <= nxt_idx < len(chan):
        break
      nxt = chan[nxt_idx]
      if not (str(edge.get("author_id")) ==
          str(nxt.get("author_id"))
          or _similar(edge.get("content"),
                nxt.get("content"))):
        break
      lo = max(0, nxt_idx - 1) if step < 0 else nxt_idx
      hi = nxt_idx + 1 if step < 0 else min(len(chan),
                         nxt_idx + 2)
      for msg in chan[lo:hi]:
        picked[str(msg.get("id"))]=msg
      mark(nxt,"similar_expansion" if _similar(
        edge.get("content"), nxt.get("content"))
        else"same_author_expansion")
      edge = chan[lo] if step < 0 else chan[hi - 1]
  current = candidate
  for _ in range(3):
    ref_id = current.get("referenced_message_id")
    ref = by_id.get(str(ref_id)) if ref_id else None
    if ref is None and isinstance(
        current.get("referenced_message"), dict):
      ref = current["referenced_message"]
      by_id[str(ref.get("id"))] = ref
      channels.setdefault(
        str(ref.get("channel_id")), []).append(ref)
    if not ref or str(ref.get("id")) in picked and ref is not current:
      if not ref or str(ref.get("id")) == str(current.get("id")):
        break
    mark(ref, "reply_parent" if current is candidate
      else "reply_ancestor")
    for side in around(ref):
      for msg in side:
        picked[str(msg.get("id"))] = msg
        r = strong_neighbor(msg, ref)
        if r:
          mark(msg, r)
    current = ref
  ordered = sorted(picked.values(),
          key=lambda m: (str(m.get("timestamp")),
                  str(m.get("id"))))
  strong = [str(m.get("id")) for m in ordered
       if str(m.get("id")) in reasons]
  return {"candidate_id": str(candidate.get("id")),
      # 文脈A-D: A前後2件 B類似/同一ユーザ拡張後2回
      # Cリプライ先後2回 D全リプライ前後2件
      "context_layers": {"A": "前後2件",
        "B": "類似/同一ユーザ拡張後2回",
        "C": "リプライ先後2回", "D": "全リプライ前後2件"},
      "messages": ordered,
      "message_ids": [str(m.get("id")) for m in ordered],
      "strong_message_ids": strong,
      "strong_reasons": {i: reasons[i] for i in strong}}
def cap_status_b2(counts, limits=None):
  import cap_accounting
  return cap_accounting.cap_status_from_counts(counts, limits)
def revival_candidates(ledger, now, min_age_days=7, limit=20):
  import hashlib
  now, rec, latest = parse_ts(now), ledger_records(ledger), {}
  for post in (ledger or {}).get("posts", []):
    tid = str(post.get("target_message_id") or "")
    if not tid or post.get("kind", "reply") != "reply":
      continue
    try:
      ts = parse_ts(post["posted_at"])
    except (KeyError, ValueError):
      continue
    if tid not in latest or ts > latest[tid]:
      latest[tid] = ts
  out = []
  for mid in rec["replied"]:
    ts = latest.get(mid)
    if ts is None or now - ts <= timedelta(days=min_age_days):
      continue
    if re_replyable(ledger, mid):
      continue
    judged = [t["at"] for t in parse_tags(rec["tags"].get(mid, ""))
         if t["name"] == "再返信済"]
    if judged and max(judged) >= fmt_tag_time(ts):
      continue
    out.append({"id": mid, "replied_at": ts.isoformat(),
          "hash": hashlib.sha256(
            (mid + ts.isoformat()).encode()).hexdigest()[:12],
          "tags": rec["tags"].get(mid, "")})
  out.sort(key=lambda c: (c["replied_at"], c["id"]))
  return out if limit is None else out[:limit]
def re_mentionable(tag_text):
  tags = parse_tags(tag_text, header_only=True)
  return tag_count(tags, "再言及可") > tag_count(tags, "再言及済")
def post_file_eligible(tag_text, now, min_age_days=7):
  if re_mentionable(tag_text):
    return True
  tags = [t for t in parse_tags(tag_text, header_only=True)
      if t["name"] == "投稿済"]
  if not tags:
    return True
  last = max(tags, key=lambda t: t["count"])
  try:
    when = datetime.strptime(
      last["at"], "%Y/%m/%d/%H:%M:%S").replace(
      tzinfo=timezone(timedelta(hours=9)))
  except ValueError:
    return True
  return parse_ts(now) - when > timedelta(days=min_age_days)
