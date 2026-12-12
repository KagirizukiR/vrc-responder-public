#!/usr/bin/env python3

import fcntl
import json
import os
import random
import re
import sys
from datetime import datetime
import vocabulary
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

API_VERSION = 1
def update_ledger(path, mutate):
  """台帳書込の単一lock。lock下で再読込してから変更し巻戻しを防ぐ。"""
  os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
  with open(path + ".lock", "a+", encoding="utf-8") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
      with open(path, encoding="utf-8") as fh:
        ledger = json.load(fh)
    except (OSError, ValueError):
      ledger = {}
    result = mutate(ledger)
    tmp = path + ".tmp-%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as fh:
      json.dump(ledger, fh, ensure_ascii=False,
        separators=(",", ":"), sort_keys=True)
      fh.write("\n"); fh.flush(); os.fsync(fh.fileno())
    os.replace(tmp, path)
    return result
def _dict(v):
  return v if isinstance(v, dict) else {}

def parse_ts(value):
  if isinstance(value, datetime):
    return value
  return datetime.fromisoformat(str(value).replace("Z", "+00:00"))

def _message_id(message):
  return str((message or {}).get("id") or "")

def metadata_projection(message, keys=None):
  msg = _dict(message)
  forbidden = {"content", "referenced_message"}
  if keys is None:
    return {
      key: value for key, value in msg.items()
      if key not in forbidden
    }
  return {
    key: msg[key] for key in keys
    if key in msg and key not in forbidden
  }

def has_role(message, role_id, flag_key):
  msg = _dict(message)
  if isinstance(msg.get(flag_key), bool):
    return msg[flag_key]
  roles = msg.get("author_roles")
  if isinstance(roles, bool):
    return False
  return bool(role_id) and str(role_id) in {str(r) for r in roles or []}

def is_ml_crew_message(message, ml_crew_role_id=None):
  # 機械学習媒体船員ロール保有botのみ。名前・author IDでは判定しない。
  msg = _dict(message)
  return bool(msg.get("author_bot")) and not msg.get("webhook_id") \
    and has_role(msg, ml_crew_role_id, "author_has_ml_crew_role")

def mention_window_open(now):
  # 人間向けメンション窓 09:00-21:00 JST。媒体船員は例外で24時間可。
  try: hour=now.hour
  except AttributeError: hour=int(now)
  return 9<=hour<21
def is_ml_crew_member(member,ml_crew_role_id=None):
  # ロール照合のみ。名前・author名では判定しない。
  roles=(member or {}).get("roles") if isinstance(member,dict) else None
  return bool(ml_crew_role_id) and str(ml_crew_role_id) in {str(r) for r in roles or []}
def mention_allowed_for_member(now,member,ml_crew_role_id=None):
  return mention_window_open(now) or is_ml_crew_member(member,ml_crew_role_id)
def allowed_mention_user_ids(content,guild_members,ml_crew_role_id=None,now=None):
  ids=list(dict.fromkeys(re.findall(r"<@!?(\d+)>",content or "")))
  if now is None or mention_window_open(now):return ids
  members=guild_members or {}
  return [i for i in ids if is_ml_crew_member(members.get(i),ml_crew_role_id)]

def is_participant_message(message, bot_application_id="",
                           ml_crew_role_id=None):
  # 抽出対象は「人間と@機械学習媒体船員のみ」。るる自身/webhook除外。
  msg = _dict(message)
  if msg.get("webhook_id"):
    return False
  message_type = msg.get("message_type")
  if message_type is not None and message_type not in (0, 19):
    return False
  if str(msg.get("author_id")) == str(bot_application_id or ""):
    return False
  if not msg.get("author_bot"):
    return True
  return is_ml_crew_message(msg, ml_crew_role_id)

_INTERNAL_LOG_RE = re.compile(r"^`\d{2}:\d{2}:\d{2}`(?:\s|$)")
def is_internal_log_message(message, ml_crew_role_id=None):
  # 媒体船員のシステムデータ出力。抽出では最低優先度、cap消費0。
  return is_ml_crew_message(message, ml_crew_role_id) and bool(
    _INTERNAL_LOG_RE.match(str(_dict(message).get("content") or "")))
def _internal_log_priority(message):
  msg=_dict(message)
  return bool(msg.get("internal_log") or (
    msg.get("author_bot") and _INTERNAL_LOG_RE.match(
      str(msg.get("content") or ""))))
def participant_extract(messages, bot_application_id="",
                        ml_crew_role_id=None):
  kept=[msg for msg in (messages or [])
    if is_participant_message(msg, bot_application_id, ml_crew_role_id)]
  return sorted(kept, key=lambda m: is_internal_log_message(
    m, ml_crew_role_id))

human_extract = participant_extract

# 「るる」名指し機械判定: 文に含まれるだけでは名指しでない。
_RURU_REQUEST = (
  r"(?:これ|それ|あれ|やって|やっといて|聞いて|見て|教えて|"
  r"お願い|頼む|確認|来て|答えて|返事|手伝って|助けて|"
  r"ありがとう|おはよう|こんにちは|こんばんは|やっほ|いる\?|"
  r"いる？|聞こえる|大丈夫|きいて|みて|おしえて|どう|できる|"
  r"しってる|きこえる|たすけて|てつだって|かくにん|きて|"
  r"こたえて|かわいい|すき|だいすき|えらい|すごい|"
  r"がんばって|おつかれ|ただいま|おかえり)")
_RURU_CLEAR_TAIL = re.compile(
  r"^(?:ちゃん|さん)?(?:ー+|〜+)?(?:$|[\s、。！？!?・…」』）)]"
  r"|[\u4e00-\u9fff]"
  r"|は|が|を|に|へ|と|も|で|か|だ|の|っ|って|こと|もの"
  r"|でも|だから|そして|けど|けれど|しかし|また|それで"
  r"|かわいい|すき|だいすき|えらい|すごい|"
  + _RURU_REQUEST[3:])
_EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")
# 第三者言及は具体形だけ。るる+助詞(に等)は明瞭側を優先する。
_RURU_REFERENCE = re.compile(
  r"るる(?:ちゃん|さん)?(?:の(?:投稿|発言|話|こと|言葉|ノート|絵|写真)"
  r"|が(?:言ってた|言った|投稿した|話してた|書いてた))")
def _ruru_clear(text, previous_is_ruru=False):
  for m in re.finditer("るる", text):
    tail = text[m.end():]
    stripped = re.sub(r"^(?:ちゃん|さん)?(?:ー+|〜+)?", "", tail)
    if _RURU_CLEAR_TAIL.match(tail) or _EMOJI_RE.match(stripped):
      return True
  return False
def ruru_named(content):
  return _ruru_clear(str(content or ""))
def return_component(candidate_count, round_no=0, max_rounds=3):
  """高速回帰履歴コンポネント: 抽出で全落ちしたら即before回帰。
  帰還コンポーネント（フラグ無し抽出直後）と単一正本。"""
  dropped = not candidate_count
  back = dropped and round_no < max_rounds
  return {"all_dropped": dropped, "return_to_acquisition": back,
          "module": "高速回帰履歴", "order": ["before"],
          "round": round_no, "max_rounds": max_rounds,
          "next_phase": "acquisition" if back else "definition"}
def flagless_response_detect(message, bot_application_id="",
                             ml_crew_role_id=None,
                             previous_message=None):
  """時間抽出と帰還の間: 明瞭/曖昧は以下抽象をskipし文脈へ。"""
  msg = _dict(message)
  base = {"kind": None, "api_label": None,
          "llm_review_required": False,
          "skip_abstract_modules": False,
          "next_phase": "pass_through", "internal_log": False}
  if not is_participant_message(msg, bot_application_id, ml_crew_role_id):
    return {"classification": "none", **base}
  if is_internal_log_message(msg, ml_crew_role_id):
    return {"classification": "third_party", **base, "internal_log": True}
  text = str(msg.get("content") or "")
  if "るる" not in text:
    return {"classification": "third_party", **base}
  prev = _dict(previous_message)
  previous_is_ruru = bool(bot_application_id) and str(
    prev.get("author_id") or "") == str(bot_application_id)
  if _RURU_REFERENCE.search(text):
    # 直前がるる発言なら会話継続の可能性をLLM判定へ即時wakeし、
    # 文脈が無ければ第三者言及として通常候補へ通過させる。
    if not previous_is_ruru:
      return {"classification": "third_party", **base}
    return {"classification": "ambiguous",
            "kind": "ruru_named_ambiguous",
            "api_label": "応答(曖昧)", "llm_review_required": True,
            "skip_abstract_modules": True,
            "next_phase": "context", "internal_log": False}
  if _ruru_clear(text, previous_is_ruru):
    return {"classification": "clear", "kind": "ruru_named",
            "api_label": "応答", "llm_review_required": False,
            "skip_abstract_modules": True,
            "next_phase": "context", "internal_log": False}
  return {"classification": "ambiguous",
          "kind": "ruru_named_ambiguous",
          "api_label": "応答(曖昧)", "llm_review_required": True,
          "skip_abstract_modules": True,
          "next_phase": "context", "internal_log": False}

def nonhuman_rejection_ids(messages, bot_application_id="",
             target_channel_ids=None, ml_crew_role_id=None):
  targets = ({str(c) for c in target_channel_ids}
       if target_channel_ids is not None else None)
  out = []
  for msg in messages or []:
    if not isinstance(msg, dict) or not msg.get("id"):
      continue
    if not msg.get("author_bot") or msg.get("webhook_id"):
      continue
    if is_ml_crew_message(msg, ml_crew_role_id):
      continue
    if str(msg.get("author_id")) == str(bot_application_id or ""):
      continue
    message_type = msg.get("message_type")
    if message_type is not None and message_type not in (0, 19):
      continue
    if targets is not None:
      home = str(msg.get("parent_id")
           or msg.get("channel_id") or "")
      if home not in targets:
        continue
    out.append(str(msg["id"]))
  return out

def reconcile_participant_ledger(messages, ledger,
                                 bot_application_id="",
                                 ml_crew_role_id=None, now=None,
                                 archive_target_ids=None):
  """ロール追加・抽出条件変更時の過去台帳不整合を自走復旧。
  機械学習媒体船員ロール該当の旧却下を除去し、実投稿なき
  digest吸収 replied へ再返信可タグを付ける。名前/ID名指し禁止。
  posted archive実在は台帳posts欠落でも実投稿証拠として扱い、
  タグを付けない(dup24: archive実在・台帳欠落で誤タグ)。"""
  ml_ids = {str(m.get("id")) for m in messages or []
            if is_ml_crew_message(m, ml_crew_role_id)}
  rejected = ledger.get("rejected_message_ids") or []
  revived = [str(x) for x in rejected if str(x) in ml_ids]
  if revived:
    ledger["rejected_message_ids"] = [
      x for x in rejected if str(x) not in ml_ids]
    stamp = (now or datetime.now()).isoformat() \
      if hasattr(now or datetime.now(), "isoformat") else str(now)
    ledger.setdefault("revived_message_ids", {}).update(
      {mid: stamp for mid in revived})
  posted = {str(p.get("target_message_id")) for p in
            ledger.get("posts") or []}
  posted |= {str(x) for x in archive_target_ids or []}
  # snapshot内るる返信も実投稿証拠(archive欠落時の誤タグ防止)。
  if bot_application_id:
    posted |= {str(m.get("referenced_message_id"))
               for m in messages or []
               if str(m.get("author_id") or "")
               == str(bot_application_id)
               and m.get("referenced_message_id")}
  tags = ledger.setdefault("tags", {})
  revived_replied = []
  try:
    import third_structure
  except ImportError:
    third_structure = None
  for mid in ledger.get("replied_message_ids") or []:
    mid = str(mid)
    if mid not in ml_ids or mid in posted:
      continue
    if third_structure and third_structure.re_replyable(ledger, mid):
      continue
    if third_structure:
      tags[mid] = third_structure.append_tag(
        tags.get(mid, ""), "再返信可", now or datetime.now())
    revived_replied.append(mid)
  return {"revived_rejected": revived,
          "revived_replied": revived_replied}

