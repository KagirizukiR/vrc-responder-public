#!/usr/bin/env python3
import argparse
import fcntl
import hashlib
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
import components  # noqa: E402
import third_structure  # noqa: E402
# egressはprivate側のみ: 静的importせず機械層pathから動的load
import importlib.util as _ilu
_cands=[os.path.join(os.environ["RESPONDER_REPO"],"responder","scripts","egress_gateway.py")] if os.environ.get("RESPONDER_REPO") else []
_cands+=[os.path.join(HERE,"egress_gateway.py"),os.path.join(HERE,"..","..","responder","scripts","egress_gateway.py"),os.path.expanduser("~/workspace/vrc-news-discord/responder/scripts/egress_gateway.py")]
_p=next(p for p in _cands if os.path.exists(p))
_spec=_ilu.spec_from_file_location("egress_gateway",_p);egress_gateway=_ilu.module_from_spec(_spec);_spec.loader.exec_module(egress_gateway)
DATA = os.path.join(os.environ.get("RESPONDER_REPO") or os.path.join(HERE, "..", ".."), "responder")
CONFIG_PATH = os.path.join(DATA, "config.json")
DEFAULT_LEDGER = os.path.join(DATA, "state", "ledger.json")
DEFAULT_ARCHIVE_DIR = os.path.join(DATA, "posted")
DEFAULT_FAILED_DIR = os.path.join(DATA, "failed")
PERMANENT_HTTP_CODES = (403, 404)
# 401は投稿未成立が確定する認証全体障害。その投稿の恒久失敗にせず
# deferralしてoutboxに残し、認証復旧後に再送する。
AUTH_HTTP_CODES = (401,)
parse_ts = cap_accounting.parse_ts
def load_json(path, default):
  try:
    with open(path, encoding="utf-8") as fh:
      return json.load(fh)
  except (OSError, ValueError):
    return default
def recorded_lane(lane,target_id,at_epoch=None):
  """laneはclaim/wake証拠で決まる。対象年齢でprimaryを
  unknownへ落とさない(直近対象は最大3時間古い)。"""
  return lane or "unknown"
def reconcile_post_lanes(ledger, archive_dir):
  """lane補完/是正。primary誤記録はunknownへ。
  最直近はwake lane=most_recent_*を証拠にapi_label/laneを台帳へ補完し
  経路観測の対象にする(cap/連続/exactly-once判定には使わない記録のみ)。"""
  all_posts=ledger.get("posts") or []
  posts=[p for p in all_posts
         if not p.get("lane") or p.get("lane") in ("primary","unknown")]
  wake=load_json(os.environ.get("RURU_WAKE_LEDGER") or os.path.expanduser(
    "~/workspace/goals/discord-auto-posting-for-task-results/"
    "hidden_files/responder/gateway/wake_ledger.json"),{})
  targets=wake.get("targets") or {};filled=0
  for post in all_posts:
    if post.get("api_label")=="最直近":continue
    e=targets.get(str(post.get("target_message_id"))) or {}
    if str(e.get("lane") or "").startswith("most_recent"):
      post["api_label"]="最直近";post["lane"]=e["lane"];filled+=1
  if not posts:return filled
  for post in posts:
    arch=load_json(os.path.join(archive_dir,"%s-%s.json"%(
      post.get("kind"),post.get("target_message_id"))),{})
    e=targets.get(str(post.get("target_message_id"))) or {}
    lane=(arch.get("lane") if arch.get("lane") not in (None,"","unknown")
          else e.get("lane") or post.get("lane"))
    at=None
    if arch.get("created_at"):
      try:at=parse_ts(arch["created_at"]).timestamp()
      except Exception:pass
    if at is None and e.get("queued_epoch"):
      at=e["queued_epoch"]
    if not lane:
      try:posted=parse_ts(post.get("posted_at")).timestamp()
      except Exception:posted=0
      if (e.get("status")=="enqueued"
          or e.get("close_reason")=="enqueued") and e.get("lane") and \
          abs(posted-float(e.get("enqueued_epoch")
              or e.get("closed_epoch") or 0))<=180 and \
          (not e.get("component") or e.get("component")==post.get("component")):
        lane=e["lane"]
    if lane:
      lane=recorded_lane(lane,post.get("target_message_id"),at)
      if post.get("lane")!=lane:
        post["lane"]=lane;filled+=1
  return filled