def reconcile_posted_archive(messages, ledger, archive_items,
                             bot_application_id=""):
  """posted archive+snapshot bot返信証拠で台帳欠落を復元。

  archive単独では実投稿と断言せず、snapshot内のるる返信
  (referenced_message_id一致)を必須証拠にする。
  """
  bot_replies = {}
  for m in messages or []:
    if str(m.get("author_id")) != str(bot_application_id or ""):
      continue
    ref = str(m.get("referenced_message_id") or "")
    if ref:
      bot_replies.setdefault(ref, m)
  posts = ledger.setdefault("posts", [])
  known = {str(p.get("dedupe_key") or "") for p in posts}
  replied = ledger.setdefault("replied_message_ids", [])
  restored = []
  for item in archive_items or []:
    if item.get("kind") != "reply":
      continue
    target = str(item.get("target_message_id") or "")
    key = str(item.get("dedupe_key") or ("reply:" + target))
    evidence = bot_replies.get(target)
    if not target or key in known or not evidence:
      continue
    # referenced一致が実投稿証拠。生成文面差で復元を止めない。
    posts.append({
      "posted_at": evidence.get("timestamp"),
      "kind": "reply", "dedupe_key": key,
      "channel_id": str(item.get("channel_id") or
                        evidence.get("channel_id") or ""),
      "target_message_id": target,
      "bot_message_id": str(evidence.get("id") or ""),
      "reason": item.get("reason", ""),
      "component": item.get("component", ""),
      "resend": False, "dry_run": False,
      "recovered_archive": True,
      **({"digest_message_ids": item["digest_message_ids"]}
         if item.get("digest_message_ids") else {}),
    })
    known.add(key)
    for mid in item.get("digest_message_ids") or [target]:
      if str(mid) not in replied:
        replied.append(str(mid))
    if target not in replied:
      replied.append(target)
    restored.append(target)
  return restored

def has_required_role(message, required_role_id):
  if not required_role_id:
    return True
  msg = _dict(message)
  if isinstance(msg.get("author_has_required_role"), bool):
    return msg["author_has_required_role"]
  roles = msg.get("author_roles")  # old snapshot: list (or bool)
  if isinstance(roles, bool):
    return roles
  return str(required_role_id) in {str(r) for r in roles or []}

def participant_role_ok(message, required_role_id, ml_crew_role_id=None):
  # 認証持ち人間、または機械学習媒体船員ロール保有bot。
  return is_ml_crew_message(message, ml_crew_role_id) or \
    has_required_role(message, required_role_id)

def _normalize_raw_message(message):
  # 取得側raw(Discord API形式)とsnapshot正規化形式を単一判定へ揃える。
  msg = dict(_dict(message))
  author = _dict(msg.get("author"))
  if author:
    msg.setdefault("author_id", author.get("id"))
    if "author_bot" not in msg and "bot" in author:
      msg["author_bot"] = bool(author.get("bot"))
  if "message_type" not in msg and "type" in msg:
    msg["message_type"] = msg.get("type")
  member = msg.get("member")
  if isinstance(member, dict) and "author_roles" not in msg:
    msg["author_roles"] = member.get("roles") or []
  ref = _dict(msg.get("referenced_message"))
  if ref and "reply_to_bot" not in msg:
    msg["reply_to_bot"] = str(
      _dict(ref.get("author")).get("id") or ref.get("author_id")
      or "")
  return msg

def participant_candidate_message(message, bot_id="", excluded=(),
                                  config=None):
  """取得側・選出側共通の参加者候補判定(単一正本)。
  人間+@機械学習媒体船員のみ、ロール不明は候補に数えない。"""
  msg = _normalize_raw_message(message)
  config = _dict(config)
  required = str(_dict(config.get("required_role")).get("id") or "")
  ml_crew = str(_dict(config.get("ml_crew_role")).get("id") or "")
  if str(msg.get("id")) in {str(x) for x in excluded or ()}:
    return False
  if not str(msg.get("content") or "").strip():
    return False
  if not is_participant_message(msg, bot_id, ml_crew):
    return False
  if "author_has_required_role" in msg or \
      "author_has_ml_crew_role" in msg:
    return msg.get("author_has_required_role") is True or \
      msg.get("author_has_ml_crew_role") is True
  if required or ml_crew:
    if isinstance(msg.get("member"), dict) or \
        "author_roles" in msg:
      return participant_role_ok(msg, required, ml_crew)
    # snapshot正規化はFalse flagを落とすため、flag欠落=ロール
    # 不明/無し。取得側だけ候補に数えると帰還が止まり定期・
    # 長期が飢餓する(2026-12-12実測)。選出側と一致させる。
    return False
  return True

def random_candidate_message(message, bot_id="", excluded=(),
                             config=None):
  """通常(random)候補判定の単一正本。取得側帰還判定と選出側で共用。
  明瞭/曖昧名指し・メンション・bot返信・内部ログは通常候補に
  数えない(応答/最低優先度側の対象)。第三者言及は通常候補。"""
  msg = _normalize_raw_message(message)
  config = _dict(config)
  ml_crew = str(_dict(config.get("ml_crew_role")).get("id") or "")
  if not participant_candidate_message(msg, bot_id, excluded, config):
    return False
  if is_internal_log_message(msg, ml_crew) or msg.get("internal_log"):
    return False
  if msg.get("mentions_bot") or any(
      str(_dict(m).get("id")) == str(bot_id)
      for m in msg.get("mentions") or []):
    return False
  if msg.get("reply_to_bot") is True or (
      bot_id and str(msg.get("reply_to_bot") or "") == str(bot_id)):
    return False
  detect = flagless_response_detect(msg, bot_id, ml_crew)
  return detect.get("classification") == "third_party"