def save_json(path, data):
  if isinstance(data, dict) and "posts" in data:
    old = load_json(path, {})
    if isinstance(old, dict) and old.get("posts"):
      seen = {(str(x.get("bot_message_id") or ""),
          str(x.get("dedupe_key") or ""),
          str(x.get("target_message_id") or ""))
          for x in data["posts"]}
      for post in old["posts"]:
        key = (str(post.get("bot_message_id") or ""),
           str(post.get("dedupe_key") or ""),
           str(post.get("target_message_id") or ""))
        if key not in seen:
          data["posts"].append(post); seen.add(key)
      for k in ("replied_message_ids", "failed_message_ids",
           "transfer_message_ids", "reacted_message_ids",
           "transfer_failed_ids", "reaction_failed_ids",
           "rejected_message_ids"):
        merged = list(dict.fromkeys(
          [str(x) for x in old.get(k) or []] +
          [str(x) for x in data.get(k) or []]))
        if merged:
          data[k] = merged
      revived=dict(old.get("revived_message_ids") or {})
      revived.update(data.get("revived_message_ids") or {})
      if revived:
        data["revived_message_ids"]=revived
        data["rejected_message_ids"]=[x for x in data.get("rejected_message_ids") or [] if str(x) not in revived]
      data["posting_intents"] = {
        k: v for k, v in (data.get("posting_intents") or {}).items() if v}
  if isinstance(data, dict) and "posts" in data:
    data["posts"] = data["posts"][-2000:]
    for k in ("failed_posts", "duplicate_incidents"):
      if isinstance(data.get(k), list):
        data[k] = data[k][-100:]
  os.makedirs(os.path.dirname(path), exist_ok=True)
  tmp = path + ".tmp-%d" % os.getpid()
  with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    fh.write("\n"); fh.flush(); os.fsync(fh.fileno())
  os.replace(tmp, path)
def H(token):
  return {"Authorization": f"Bot {token}", "Content-Type": "application/json", "User-Agent": "VRC-Responder"}
def send_typing(token, channel_id, lane="primary"):
  egress_gateway.validate("",channel_id,"typing",lane=lane)
  try:
    req = urllib.request.Request(f"{API_BASE}/channels/{channel_id}/typing", data=b"{}", headers=H(token), method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
      resp.read()
  except Exception:
    pass  # typing failure never blocks posting
def post_mention_user_ids(content,config,now):
  # 投稿メンション: 人間09-21、媒体船員（ロール照合のみ）24時間。
  jst=now.astimezone(timezone(timedelta(hours=9)))
  if components.mention_window_open(jst):return None
  members={}
  import glob as _glob
  for path in sorted(_glob.glob(os.path.join(DATA,"inbox","snapshot-*.json")),key=os.path.getmtime,reverse=True)[:3]:
    data=load_json(path,{})
    if data.get("guild_members"):members=data["guild_members"];break
  role=str(((config or {}).get("ml_crew_role") or {}).get("id") or "")
  return components.allowed_mention_user_ids(content,members,role,now=jst)
def send_message(token, channel_id, content, target_id=None,
        guild_id=None, nonce_key=None, lane="primary",
        mention_allowed=False, mention_user_ids=None):
  egress_gateway.validate(content,channel_id,"discord",lane=lane)
  send_typing(token, channel_id, lane=lane)
  url = f"{API_BASE}/channels/{channel_id}/messages"
  payload = {
    "content": content,
    # 通常返信はメンション返しなし。VC挨拶・投稿フォールバック等、
    # itemで明示許可された経路だけメンション可。
    "allowed_mentions": ({"users": [str(i) for i in mention_user_ids],
                         "replied_user": False} if mention_user_ids is not None
                        else {"parse": ["users"] if mention_allowed else [],
                         "replied_user": False}),
  }
  if nonce_key:
    payload["nonce"] = hashlib.sha256(
      str(nonce_key).encode()).hexdigest()[:25]
    payload["enforce_nonce"] = True
  if target_id:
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
    headers=H(token),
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
       guild_id=None, nonce_key=None, lane="primary"):
  return send_message(token, channel_id, content, target_id,
            guild_id=guild_id, nonce_key=nonce_key, lane=lane)
def add_reaction(token, channel_id, message_id, emoji, lane="primary"):
  egress_gateway.validate(emoji,channel_id,"reaction",lane=lane)
  send_typing(token, channel_id, lane=lane)
  segment = urllib.parse.quote(str(emoji), safe="")
  url = (f"{API_BASE}/channels/{channel_id}/messages/"
     f"{message_id}/reactions/{segment}/@me")
  req = urllib.request.Request(
    url,
    headers=H(token),
    method="PUT",
  )
  with urllib.request.urlopen(req, timeout=30) as resp:
    resp.read()
  return None
REACTION_MAX = 10
def reaction_emojis(item, ledger):
  """既付与・失敗済みを除き、合計最大10個までの未付与分。"""
  target = str(item.get("target_message_id", ""))
  requested = item.get("emojis") or (
    [item.get("emoji")] if item.get("emoji") else [])
  existing = {str(p.get("emoji")) for p in ledger.get("posts", [])
              if p.get("kind") == "reaction"
              and str(p.get("target_message_id")) == target
              and p.get("emoji")}
  failed = {str(x).split(":", 1)[1]
            for x in ledger.get("reaction_failed_ids", [])
            if ":" in str(x)
            and str(x).split(":", 1)[0] == target}
  out = []
  for emoji in requested:
    emoji = str(emoji or "").strip()
    if emoji and emoji not in existing and emoji not in failed \
            and emoji not in out:
      out.append(emoji)
  return out[:max(0, REACTION_MAX - len(existing))]

def http_error_detail(exc):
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
  url = f"{API_BASE}/channels/{channel_id}/messages?limit={limit}"
  req = urllib.request.Request(url, headers=H(token))
  with urllib.request.urlopen(req, timeout=30) as resp:
    messages = json.loads(resp.read().decode("utf-8"))
  # 選出側と単一正本: 24h休眠gapで連投は切れる(components)。
  return components.trailing_bot_count(
    messages, bot_id, ignore_message_ids,
    now=datetime.now(timezone.utc))
def _existing_in(messages, bot_id, target, content):
  for msg in messages:
    if str((msg.get("author") or {}).get("id") or "") != str(bot_id):
      continue
    ref = str((msg.get("message_reference") or {}).get("message_id") or (msg.get("referenced_message") or {}).get("id") or "")
    body = str(msg.get("content") or "")
    if ref == str(target) or (content and (
        body == content or body.startswith(content + "\n"))):
      return str(msg.get("id") or "")
  return ""
def find_existing_post(token, channel_id, bot_id, target, content):
  url = f"{API_BASE}/channels/{channel_id}/messages?limit=100"
  req = urllib.request.Request(url, headers=H(token))
  with urllib.request.urlopen(req, timeout=30) as resp:
    messages = json.loads(resp.read().decode("utf-8"))
  return _existing_in(messages, bot_id, target, content)
def find_existing_post_checked(token, channel_id, bot_id, target,
                               content, since=None):
  """既存投稿と、照合範囲が送信前時刻まで届いたかを返す。

  intent残存時は「見つからない」だけでは未投稿と断定できない。
  送信前時刻以前のメッセージまで遡れた場合だけcomplete=True。
  """
  before = None
  for _page in range(5):
    url = f"{API_BASE}/channels/{channel_id}/messages?limit=100"
    if before:
      url += f"&before={before}"
    req = urllib.request.Request(url, headers=H(token))
    with urllib.request.urlopen(req, timeout=30) as resp:
      messages = json.loads(resp.read().decode("utf-8"))
    existing = _existing_in(messages, bot_id, target, content)
    if existing:
      return existing, True
    if len(messages) < 100:
      return "", True
    oldest = messages[-1]
    if since is not None:
      try:
        if parse_ts(str(oldest.get("timestamp"))) <= since:
          return "", True
      except Exception:
        return "", False
    before = str(oldest.get("id") or "")
    if not before:
      return "", False
  return "", False
def is_consecutive_exempt(item):
  # 幻覚確率アトリエは連続返信上限外（2件以上可）。
  # cap・exactly-onceは維持するのでcap_exemptにはしない。
  if str(item.get("channel_id")
         or item.get("destination_channel_id") or "") \
      == "1580522830187987026":
    return True
  # メンション応答・伝言・VC挨拶・ピン留め感謝・リマインドは維持。
  # 内部ログ対象はexemptにせず連続数へ数える。
  if item.get("reason") in ("mention","dengon_ack"):
    return True
  # VC聴取同意告知は一回限りのシステム通知。静かなchannelでは
  # 連続制限で永久に届かないため例外（capは数える）。
  if str(item.get("target_message_id") or "") == \
      "post-voice-consent-announce":
    return True
  if item.get("exempt_kind") in cap_accounting.EXEMPT_KINDS:
    return True
  if item.get("internal_log"):
    return False
  return cap_accounting.is_exempt_post(item)
def consecutive_blocked(item, trailing, limit):
  return bool(limit and limit > 0 and trailing >= limit
              and not is_consecutive_exempt(item))
def item_kind(item):
  kind = item.get("kind")
  return kind if kind in ("reply", "transfer", "reaction") \
    else "reply"
def dedupe_key(item):
  return str(item.get("dedupe_key")
       or f"{item_kind(item)}:{item.get('target_message_id','')}")