def role_extract(messages, required_role_id, exempt_ids=None):
  exempt = {str(x) for x in (exempt_ids or [])}
  return [
    msg for msg in (messages or [])
    if _message_id(msg) in exempt
    or has_required_role(msg, required_role_id)
  ]

def ledger_excluded_ids(ledger, excluded_ids=None):
  try:
    import third_structure
  except ImportError:
    ledger = _dict(ledger)
    return (
      {str(x) for x in ledger.get("replied_message_ids", [])}
      | {str(x) for x in ledger.get("failed_message_ids", [])}
      | {str(x) for x in ledger.get("rejected_message_ids", [])}
      | {str(x) for x in (excluded_ids or [])}
    )
  return third_structure.ledger_excluded_ids_b2(ledger, excluded_ids)

def ledger_filter(messages, ledger, excluded_ids=None):
  excluded = ledger_excluded_ids(ledger, excluded_ids)
  kept, dropped = [], []
  for msg in messages or []:
    if _message_id(msg) in excluded:
      dropped.append(msg)
    else:
      kept.append(msg)
  return kept, dropped

def recent_pool(candidates, window_hours, now):
  try:
    window = float(window_hours)
  except (TypeError, ValueError):
    window = 3
  now = parse_ts(now)
  pool = []
  for ts, msg in candidates or []:
    age_hours = (now - parse_ts(ts)).total_seconds() / 3600.0
    if 0 <= age_hours < window:
      pool.append((parse_ts(ts), msg))
  pool.sort(key=lambda pair: (_internal_log_priority(pair[1]), pair[0], _message_id(pair[1])))
  return [msg for _ts, msg in pool]

def band_groups(candidates, edges, now, closed_end):
  """非空帯[(edge,queue)]若い順。closed_end:上限帯/開始帯。"""
  edges = [float(edge) for edge in (edges or [])]
  if len(edges) < (2 if closed_end else 1):
    return []
  now = parse_ts(now)
  by_band = {}
  for ts, msg in candidates or []:
    ts = parse_ts(ts)
    age = (now - ts).total_seconds() / 3600.0
    if age < edges[0] or (closed_end and age >= edges[-1]):
      continue
    band = next((i for i in range(len(edges) - 1)
          if edges[i] <= age < edges[i + 1]),
          len(edges) - 2 if closed_end else len(edges) - 1)
    by_band.setdefault(band, []).append((ts, msg))
  def grp(band):
    edge = edges[band + 1] if closed_end else edges[band]
    return (int(edge) if edge.is_integer() else edge), sorted(
      by_band[band], key=lambda p: (_internal_log_priority(p[1]), p[0], _message_id(p[1])))
  return [grp(b) for b in sorted(by_band)]

def interleave_band_groups(groups, rotation=0):
  """rotation帯を先頭に各帯1件ずつ巡回(旧帯飢餓防止・到達保証)。"""
  groups = [(edge, list(queue)) for edge, queue in (groups or [])
            if queue]
  if not groups:
    return None
  try:
    start = int(rotation or 0) % len(groups)
  except (TypeError, ValueError):
    start = 0
  ordered = groups[start:] + groups[:start]
  return ordered[0][0], [q[d] for d in range(
    max(len(q) for _e, q in ordered)) for _e, q in ordered
    if d < len(q)]

def periodic_band_groups(c, e, now): return band_groups(c, e, now, True)
def longterm_band_groups(c, e, now): return band_groups(c, e, now, False)
def periodic_band_pool(c, e, now, rotation=0):
  return interleave_band_groups(periodic_band_groups(c, e, now), rotation)
def longterm_band_pool(c, e, now, rotation=0):
  return interleave_band_groups(longterm_band_groups(c, e, now), rotation)

def home_channel_id(message):
  msg = _dict(message)
  return str(
    msg.get("parent_id") if msg.get("is_thread")
    else msg.get("channel_id") or "")

def transfer_classification(component=None, kind=None, lane=None):
  """話題転送=返信系(primary/fallback・定期・長期)+名指し、話題応答=応答系。"""
  if kind in ("ruru_named", "ruru_named_ambiguous"):
    return ("話題転送", "名指し")
  if component == "response" or kind in (
      "mention", "reply_to_bot", "reply_to_note", "reply_to_webhook",
      "pin_to_bot", "pin_to_note", "dengon_ack", "action_request"):
    return ("話題応答", "応答系")
  if component in ("recent", "periodic", "longterm",
                   "primary", "fallback") or (
      lane in ("primary", "fallback")
      and component in (None, "recent")):
    return ("話題転送", "返信系")
  return (None, None)

def _forward_dest(home, config, kind=None, component=None, lane=None):
  if kind in ("pin_to_bot", "pin_to_note"):
    return None
  channels = {str(c.get("id")): c for c in
              (config or {}).get("channels", [])
              if isinstance(c, dict)}
  if home in channels:
    return channels[home].get("reply_via_forward_channel_id")
  name, _family = transfer_classification(component, kind, lane)
  # 対象外は話題応答と名指し(話題転送)だけざつだん！へ。返信系はその場。
  if name == "話題応答" or kind in (
      "ruru_named", "ruru_named_ambiguous"):
    return ((config or {}).get("response_module") or {}).get(
        "forward_channel_id")
  return None

def response_forward_channel_id(message, config, kind=None,
                                component=None, lane=None):
  """ピン感謝はその場。対象外応答/名指しと日記はざつだん！へ。"""
  return _forward_dest(home_channel_id(message), config,
                       kind, component, lane)

def post_destination(channel_id, config, component=None, api_label=None,
                     target_id=None, exempt_kind=None,
                     spontaneous_post=False):
  """投稿フォールバック宛先はざつだん！固定。VC挨拶と、寂しい高による
  自発投稿(フォールバックではない)は指定宛先のまま。"""
  if exempt_kind in ("vc_greeting","heart") or spontaneous_post:
    return str(channel_id or "")
  if component == "post" or api_label == "投稿" or str(
      target_id or "").startswith("post-"):
    return str(((config or {}).get("response_module") or {}).get(
        "forward_channel_id") or "1449210377912061992")
  return str(channel_id or "")

def route_for_channel(channel_id, config, kind=None, component=None,
                      lane=None, parent_id=None):
  """configだけで宛先を機械決定。threadはparentで対象判定しその場。"""
  home = str(channel_id or "")
  dest = _forward_dest(str(parent_id or home), config,
                       kind, component, lane)
  return (home, str(dest) if dest else None)

def transfer_route(message, config, kind=None, component=None,
                   content_less=False, lane=None):
  dest = response_forward_channel_id(
      message, config, kind, component, lane)
  required = bool(dest) and not content_less
  name, family = transfer_classification(component, kind, lane)
  return {"required": required,
          "destination_channel_id": str(dest) if required else None,
          "suppress_forward_fallback": bool(content_less and dest),
          "kind": kind, "component": component, "lane": lane,
          "transfer_component": name, "transfer_family": family}

def channel_kind(message, config_by_id):
  configured = (config_by_id or {}).get(home_channel_id(message)) or {}
  return "voice" if str(configured.get("kind") or "text") == "voice" \
    else "text"

def trailing_bot_count(messages, bot_id, ignore_ids=(), now=None):
  """newest-firstの末尾bot連投数。24h以上の休眠gapで連投は切れる。

  休眠明け1件目(定期)の直後に旧連投を合算すると、同時選出された
  長期が連続制限でdefer→退役し宛先が再び24h塞がる(2026-12-12
  18:25 りある部: 定期投稿12秒後の長期がdeferred_consecutive)。
  gap以後の連投だけ数え、制限2件・capは維持する。"""
  ignore = {str(x) for x in ignore_ids or ()}
  trailing, newer_ts, latest_ts = 0, None, None
  for msg in messages or []:
    if _message_id(msg) in ignore:
      continue
    author = str(msg.get("author_id")
                 or _dict(msg.get("author")).get("id") or "")
    if not bot_id or author != str(bot_id):
      break
    try:
      ts = parse_ts(msg["timestamp"])
    except (KeyError, TypeError, ValueError):
      ts = None
    if ts and newer_ts and (newer_ts - ts).total_seconds() >= 24 * 3600:
      break
    trailing += 1
    if latest_ts is None:
      latest_ts = ts
    if ts:
      newer_ts = ts
  if now is not None and latest_ts is not None and (
      parse_ts(now) - latest_ts).total_seconds() >= 24 * 3600:
    return 0
  return trailing

def consecutive_channel_states(snapshot, config, limits, now, bot_id,
               ignore_message_ids=None):
  config = config or {}
  limits = limits or {}
  now = parse_ts(now)
  config_by_id = {
    str(channel.get("id")): channel
    for channel in config.get("channels", [])
    if isinstance(channel, dict)
  }
  try:
    limit = int(limits.get("max_consecutive_text_replies", 2))
  except (TypeError, ValueError):
    limit = 2
  ignore_ids = {str(x) for x in (ignore_message_ids or [])}
  grouped = {}
  for msg in (snapshot or {}).get("messages", []):
    if _message_id(msg) in ignore_ids:
      continue
    try:
      ts = parse_ts(msg["timestamp"])
    except (KeyError, TypeError, ValueError):
      continue
    if ts > now:
      continue
    grouped.setdefault(
      str(msg.get("channel_id") or ""), []).append((ts, msg))

  states = {}
  for channel_id, pairs in grouped.items():
    pairs.sort(key=lambda pair: (pair[0], _message_id(pair[1])))
    trailing = trailing_bot_count(
      [msg for _ts, msg in reversed(pairs)], bot_id, now=now)
    latest = pairs[-1][1]
    kind = channel_kind(latest, config_by_id)
    # 幻覚確率アトリエ等config consecutive_exempt channelは
    # 連続返信上限に含めない（2件以上可。cap・exactly-once維持）。
    consec_exempt = bool(
      (config_by_id.get(home_channel_id(latest)) or {})
      .get("consecutive_exempt"))
    states[channel_id] = {
      "channel_id": channel_id,
      "channel_name": latest.get("channel_name") or "",
      "is_thread": bool(latest.get("is_thread")),
      "parent_id": (
        str(latest["parent_id"])
        if latest.get("parent_id") else None),
      "parent_name": latest.get("parent_name"),
      "channel_kind": kind,
      "reply_target": home_channel_id(latest) in config_by_id,
      "trailing_bunshin_posts": trailing,
      "limit": limit if limit > 0 else None,
      # 連続制限は直近の連投防止。最終投稿が24h以上前なら
      # 休眠チャネルの長期候補を永久に飢餓させない。
      "consecutive_exempt": consec_exempt,
      "blocked": bool(
        kind == "text" and limit > 0 and trailing >= limit
        and not consec_exempt
        and (now - pairs[-1][0]).total_seconds() < 24 * 3600),
    }
  return states

def random_gate(rng, probability):
  return rng.random() < float(probability)

def seeded_random(seed=None):
  return random.Random(seed)