def retire_file(ledger, failed_ids, attempts, path, item, now, error):
  target = str(item.get("target_message_id", ""))
  kind = item_kind(item)
  key = dedupe_key(item)
  if kind == "transfer":
    ledger.setdefault("transfer_failed_ids", []).append(target)
  elif kind == "reaction":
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
def _main_locked():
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
    print("ERROR: --dry-run requires explicit --ledger and "
       "--archive-dir outside the real state",
       file=sys.stderr)
    return 2
  token = os.environ.get("DISCORD_BOT_TOKEN", "").strip().strip("\"'").strip()
  token = token[4:].strip() if token[:4].lower() == "bot " else token.strip("\"'").strip()
  token = token[4:].strip() if token[:4].lower() == "bot " else token
  if not token and not args.dry_run:
    print("DISCORD_BOT_TOKEN is not set", file=sys.stderr)
    return 1
  config = load_json(CONFIG_PATH, {})
  limits_cfg = config.get("limits", {})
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
  _lane_filled=reconcile_post_lanes(ledger,args.archive_dir)
  intents = ledger.setdefault("posting_intents", {})
  posted_keys = {str(p.get("dedupe_key") or
      f"{p.get('kind','reply')}:{p.get('target_message_id','')}")
      for p in ledger["posts"] if p.get("bot_message_id")
      or p.get("kind") == "reaction"}
  seen_keys = set()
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
  def record_deferral(target, reason):
    # cap/連続制限は送信失敗ではない。attempt上限へ数えずbackoffする。
    nonlocal attempts_changed
    entry = attempts.get(target) or {}
    entry["deferrals"] = int(entry.get("deferrals", 0)) + 1
    if reason == "consecutive":
      entry["consecutive_deferrals"] = int(
        entry.get("consecutive_deferrals", 0)) + 1
    if reason == "auth":
      entry["auth_deferrals"] = int(
        entry.get("auth_deferrals", 0)) + 1
    entry.setdefault("first_deferred_at", now.isoformat())
    entry["last_deferred_at"] = now.isoformat()
    entry["last_reason"] = "deferred_" + reason
    entry["next_attempt_epoch"] = now.timestamp() + min(
      900, 60 * (2 ** min(4, entry["deferrals"] - 1)))
    attempts[target] = entry
    attempts_changed = True
  def auth_deferred(target):
    # 認証障害で待機中のitemは期限・attempt上限で焼かない。
    entry = attempts.get(target) or {}
    return (entry.get("last_reason") == "deferred_auth"
      or int(entry.get("auth_deferrals", 0)) > 0)
  def drop_attempt(target):
    nonlocal attempts_changed
    if target in attempts:
      del attempts[target]
      attempts_changed = True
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
    attempt_key = target if kind == "reply" else key
    def archive_file(dest_dir):
      os.makedirs(dest_dir, exist_ok=True); dest = os.path.join(dest_dir, os.path.basename(path))
      if os.path.abspath(dest) != os.path.abspath(path):
        os.remove(path) if os.path.exists(dest) else os.replace(path, dest)
    if key in seen_keys:
      archive_file(args.archive_dir); continue
    seen_keys.add(key)
    revival = kind == "reply" and third_structure.re_replyable(ledger, target)
    def consume_revival():
      if revival:
        tags = ledger.setdefault("tags", {})
        tags[target] = third_structure.append_tag(
          tags.get(target, ""), "再返信済", now)
    if key in posted_keys and not revival and kind != "reaction":
      print("already replied",target)
      intents[key] = None; archive_file(args.archive_dir)
      changed = True; continue
    if intents.get(key) and kind == "reaction" and not args.dry_run:
      # 同一emojiの再PUTは冪等。既付与はreaction_emojisで除く。
      intents[key] = None; changed = True
    if intents.get(key) and not args.dry_run:
      existing = ""; auth_blocked = False
      checked_complete = bool(token)
      try:
        intent_since = parse_ts(str(
          (intents.get(key) or {}).get("at")))
      except Exception:
        intent_since = None
      if kind != "reaction" and token:
        for cid in dict.fromkeys([channel_id, str(
            item.get("forward_to_channel_id") or "")]):
          if not cid:
            continue
          try:
            existing, complete = find_existing_post_checked(
              token, cid, config.get("bot_application_id"),
              target, content, since=intent_since)
            checked_complete = checked_complete and complete
          except urllib.error.HTTPError as exc:
            existing = ""; checked_complete = False
            auth_blocked = exc.code in AUTH_HTTP_CODES
          except Exception:
            existing = ""; checked_complete = False
          if existing:
            break
      if auth_blocked and not existing \
          and not item.get("requeued_at"):
        # 認証障害中は既存投稿確認不能。unknown退役せずintent保持で待つ。
        record_deferral(attempt_key, "auth")
        attempts_changed = True; failed = True
        print(f"auth deferred {path}: intent check blocked",
           file=sys.stderr)
        continue
      if existing:
        ledger["posts"].append({"posted_at": now.isoformat(), "kind": kind, "dedupe_key": key, "channel_id": channel_id, "target_message_id": target, "bot_message_id": existing, "reason": item.get("reason", ""), "component": item.get("component", ""), "lane": recorded_lane(item.get("lane"),target,parse_ts(item["created_at"]).timestamp() if item.get("created_at") else now.timestamp()), "resend": False, "dry_run": False, "recovered_intent": True})
        if kind == "transfer":
          ledger["transfer_message_ids"].append(target)
          transferred.add(target)
        else:
          ledger["replied_message_ids"].append(target)
          replied.add(target)
        intents[key] = None; posted_keys.add(key); consume_revival()
        changed = True; archive_file(args.archive_dir); continue
      if item.get("requeued_at") or checked_complete:
        # 既存投稿が無いことを送信前時刻まで照合できた場合は
        # 未投稿が確定する。intentを消してこのまま再送する。
        # post_reply全体lock内なので並行送信中ではない。
        intents[key] = None; changed = True
      else:
        # 照合範囲が届かない/照合失敗時は失敗にせず保留し、
        # 次回sweepで再照合する（結果不明のまま焼かない）。
        record_deferral(attempt_key, "unknown")
        attempts_changed = True; failed = True
        print(f"unknown deferred {path}: existing-post check "
           f"incomplete", file=sys.stderr)
        continue
    if kind == "reaction":
      emojis = reaction_emojis(item, ledger)
      if not target or not channel_id or not (
          item.get("emojis") or item.get("emoji")):
        print(f"WARNING: incomplete reaction file {path}; "
           f"skipped")
        continue
      if not emojis:
        print(f"skip {path}: reactions already applied or capped")
        drop_attempt(attempt_key)
        archive_file(args.archive_dir)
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
      if (r_expired or r_over) and not auth_deferred(attempt_key):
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
      if not args.dry_run:
        intents[key] = {"at": now.isoformat(), "target": target,
                        "emojis": emojis}
        save_json(args.ledger, ledger)
      transient = False; perm_failed = 0; reacted_n = 0
      for emoji in emojis:
        try:
          if not args.dry_run:
            add_reaction(token, channel_id, target, emoji,
                         lane=item.get("lane") or "primary")
        except urllib.error.HTTPError as exc:
          detail = http_error_detail(exc)
          if exc.code in AUTH_HTTP_CODES:
            record_deferral(attempt_key, "auth")
            transient = True
            failed = True
            print(f"ERROR reacting {path} {emoji}: {detail}; "
               f"auth deferred, kept in outbox", file=sys.stderr)
            break
          if exc.code in PERMANENT_HTTP_CODES or exc.code == 400:
            ledger["reaction_failed_ids"].append(
              f"{target}:{emoji}"); perm_failed += 1
            changed = True
            print(f"ERROR reacting {path} {emoji}: {detail}; "
               f"recorded as permanent failure",
               file=sys.stderr)
            continue
          print(f"ERROR reacting {path} {emoji}: {detail}",
             file=sys.stderr)
          record_attempt(attempt_key, f"send_error: {detail}")
          transient = True
          failed = True
          continue
        except Exception as exc:  # noqa: BLE001
          print(f"ERROR reacting {path} {emoji}: {exc}",
             file=sys.stderr)
          record_attempt(attempt_key, f"send_error: {exc}")
          transient = True
          failed = True
          continue
        reacted_n += 1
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
          "lane": recorded_lane(item.get("lane"),target,parse_ts(item["created_at"]).timestamp() if item.get("created_at") else now.timestamp()),
          "resend": bool(r_resend),
          "dry_run": bool(args.dry_run),
        })
        changed = True
        print(f"reacted {emoji} to {target} in {channel_id}")
      intents[key] = None
      if not transient:
        drop_attempt(attempt_key)
        archive_file(args.failed_dir if perm_failed and not reacted_n
                     else args.archive_dir)
      continue
    if not target or not channel_id or not content:
      print(f"WARNING: incomplete outbox file {path}; skipped")
      continue
    if kind == "reply" and target in replied and not \
        third_structure.re_replyable(ledger, target):
      print(f"skip {path}: target {target} already replied")
      drop_attempt(attempt_key); archive_file(args.archive_dir)
      changed = True; attempts_changed = True
      continue
    if kind == "transfer" and target in transferred:
      print(f"skip {path}: transfer {target} already posted")
      drop_attempt(attempt_key); archive_file(args.archive_dir)
      changed = True; attempts_changed = True
      continue
    if key in failed_ids and not item.get("requeued_at"):
      print(f"skip {path}: {key} previously failed; "
         f"not retrying")
      drop_attempt(attempt_key)
      continue
    try:
      created_at = parse_ts(str(item.get("created_at", "")))
    except ValueError:
      created_at = None
    if created_at is not None and now - created_at > timedelta(
      hours=max_pending_hours
    ) and not auth_deferred(attempt_key):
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
       .get("attempts", 0)) >= max_attempts \
        and not auth_deferred(attempt_key):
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
    _att = attempts.get(attempt_key) or {}
    is_resend = (
      str(_att.get("last_reason", "")).startswith("send_error")
      or int(_att.get("auth_deferrals", 0)) > 0
      or "requeued_at" in item
    )
    component = None
    if kind == "reply":
      if item.get("reason") in ("mention", "dengon_ack") or \
          item.get("component") == "response" or \
          item.get("api_label") in ("応答", "応答(曖昧)"):
        component = "response"
      elif item.get("component") in ("recent", "longterm",
                     "post"):
        component = item["component"]
      else:
        component = "periodic"
    # 既存queue含め最終段でも投稿フォールバックをざつだん！へ強制
    # (VC挨拶exemptは対象外)。
    try:
      import components as _comp
      _forced=_comp.post_destination(
        channel_id,config,component=item.get("component"),
        api_label=item.get("api_label"),target_id=target,
        exempt_kind=item.get("exempt_kind"),
        spontaneous_post=bool(item.get("spontaneous_post")))
      if _forced!=channel_id:
        channel_id=_forced;item["forward_to_channel_id"]=None
    except Exception:
      pass
    exempt = cap_accounting.is_exempt_post(item) or item.get("internal_log") or item.get("internal_log")
    if (kind == "reply" and not exempt
        and item.get("reason") not in ("mention",
                       "dengon_ack")
        and not is_resend):
      cap_counts = cap_accounting \
        .random_posts_last_hour_by_component(ledger, now)
      b2 = cap_accounting.cap_status_b2(
        ledger, now, limits_cfg)
      _lane = cap_accounting.post_lane(item, now)
      if b2.get(f"{_lane}_blocked", b2.get(f"{component}_blocked")):
        record_deferral(attempt_key, "cap")
        print(f"skip {path}: hourly cap B2 ({component}, "
           f"counts={cap_counts}) reached; "
           f"will retry on a later sweep")
        continue
      last_random = cap_accounting.last_counted_random_time(ledger)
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
        record_deferral(attempt_key, "cooldown")
        print(f"skip {path}: cooldown active "
           f"(last counted random reply at "
           f"{last_random.isoformat()}); "
           f"will retry on a later sweep")
        continue
    if kind == "transfer":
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
    if kind=="reply" and token and not args.dry_run and not revival:
      try:existing=find_existing_post(token,str(item.get("forward_to_channel_id") or channel_id),config.get("bot_application_id"),target,content)
      except Exception:existing=""
      if existing:
        ledger["posts"].append({"posted_at":now.isoformat(),"kind":kind,"dedupe_key":key,"channel_id":channel_id,"target_message_id":target,"bot_message_id":existing,"reason":item.get("reason",""),"component":item.get("component",""),"lane":item.get("lane") or "unknown","resend":False,"dry_run":False,"recovered_existing":True,"exempt_kind":item.get("exempt_kind")})
        if target not in replied:ledger["replied_message_ids"].append(target);replied.add(target)
        intents[key]=None;posted_keys.add(key);consume_revival();changed=True;archive_file(args.archive_dir);print("already posted on Discord",target);continue
    if item.get("exempt_kind") == "vc_greeting":
      try:
        _fresh = load_json(args.ledger, {})
      except Exception:
        _fresh = ledger
      _pid = str(item.get("vc_participant_id") or "")
      _kind = str(item.get("vc_greeting_kind") or "join")
      try:
        _event = parse_ts(item.get("vc_event_at"))
      except (TypeError, ValueError):
        _event = None
      _dup = False
      for _p in list(_fresh.get("posts", [])) + list(ledger.get("posts", [])):
        if not _pid or str(_p.get("vc_participant_id") or "") != _pid:
          continue
        if str(_p.get("vc_greeting_kind") or "join") != _kind:
          continue
        if str(_p.get("target_message_id") or "") == target:
          continue
        try:
          _pe = parse_ts(_p.get("vc_event_at") or _p.get("posted_at"))
        except (TypeError, ValueError):
          continue
        if _event is not None and abs((_pe - _event).total_seconds()) <= 5:
          _dup = True; break
      if _dup:
        intents[key] = None; posted_keys.add(key); changed = True
        archive_file(args.archive_dir)
        print(f"skip {path}: vc_greeting duplicate across lanes ({_pid}:{_kind})")
        continue
    fallback = ""
    posted_channel = channel_id
    forward_to = str(item.get("forward_to_channel_id") or "")
    if kind != "reply" or item.get("suppress_forward_fallback"):
      forward_to = ""
    else:
      # 既存queue含め最終段でconfig機械routeへ上書き（対象channel誤転送防止）
      try:
        import components as _components
        _parent=item.get("parent_id")
        if not _parent:
          _inbox=os.path.join(DATA,"inbox")
          _names=sorted((n for n in os.listdir(_inbox) if n.startswith("snapshot-")),reverse=True)
          _snap=load_json(os.path.join(_inbox,_names[0]),{}) if _names else {}
          _parent=next((t.get("parent_id") for t in _snap.get("threads") or [] if str(t.get("id"))==channel_id),None) or next((m.get("parent_id") for m in _snap.get("messages") or [] if str(m.get("channel_id"))==channel_id),None)
        _ch,_fw=_components.route_for_channel(channel_id,config,item.get("mention_kind"),component,parent_id=_parent)
        # content-less等suppress指定は転送しない（その場plain→失敗時退役）
        forward_to="" if item.get("suppress_forward_fallback") else (_fw or "")
      except Exception:
        pass
    # 送信直前再確認（単一自動経路）: 並列レーンが選出時に
    # 互いを見ていなくても、post_reply全体のledger lock内で
    # 確認と送信が直列化されるため上限を超えない。転送先確定後
    # の実宛先で数え、再確認失敗時はfail-openせずdeferする。
    if (kind in ("reply","transfer") and not is_resend
        and not args.dry_run and token):
      dest_channel_id = str(forward_to or channel_id)
      limit = int(limits_cfg.get(
        "max_consecutive_text_replies", 2) or 0)
      chan_cfg = next((c for c in config.get("channels", [])
              if str(c.get("id")) == dest_channel_id), {})
      if limit > 0 and chan_cfg.get("kind") != "voice" \
          and not chan_cfg.get("consecutive_exempt") \
          and not is_consecutive_exempt(item):
        try:
          trailing = trailing_bot_posts(
            token, dest_channel_id,
            str(config.get("bot_application_id") or ""),
            ignore_message_ids=cap_accounting
            .consecutive_exempt_bot_message_ids(ledger))
        except Exception as exc:  # noqa: BLE001
          record_deferral(attempt_key, "consecutive")
          print(f"skip {path}: consecutive recheck failed "
             f"({exc}); deferred, not posted", file=sys.stderr)
          continue
        if consecutive_blocked(item, trailing, limit):
          # 再返信可はタグ消費まで保持し、連続制限で焼かない。
          if not revival and int((attempts.get(attempt_key) or {})
                 .get("consecutive_deferrals", 0)) >= 3:
            os.makedirs(args.failed_dir, exist_ok=True)
            os.replace(path, os.path.join(args.failed_dir,
              os.path.basename(path)))
            drop_attempt(attempt_key)
            print(f"retired {path}: consecutive limit superseded "
               f"({trailing} trailing bot posts)")
            continue
          record_deferral(attempt_key, "consecutive")
          print(f"skip {path}: consecutive limit recheck "
             f"({trailing} trailing bot posts); "
             f"will retry on a later sweep")
          continue
    if not args.dry_run:
      intents[key] = {"at": now.isoformat(), "target": target,
          "channel_id": forward_to or channel_id}
      save_json(args.ledger, ledger)
    try:
      if args.dry_run:
        bot_message_id = f"dry-run-{target}"
        if forward_to:
          posted_channel = forward_to
          fallback = "forwarded_reply"
      elif forward_to and forward_to != channel_id:
        guild_id = str(item.get("guild_id")
               or config.get("guild_id") or "")
        plain = content
        if guild_id:
          url = (f"https://discord.com/channels/"
             f"{guild_id}/{channel_id}/{target}")
          if url not in plain:
            plain = f"{plain}\n対象: {url}"
        bot_message_id = send_message(
          token, forward_to, plain, nonce_key=key, lane=item.get("lane") or "primary", mention_allowed=bool(item.get("mention_allowed")))
        posted_channel = forward_to
        fallback = "forwarded_reply"
      elif kind == "transfer" or component == "post":
        _mids=post_mention_user_ids(content,config,now) if component=="post" and item.get("exempt_kind")!="vc_greeting" else None
        bot_message_id = send_message(
          token, channel_id, content, nonce_key=key, lane=item.get("lane") or "primary", mention_allowed=(bool(item.get("mention_allowed")) or component == "post") and (item.get("exempt_kind") == "vc_greeting" or component != "post" or bool(_mids) or _mids is None), mention_user_ids=_mids)
      else:
        try:
          bot_message_id = send_reply(
            token, channel_id, target, content,
            guild_id=item.get("guild_id")
            or config.get("guild_id"), nonce_key=key, lane=item.get("lane") or "primary")
        except urllib.error.HTTPError as exc:
          detail = http_error_detail(exc)
          if ("REPLIES_CANNOT_REPLY_TO_SYSTEM_MESSAGE"
              not in detail):
            exc.discord_detail = detail
            raise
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
              token, channel_id, plain, nonce_key=key, lane=item.get("lane") or "primary", mention_allowed=bool(item.get("mention_allowed")))
            fallback = "plain_system_message"
          except urllib.error.HTTPError as exc2:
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
              token, forward_id, plain, nonce_key=key, lane=item.get("lane") or "primary", mention_allowed=bool(item.get("mention_allowed")))
            fallback = "plain_system_message_forwarded"
            posted_channel = forward_id
    except urllib.error.HTTPError as exc:
      intents[key] = None; changed = True
      detail = (getattr(exc, "discord_detail", None)
           or http_error_detail(exc))
      if exc.code in AUTH_HTTP_CODES:
        record_deferral(attempt_key, "auth")
        attempts_changed = True
        failed = True
        print(f"ERROR posting {path}: {detail}; "
           f"auth deferred, kept in outbox", file=sys.stderr)
        continue
      if exc.code in PERMANENT_HTTP_CODES:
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
      intents[key] = None; changed = True
      print(f"ERROR posting {path}: {exc}", file=sys.stderr)
      record_attempt(attempt_key, f"send_error: {exc}")
      failed = True
      continue
    drop_attempt(attempt_key)
    intents[key] = None; posted_keys.add(key)
    if kind == "transfer":
      ledger["transfer_message_ids"].append(target)
      transferred.add(target)
    else:
      protected={str(x) for x in
          item.get("digest_protected_ids") or []}
      digest_ids = ([str(x) for x in
             item.get("digest_message_ids") or []
             if str(x)==target or str(x) not in protected]
             if item.get("digest_strong_reasons")
             else [target])
      for mid in dict.fromkeys([target] + digest_ids):
        if mid not in replied:
          ledger["replied_message_ids"].append(mid)
          replied.add(mid)
    consume_revival()
    ledger["posts"].append({
      "posted_at": now.isoformat(),
      "kind": kind,
      "dedupe_key": key,
      "channel_id": posted_channel,
      "target_message_id": target,
      "bot_message_id": bot_message_id,
      "reason": item.get("reason", ""),
      "component": component or "", "lane": recorded_lane(item.get("lane"),target,parse_ts(item["created_at"]).timestamp() if item.get("created_at") else now.timestamp()), "api_label": item.get("api_label"), "mention_kind": item.get("mention_kind"),
      "resend": bool(is_resend),
      "dry_run": bool(args.dry_run),
      **({"fallback": fallback} if fallback else {}),
      **({k: item[k] for k in (
        "vc_participant_id", "vc_participant_name",
        "vc_event_message_id", "vc_event_at",
        "vc_greeting_kind", "vocab_category",
        "vocab_expression", "mention_allowed",
        "exempt_kind", "cap_exempt", "internal_log", "internal_log",
        "consecutive_exempt")
       if item.get(k)}),
      **({"digest_message_ids": digest_ids,
        "digest_strong_reasons":
        item.get("digest_strong_reasons") or
        {target: ["target"]}}
       if kind == "reply" else {}),
      **({"forward_to_channel_id": forward_to,
        "target_channel_id": channel_id}
       if forward_to else {}),
    })
    changed = True
    save_json(args.ledger, ledger)
    archive_file(args.archive_dir)
    print(f"posted {kind} for {target} in {channel_id} "
       f"(bot message {bot_message_id})")
  if changed:
    save_json(args.ledger, ledger)
    print("ledger updated")
  if attempts_changed:
    save_json(attempts_path, attempts)
    print("attempts updated")
  return 1 if failed else 0
def main():
  lock_path = DEFAULT_LEDGER + ".lock"
  os.makedirs(os.path.dirname(lock_path), exist_ok=True)
  with open(lock_path, "a+", encoding="utf-8") as fh:
    fcntl.flock(fh, fcntl.LOCK_EX)
    try:
      return _main_locked()
    finally:
      fcntl.flock(fh, fcntl.LOCK_UN)
if __name__ == "__main__":
  sys.exit(main())