# ランダムモジュール群>ランダムコンポーネント（2026-12-11是正）:
# 候補→文脈→ソート→ダイジェストを最新順の優先帯（最直近5分以内、
# 直近5分-3h、定期3-6/6-12/12-24/24-72/72-168h、長期168h〜段階）
# で束ね、帯内ランダムに1つずつDBSレーンへ送る。レーン数分を
# 同時に選出し、残りは連鎖で全て選出できるよう順序を保持する。
# 応答はそのまま通過。連続制限blockedは選出せずレーンも消費せず
# 残存として返し、選出可能分が枯渇したら高速回帰を即発火する
# （blocked残存は投稿fallbackを抑止するが回帰は止めない）。
DBS_LANES = 3
# worker pool単一正本（2026-12-11最直近3増設）: 経路→同時レーン数。
# ランダム選出レーン1/2/3のapi_labelでDBS振分先が決まる。
WORKER_POOLS = {"most_recent_primary": 3, "most_recent_fallback": 3,
                "primary": 3, "fallback": 3,
                "response": 3, "periodic": 1, "longterm": 1}
def pool_for_packet(x):
  """wake/packet→worker pool。最直近は最直近プライマリ/
  フォールバックDBSへ、直近はプライマリ/フォールバックへ。
  定期/長期/応答は各専用。対象がある時だけwake（queue空は無言）。"""
  x = _dict(x)
  # lane自体が最直近pool名ならそのまま(最直近fallbackを
  # primaryへ読み替えない)。旧lane=fallback+最直近も互換。
  if x.get("lane") in ("most_recent_primary",
                       "most_recent_fallback"):
    return x["lane"]
  labels = [x.get("api_label")] + [
      _dict(t).get("api_label") for t in x.get("targets") or []] + [
      _dict(t).get("api_label") for t in x.get("packets") or []]
  if "最直近" in labels:
    return ("most_recent_fallback" if x.get("lane") == "fallback"
            else "most_recent_primary")
  comp = x.get("component")
  if comp in ("periodic", "longterm", "response"):
    return comp
  return "fallback" if x.get("lane") == "fallback" else "primary"
def shard_for_packet(x, pool=None):
  """pool内shard(1..3)。ランダム選出dbs_laneをそのまま使う。"""
  x = _dict(x)
  for src in [x] + [_dict(t) for t in x.get("targets") or []] + \
      [_dict(t) for t in x.get("packets") or []]:
    lane = src.get("dbs_lane")
    if str(lane) in ("1", "2", "3"):
      return int(lane)
  import hashlib
  tid = str(x.get("target_id") or "")
  return int(hashlib.sha256(tid.encode()).hexdigest(), 16) % 3 + 1
_RANDOM_BAND_EDGES_HOURS = (5/60, 3, 6, 12, 24, 72, 168, 720,
  2160, 4320, 8760, 26280, 43800, 87600)
def random_band_label(age_hours):
  if age_hours is None:
    return None
  if age_hours < 5/60:
    return "最直近"
  if age_hours < 3:
    return "直近"
  if age_hours < 168:
    return "定期"
  return "長期"
def _digest_age_hours(item, now):
  stamp = _dict(item).get("timestamp")
  if not stamp or now is None:
    return None
  try:
    return (parse_ts(now) - parse_ts(stamp)).total_seconds() / 3600.0
  except (TypeError, ValueError):
    return None
LOWEST_PRIORITY_TAG = "優先度最低"
def has_lowest_priority_tag(item):
  """タグ「優先度最低」判定。内部ログはこのタグとして接続する。"""
  msg = _dict(item)
  tags = msg.get("tags") or msg.get("tag") or []
  if isinstance(tags, str):
    tags = [tags]
  return bool(LOWEST_PRIORITY_TAG in tags
              or _internal_log_priority(msg))
def digest_tags(item):
  tags = _dict(item).get("tags") or []
  tags = [tags] if isinstance(tags, str) else list(tags)
  if has_lowest_priority_tag(item) \
          and LOWEST_PRIORITY_TAG not in tags:
    tags.append(LOWEST_PRIORITY_TAG)
  return tags
def fast_regression(blocked_count=0, api_label=None):
  """高速回帰現在・履歴: ダイジェスト枯渇の瞬間に取得へ回帰し
  snapshot最新を回収、最新が無ければbeforeして取得する契約。
  回帰中は候補ゼロとみなさず投稿fallbackを発火させない。"""
  return {"required": True, "module": "高速回帰現在・履歴",
    "next_phase": "acquisition", "api_label": api_label,
    "order": ["snapshot_latest", "before"],
    "blocked_retained": int(blocked_count or 0),
    "fallback_post_allowed": False}
def random_digest_order(rng, digests, now=None, api_label=None):
  """(選出順, blocked残存[新しい順])。応答は入力順のまま通過。"""
  items = list(digests or [])
  if api_label in ("応答", "応答(曖昧)"):
    return items, []
  blocked = [m for m in items
             if _dict(m).get("consecutive_blocked")]
  blocked.sort(key=lambda m: (str(_dict(m).get("timestamp") or ""),
               str(_dict(m).get("id") or _dict(m).get("target_id")
                   or "")), reverse=True)
  groups = {}
  for m in items:
    if _dict(m).get("consecutive_blocked"):
      continue
    age = _digest_age_hours(m, now)
    band = (len(_RANDOM_BAND_EDGES_HOURS) if age is None else
            next((i for i, e in enumerate(_RANDOM_BAND_EDGES_HOURS)
                  if age < e), len(_RANDOM_BAND_EDGES_HOURS)))
    # タグ「優先度最低」はどれだけ新しくても一番後回し。
    # 媒体船員内部ログはこのタグとして扱う（帯より外側）。
    key = (has_lowest_priority_tag(m), band)
    groups.setdefault(key, []).append(m)
  order = []
  for key in sorted(groups):
    group = groups[key][:]
    rng.shuffle(group)
    order.extend(group)
  return order, blocked
def random_select_digests(rng, digests, lanes=DBS_LANES,
                          probability=1.0, now=None,
                          api_label=None):
  """レーン数分を1つずつ選出。残り・blocked・回帰要否を返す。"""
  try:
    lanes = max(0, int(lanes))
  except (TypeError, ValueError):
    lanes = DBS_LANES
  order, blocked = random_digest_order(rng, digests, now, api_label)
  if not random_gate(rng, probability):
    return {"passed": False, "selected": [], "remaining": order,
            "blocked": blocked, "api_label": api_label,
            "acquisition_regression": None}
  selected, remaining = order[:lanes], order[lanes:]
  return {"passed": True, "selected": selected,
          "remaining": remaining, "blocked": blocked,
          "api_label": api_label,
          "acquisition_regression": (
            fast_regression(len(blocked), api_label)
            if not order else None)}

_VOICE_ID_RE = re.compile(r"(\d{5,})")

def _voice_event_time(embed, message):
  stamp = (embed or {}).get("timestamp") or \
    (message or {}).get("timestamp")
  try:
    return parse_ts(stamp)
  except (TypeError, ValueError):
    return None

def voice_join_events(snapshot, config, ledger, now,
           queued_participant_ids=None):
  """voice-logから参加/おかえり/またねを機械判定するfallback経路。

  瞬間rejoin(既定3秒未満)は回線/端末変更として挨拶対象外。
  退室は3秒経過後だけfarewell、再入室は3秒以上なら期間を問わずreturn。
  通常joinだけ既存cooldownを適用する。
  """
  snapshot = snapshot if isinstance(snapshot, dict) else {}
  config = config if isinstance(config, dict) else {}
  cfg = config.get("voice_greeting") or {}
  if not cfg.get("enabled", True):
    return []
  source_id = str(cfg.get("source_channel_id") or "")
  source_name = str(cfg.get("source_channel_name") or "voice-log")
  target_name = str(cfg.get("target_voice_channel_name") or "")
  max_age = float(cfg.get("max_event_age_minutes", 15)) * 60
  cooldown = float(cfg.get("cooldown_minutes", 120)) * 60
  instant = float(cfg.get("instant_rejoin_seconds", 3))
  farewell_delay = float(cfg.get("farewell_delay_seconds", 3))
  # fallback管轄移転: primary(Gateway)が1分以内に挨拶したら台帳で止まる。
  # voice-log側が即queueすると台帳未着地で二重投稿になるため60秒待つ。
  fallback_delay = float(cfg.get("fallback_delay_seconds", 60))
  # fallback管轄移転: primary(Gateway)が1分以内に挨拶したら台帳で止まる。
  # voice-log側が即queueすると台帳未着地で二重投稿になるため60秒待つ。
  fallback_delay = float(cfg.get("fallback_delay_seconds", 60))
  bot_id = str(config.get("bot_application_id") or "")
  participants = snapshot.get("voice_participants") or {}
  authors = {}
  for msg in snapshot.get("messages") or []:
    if isinstance(msg, dict) and msg.get("author_id"):
      authors[str(msg["author_id"])] = msg
  ledger = _dict(ledger)
  done = {str(x) for x in ledger.get("replied_message_ids", [])}
  done |= {str(x) for x in ledger.get("failed_message_ids", [])}
  done |= {str(p.get("target_message_id") or "")
    for p in ledger.get("posts", [])}
  done |= {str(k).split(":", 1)[-1] for k, v in
    (ledger.get("posting_intents") or {}).items() if v}
  queued = {str(x) for x in (queued_participant_ids or [])}
  last_greeted = {}
  greeted_after = {}
  for post in ledger.get("posts", []):
    pid = str(post.get("vc_participant_id") or "")
    if not pid:
      continue
    try:
      posted = parse_ts(post.get("posted_at"))
    except (TypeError, ValueError):
      continue
    kind = str(post.get("vc_greeting_kind") or "join")
    key = (pid, kind)
    if key not in last_greeted or posted > last_greeted[key]:
      last_greeted[key] = posted
    greeted_after.setdefault(key, []).append(posted)
  raw_events = []
  for msg in snapshot.get("messages") or []:
    if not isinstance(msg, dict):
      continue
    if source_id:
      if str(msg.get("channel_id") or "") != source_id:
        continue
    elif msg.get("channel_name") != source_name:
      continue
    for embed in msg.get("embeds") or []:
      if not isinstance(embed, dict):
        continue
      title = str(embed.get("title") or "").lower()
      description = str(embed.get("description") or "")
      action = None
      if "joined voice" in title:
        if not target_name or target_name in description:
          action = "join"
      elif "left voice" in title:
        if not target_name or target_name in description:
          action = "leave"
      elif "changed voice" in title:
        lines = description.splitlines()
        before = " ".join(x for x in lines if "before" in x.lower())
        after = " ".join(x for x in lines if "after" in x.lower())
        if target_name and target_name in after and target_name not in before:
          action = "join"
        elif target_name and target_name in before and target_name not in after:
          action = "leave"
      if not action:
        continue
      footer = str((embed.get("footer") or {}).get("text") or "")
      match = _VOICE_ID_RE.search(footer)
      if not match:
        continue
      participant_id = match.group(1)
      if participant_id == bot_id:
        continue
      info = participants.get(participant_id)
      if info is None and participant_id in authors:
        author = authors[participant_id]
        info = {"name": author.get("author_name", ""),
            "bot": bool(author.get("author_bot"))}
      if not isinstance(info, dict) or info.get("bot"):
        continue
      event_at = _voice_event_time(embed, msg)
      if event_at is None:
        continue
      name = str((embed.get("author") or {}).get("name")
           or info.get("name") or "みんな")
      name = re.sub(r"#\d{4}$", "", name).strip() or "みんな"
      raw_events.append({
        "action": action,
        "message_id": str(msg.get("id") or ""),
        "participant_id": participant_id,
        "participant_name": name,
        "event_at": event_at,
      })
  raw_events.sort(key=lambda e: (e["event_at"], e["message_id"]))
  events = []
  last_leave = {}
  for index, raw in enumerate(raw_events):
    pid = raw["participant_id"]
    event_at = raw["event_at"]
    age = (now - event_at).total_seconds()
    if raw["action"] == "leave":
      last_leave[pid] = raw
      next_join = next((x for x in raw_events[index + 1:]
          if x["participant_id"] == pid and x["action"] == "join"), None)
      if next_join and (next_join["event_at"] - event_at).total_seconds() < instant:
        continue
      if age < max(farewell_delay, fallback_delay) or age > max_age:
        continue
      kind = "farewell"
    else:
      leave = last_leave.pop(pid, None)
      if leave:
        gap = (event_at - leave["event_at"]).total_seconds()
        if gap < instant:
          continue
        kind = "return"
      else:
        kind = "join"
      if age < fallback_delay or age > max_age:
        continue
    event_id = f"{raw['message_id']}-{pid}"
    if kind != "join":
      event_id += f"-{kind}"
    if event_id in done or pid in queued or f"{pid}:{kind}" in queued:
      continue
    if kind == "join":
      greeted = last_greeted.get((pid, "join"))
      if greeted is not None and (now - greeted).total_seconds() < cooldown:
        continue
    elif any((posted - event_at).total_seconds() >= -5
        for posted in greeted_after.get((pid, kind), [])):
      continue
    events.append({
      "event_id": event_id,
      "message_id": raw["message_id"],
      "participant_id": pid,
      "participant_name": raw["participant_name"],
      "event_at": event_at.isoformat(),
      "channel_id": str(cfg.get("target_channel_id") or ""),
      "vc_greeting_kind": kind,
    })
  return events

def voice_greeting_choice(event, repo=None):
  event = event or {}
  kind = str(event.get("vc_greeting_kind") or "join")
  if kind not in vocabulary.VC_GREETING_CATEGORIES:
    kind = "join"
  category = vocabulary.VC_GREETING_CATEGORIES[kind]
  seed = str(event.get("event_id") or "")
  try:
    expression = vocabulary.mechanical_pick(
        repo, category, seed=seed) if repo else None
  except (OSError, ValueError):
    expression = None
  if not expression:
    fallbacks = {
      "join": ("{name}、いらっしゃい！るるだよ",
               "やっほ、{name}！ゆっくりしてってね",
               "{name}、来てくれたんだね！"),
      "return": ("{name}、おかえり！",
                 "おかえり、{name}！",
                 "{name}、おかえりなさい！"),
      "farewell": ("{name}、またね！",
                   "またね、{name}！",
                   "{name}、また会おうね、またね！"),
    }
    expression = fallbacks[kind][sum(seed.encode()) % len(fallbacks[kind])]
  pid = str(event.get("participant_id") or "")
  name = str(event.get("participant_name") or "みんな")
  mention = f"<@{pid}>" if pid.isdigit() else name
  text = expression.replace("{name}", mention)
  if pid.isdigit() and mention not in text:
    text = f"{mention}、{text}"
  return {"text": text, "category": category,
      "expression": expression, "vc_greeting_kind": kind}

_ACTIVITY_KIND={0:"game",1:"streaming",2:"listening",3:"watching",4:"custom",5:"competing"}
def running_tasks(snapshot,user_id=None):
  """分析モジュール群>画面共有分析>現在実行タスク参照: Presence activity/vc_gamesを機械分類。
  画面共有閲覧・VC参加聴取・音声付与は未実装（設計境界）。"""
  snap=snapshot or {};pres=snap.get("presences") or {};voice=snap.get("voice_participants") or {}
  games=snap.get("vc_games") or {};members=snap.get("guild_members") or {}
  ids=[str(user_id)] if user_id else sorted(set(pres)|set(voice)|set(games))
  users=[]
  for uid in ids:
    acts=[]
    for a in (pres.get(uid) or {}).get("activities") or []:
      if a.get("name"):acts.append({"name":a["name"],"type":a.get("type"),"kind":_ACTIVITY_KIND.get(a.get("type"),"application")})
    for name in games.get(uid) or []:
      if name not in [a["name"] for a in acts]:acts.append({"name":name,"type":0,"kind":"game"})
    if not acts and uid not in voice:continue
    mem=members.get(uid) or {}
    users.append({"user_id":uid,"name":mem.get("nick") or mem.get("global_name") or mem.get("username"),
      "in_voice":uid in voice,"voice_channel_id":(voice.get(uid) or {}).get("channel_id") if isinstance(voice.get(uid),dict) else None,
      "status":(pres.get(uid) or {}).get("status"),"running":acts,
      "games":[a["name"] for a in acts if a["kind"] in ("game","competing")]})
  return {"users":users,"source":"presence_activity+vc_games",
    "boundary":{"screen_share_viewing":"not_implemented","voice_join_listen":"not_implemented","voice_output":"not_implemented"}}

_TASK_HINTS=("vc","ボイス","ゲーム","画面共有","プレイ","遊んで","配信","作業中")
def running_tasks_relevant(snapshot,author_id=None,texts=()):
  """文章生成packet用: 関連時だけ現在実行タスクを返す（無関係packet肥大防止）。"""
  blob=" ".join(str(t or "") for t in texts).lower()
  out=[]
  for u in running_tasks(snapshot)["users"]:
    names=[a["name"] for a in u["running"]]
    if not names:continue
    mine=author_id and str(author_id)==u["user_id"]
    if mine and (u["in_voice"] or any(h in blob for h in _TASK_HINTS)) \
        or any(n.lower() in blob for n in names):
      out.append({"name":u["name"],"in_voice":u["in_voice"],
        "running":[{"name":a["name"],"kind":a["kind"]} for a in u["running"][:3]]})
    if len(out)>=3:break
  return {"users":out,"source":"presence_activity+vc_games",
    "rule":"現在実行中のゲーム/ソフトとして自然に反映してよい。画面共有閲覧・VC聴取は未実装なので見聞きしたとは言わない"} if out else None
