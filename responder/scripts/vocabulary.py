#!/usr/bin/env python3
import copy
import fcntl
import hashlib
import json
import os
import random
import re
import tempfile
import time
from collections import Counter as _Counter
from datetime import datetime, timedelta, timezone
LIB_REL = os.path.join("responder", "permanent", "vocabulary.md")
LIB_DIR_REL = os.path.join("responder", "permanent", "vocabulary")
LIB_INDEX_REL = os.path.join(LIB_DIR_REL, "index.json")
USAGE_REL = os.path.join("responder", "state", "vocabulary_usage.json")
RECENT_LIMIT = 200
PERIODIC_NOTE_CATEGORY = "ノート定期-まとめ文"
PERIODIC_NOTE_PERIODS = {"daily": "今日", "halfday": "半日"}
PIN_REACTION_CATEGORY = "ピン留め反応"
VC_GREETING_CATEGORIES = {
  "join": "VC挨拶-参加",
  "return": "VC挨拶-おかえり",
  "farewell": "VC挨拶-またね",
}
SOURCE_KINDS = ("mechanical", "llm")
# 機械生成category接頭辞: LLM生成文と偏り判定を分ける
MECHANICAL_CATEGORY_PREFIXES = (
  "VC挨拶", "時報", PERIODIC_NOTE_CATEGORY, PIN_REACTION_CATEGORY)
def infer_source_kind(category="", expression=""):
  mech = (str(category or "").startswith(MECHANICAL_CATEGORY_PREFIXES)
          or "{name}" in str(expression or ""))
  return "mechanical" if mech else "llm"
def classify_usage(row):
  """明示source_kind優先、旧記録は推定。"""
  row = row if isinstance(row, dict) else {}
  kind = row.get("source_kind")
  return kind if kind in SOURCE_KINDS else infer_source_kind(
      row.get("category"), row.get("expression"))
def _check_kind(kind):
  if kind is not None and kind not in SOURCE_KINDS:
    raise ValueError("source_kind must be mechanical|llm")
_MECHANICAL_TEXT_RE = re.compile(
  r"いらっしゃい！るるだよ|ゆっくりしてってね|来てくれたんだね！"
  r"|うれしいな$|おしゃべりしよ$|が来た！$|おかえり|またね"
  r"|^ねえねえ[^、！]{1,30}！$|^今は\d{1,2}:\d{2}、")
def is_mechanical_text(text):
  return bool(_MECHANICAL_TEXT_RE.search(str(text or "").strip()))
PHRASE_PATTERNS = [
  ("接続", "だけど", 0.08), ("接続", "んだけど", 0.06), ("接続", "浮かんだんだけど", 0.004),
  ("接続", "思ったんだけど", 0.004), ("接続", "思ってたんだけど", 0.004),
  ("冒頭", "るるは", 0.08), ("冒頭", "僕は", 0.07), ("冒頭", "遅れて", 0.06), ("冒頭", "昔の日記", 0.04),
  ("冒頭", "反応ありがとう", 0.02), ("文末", "よね", 0.15), ("文末", "だよね", 0.06),
  ("文末", "んだよね", 0.04), ("文末", "気がする", 0.02), ("文末", "感じがする", 0.015), ("文末", "かも", 0.04),
  ("文末", "かな", 0.03), ("固定句", "ちょっと", 0.10), ("固定句", "なんか", 0.05), ("固定句", "〜", 0.30), ("固定句", "…", 0.07),
  ("断言", "だった。", 0.02), ("断言", "した。", 0.03), ("断言", "思った。", 0.01),
  ("断言", "見えた。", 0.01), ("断言", "なった。", 0.02),
  ("機械知性", "逆に考えると", 0.004), ("機械知性", "視点をずらすと", 0.004),
  ("機械知性", "視点を変えると", 0.004), ("機械知性", "別の角度で見ると", 0.004),
  ("機械知性", "思い返してみると", 0.01), ("機械知性", "要するに", 0.004),
]
PHRASE_ALTERNATIVES = {
  "接続": ["ねえねえ、", "あのね、", "ふと思ったんだけどね、",
      "きらっと浮かんで", "ぽんって思い出して"],
  "断言": ["〜かもね", "〜な気がするよ", "〜みたい", "〜だといいな"],
  "機械知性": ["ねえねえ、", "あのね、", "ふわっと浮かんで", "るるね、思ったの"], "冒頭": ["主語を置かずに始める", "話題から入る",
      "反応の言葉から入る"], "文末": ["〜だと思う", "〜な気がしてる", "〜かもしれない",
      "〜って見える", "〜に寄ってる"], "固定句": ["少し", "わりと", "静かに", "そっと", "やや"],
}

# 単語カテゴリ診断コンポーネント（ライブラリ診断モジュール配下）:
# るる全発言をチャネル別ではなく単語ベース（断定・疑問等）で分類し、
# 対応する語彙カテゴリの不足・偏りを検知する。
# 単語カテゴリ補完コンポーネント（ライブラリデバッガーモジュール配下）は
# review_packetの不足対象へLLM追加・るる発言採用候補を渡し、
# apply_reviewが必須単語カテゴリを新規作成して補完する。
WORD_CATEGORIES = {
  "断定": (r"だよ。|だね。|だった。|した。|なった。|である|だと思う。", "語尾-断定回避"),
  "疑問": (r"かな[？?]|かしら|どう思う|何だろう|なんで|どうして|\?", "疑問"),
  "推量・ぼかし": (r"かも|気がする|感じがする|みたい|かもしれない|っぽい", "弱め・ぼかし"),
  "感嘆": (r"わあ|すごい|やった|びっくり|うれしい|楽しい", "感嘆・驚き"),
  "共感": (r"わかる|そうだよね|だよね|うんうん|寄り添", "共感・寄り添い"),
  "挨拶": (r"おはよう|こんにちは|こんばんは|やっほ|おやすみ|ただいま", "挨拶"),
  "接続": (r"だけど|でもね|それで|だから|ところで|あのね", "接続-転換"),
  "締め": (r"またね|おやすみ|じゃあね|バイバイ|ゆっくりして", "締め・余韻"),
  "天気": (r"晴れ|曇り|雨|雪|空模様|気温|湿度|降水|風が|暑い|寒い|涼しい|暖かい", "天気-空模様"),
  "時報": (r"今は\d{1,2}:\d{2}|朝だよ|昼だよ|夜だよ|深夜だよ|夕方だよ", "時報-時間感覚"),
}
WORD_CATEGORY_MIN = 12
# 全発言収集対象: 報告系（debug/error/management）は発言でなく報告のため除外
OWN_TEXT_NEWS_DIRS = ("note", "fortune", "weather", "avatar", "event",
  "event_schedule", "new", "official", "sale", "society", "status",
  "tech", "trend", "world")
# snapshot内の他bot/報告webhook（Carl-bot・VRM/VLU/VLR等）を
# るる発言へ混ぜない。るる名義かR/Muse製news/note/fortune/weather
# webhookだけを自発言とする（報告系は除外）。
_REPORT_WEBHOOK_PREFIXES = ("VRM", "VLU", "VLR")
def _is_own_webhook(author_name):
  name = str(author_name or "")
  if name.startswith(("るる", "あ〜るのぶんしん")):
    return True
  return ("by R/Muse" in name
      and not name.startswith(_REPORT_WEBHOOK_PREFIXES))
# 全投稿経路・用途→必須語彙カテゴリ（単語カテゴリ不足検知の照合表）。
# 経路名はroute_observationの経路＋fortune/dengon/news。channel_idは
# 出所記録であり分類軸ではない（分類は単語ベース）。
_GENERAL_REPLY_CATS = ("導入-話題拾い", "共感・寄り添い", "疑問",
  "締め・余韻", "弱め・ぼかし")
ROUTE_VOCAB_REQUIREMENTS = {
  "most_recent": ("最直近返信", _GENERAL_REPLY_CATS),
  "recent_primary": ("直近返信プライマリ", _GENERAL_REPLY_CATS),
  "recent_fallback": ("直近返信フォールバック", _GENERAL_REPLY_CATS),
  "periodic": ("定期返信", _GENERAL_REPLY_CATS),
  "longterm": ("長期返信", _GENERAL_REPLY_CATS),
  "response": ("応答返信", _GENERAL_REPLY_CATS),
  "vc_greeting": ("VC挨拶", ("VC挨拶-参加", "VC挨拶-おかえり",
      "VC挨拶-またね", "VC挨拶-誘い")),
  "pin": ("ピン留め反応", (PIN_REACTION_CATEGORY,)),
  "note": ("ノート", (PERIODIC_NOTE_CATEGORY, "ノート定期-振り返り接続",
      "ノート不定期-導入", "ノート不定期-場面")),
  "greeting": ("時報挨拶", ("時報-告知", "時報-時間感覚", "挨拶")),
  "weather": ("天気", ("天気-空模様",)),
  "fortune": ("占い・宣言", ("挨拶", "時報-告知", "締め・余韻")),
  "dengon": ("伝言", ("伝言受付", "伝言配送")),
  "news": ("ニュース紹介", ("ニュース-紹介", "導入-話題拾い")),
}
def category_coverage_diagnosis(repo, lib=None):
  """経路・用途×必須カテゴリを機械照合し不足findingを返す。"""
  lib = load_library(repo) if lib is None else lib
  shortages = []
  for route, (purpose, cats) in ROUTE_VOCAB_REQUIREMENTS.items():
    for cat in cats:
      count = len(lib.get(cat) or [])
      if count < WORD_CATEGORY_MIN:
        shortages.append({"route": route, "purpose": purpose,
            "library_category": cat, "library_count": count,
            "minimum": WORD_CATEGORY_MIN, "missing": cat not in lib})
  findings = []
  if shortages:
    detail = {"shortages": shortages,
        "routes_checked": len(ROUTE_VOCAB_REQUIREMENTS),
        "route": "自走ライブラリ診断→エラー→"
            "自走ライブラリデバッガー／直接転送 詳細→詳細"}
    detail["transfers"] = [
      {"component": "エラー・プッシュ・コンポーネント",
       "target": "エラーモジュール-エラー・レシーブ・コンポーネント",
       "detail": copy.deepcopy(detail)},
      {"component": "自走ライブラリデバッガー・プッシュ・コンポーネント",
       "target": "自走ライブラリデバッガーモジュール",
       "detail": copy.deepcopy(detail)}]
    findings.append({"kind": "vocabulary_category_shortage",
        "key": "vocabulary-category-shortage:routes",
        "title": "語彙カテゴリ不足（経路・用途照合）",
        "detail": detail})
  return {"routes_checked": len(ROUTE_VOCAB_REQUIREMENTS),
      "shortages": shortages, "findings": findings}
def word_category_diagnosis(repo, texts=None):
  """単語カテゴリ診断: 全発言の単語分類と語彙カテゴリ不足を返す。"""
  rows = texts if texts is not None else collect_own_texts(repo)
  lib = load_library(repo)
  total = len(rows)
  categories, shortages = {}, []
  for name, (pattern, lib_cat) in WORD_CATEGORIES.items():
    rx = re.compile(pattern)
    hits = [r for r in rows if rx.search(r["text"])]
    lib_count = len(lib.get(lib_cat) or [])
    # るる発言採用候補: 短い文だけを候補化（長文・数値列は除外）
    adopted = []
    for row in reversed(hits):
      for sent in re.split(r"[。！？!?\n]", row["text"]):
        sent = sent.strip(" ・○●■□-")
        if 3 <= len(sent) <= 30 and rx.search(sent) \
            and not _PRIVATE_RE.search(sent) \
            and not re.search(r"\d|%|℃|理由|ためです|■|●|○", sent) \
            and sent not in (lib.get(lib_cat) or []) \
            and sent not in adopted:
          adopted.append(sent)
        if len(adopted) >= 5:
          break
      if len(adopted) >= 5:
        break
    entry = {"texts": len(hits),
        "rate": round(len(hits) / total, 4) if total else 0.0,
        "library_category": lib_cat, "library_count": lib_count,
        "adoption_candidates": adopted}
    categories[name] = entry
    if lib_count < WORD_CATEGORY_MIN:
      shortages.append({"word_category": name,
          "library_category": lib_cat, "library_count": lib_count,
          "texts": len(hits), "adoption_candidates": adopted})
  return {"total_texts": total,
      "by_source": dict(_Counter(r["source"] for r in rows)),
      "categories": categories, "shortages": shortages}

def _word_diag_cached(repo):
  signature = _audit_signature(repo)
  cache = _audit_cache_path(repo).replace(
      "ruru-phrase-audit-", "ruru-word-diag-")
  try:
    with open(cache, encoding="utf-8") as fh:
      cached = json.load(fh)
    if cached.get("signature") == [list(x) for x in signature]:
      return cached["diagnosis"]
  except (OSError, ValueError, KeyError, TypeError):
    pass
  diag = word_category_diagnosis(repo)
  try:
    tmp = cache + ".tmp-" + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
      json.dump({"signature": signature, "diagnosis": diag}, fh,
          ensure_ascii=False)
    os.replace(tmp, cache)
  except OSError:
    pass
  return diag

def _clean_own_text(text):
  text = str(text or "").strip()
  if not text or "対象:" in text[:40]:
    return ""
  if text.startswith(("リプライ元:", "やり取り:")):
    return ""
  text = re.sub(r"\n対象:.*$", "", text, flags=re.S)
  text = re.sub(r"\n対象:.*$", "", text, flags=re.S)
  text = re.sub(r"https?://\S+|<@!?\d+>", "", text).strip()
  return text if len(text) >= 3 else ""
def _stamp_utc(stamp):
  """posted/snapshotはISO(UTC)、noteファイル名はJST。混在ソートで
  直近windowが9時間ずれるため、UTCの14桁へ機械正規化する。"""
  raw = str(stamp or "")
  try:
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
      parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S")
  except ValueError:
    pass
  digits = re.sub(r"\D", "", raw)[:14].ljust(14, "0")
  try:
    jst = datetime.strptime(digits, "%Y%m%d%H%M%S")
    return (jst - timedelta(hours=9)).strftime("%Y%m%d%H%M%S")
  except ValueError:
    return digits
def collect_own_texts(repo, snapshot_limit=None):
  items = {}
  def add(stamp, text, source):
    text = _clean_own_text(text)
    if not text:
      return
    key = hashlib.md5(text.encode()).hexdigest()
    items.setdefault(key, {"at": _stamp_utc(stamp), "text": text, "source": source,
      "source_kind": "mechanical" if is_mechanical_text(text) else "llm"})
  posted = os.path.join(repo, "responder", "posted")
  if os.path.isdir(posted):
    for name in sorted(os.listdir(posted)):
      if not name.endswith(".json"):
        continue
      try:
        with open(os.path.join(posted, name), encoding="utf-8") as fh:
          data = json.load(fh)
      except (OSError, ValueError):
        continue
      add(data.get("created_at"), data.get("content"), "posted")
  for sub in OWN_TEXT_NEWS_DIRS:
    folder = os.path.join(repo, "news", sub)
    if not os.path.isdir(folder):
      continue
    for name in sorted(os.listdir(folder)):
      if not name.endswith(".md"):
        continue
      try:
        with open(os.path.join(folder, name), encoding="utf-8") as fh:
          lines = fh.read().splitlines()
      except OSError:
        continue
      body = [line for line in lines if line.strip()
          and not re.match(r"^\d{4}年", line)
          and not line.startswith(("#", "タグ", "送信元", "タイトル", "日時"))]
      add(name, "\n".join(body), "news-" + sub)
  inbox = os.path.join(repo, "responder", "inbox")
  if os.path.isdir(inbox):
    names = sorted(n for n in os.listdir(inbox)
           if n.startswith("snapshot-")
           and n.endswith(".json"))
    if snapshot_limit:
      names = names[-snapshot_limit:]
    for name in names:
      try:
        with open(os.path.join(inbox, name), encoding="utf-8") as fh:
          data = json.load(fh)
      except (OSError, ValueError):
        continue
      bot = str(data.get("bot_application_id") or "")
      for msg in data.get("messages") or []:
        if (bot and str(msg.get("author_id")) == bot) or \
            (msg.get("webhook_id")
             and _is_own_webhook(msg.get("author_name"))):
          add(msg.get("timestamp"), msg.get("content"), "snapshot")
  return sorted(items.values(), key=lambda x: x["at"])
def _suppress_phrases(exceeded, limit=8):
  ranked = sorted(
    exceeded,
    key=lambda p: (p["recent_rate"],
           p["recent_rate"] / p["threshold"]),
    reverse=True)
  return [p["phrase"] for p in ranked[:limit]]
def _phrase_hit(kind, phrase, text):
  text=str(text or "").strip()
  if kind=="冒頭":
    return text.lstrip("「『（(【・…〜!！?？、。 ").startswith(phrase)
  if kind=="文末":
    return any(s.strip().rstrip("。！？!?…〜」』）)】").endswith(phrase)
               for s in re.split(r"[。！？!?\n]", text) if s.strip())
  return phrase in text
def _audit_signature(repo):
  # 全走査(約1.3秒)をpacket/enqueue毎に繰り返さない機械キャッシュ鍵。
  code = os.stat(__file__)
  parts = [("vocabulary.py", code.st_size, code.st_mtime_ns)]
  try:
    idx = os.stat(os.path.join(repo, LIB_INDEX_REL))
    parts.append(("vocab-index", idx.st_size, idx.st_mtime_ns))
  except OSError:
    pass
  for rel, suffix in [("responder/posted", ".json"),
      ("responder/inbox", ".json")] + [
      ("news/" + d, ".md") for d in OWN_TEXT_NEWS_DIRS]:
    folder = os.path.join(repo, rel)
    count = size = newest = 0
    try:
      entries = [e for e in os.scandir(folder)
          if e.name.endswith(suffix)]
    except OSError:
      entries = []
    for entry in entries:
      try:
        stat = entry.stat()
      except OSError:
        continue
      count += 1
      size += stat.st_size
      newest = max(newest, stat.st_mtime_ns)
    parts.append((rel, count, size, newest))
  return parts
def _audit_cache_path(repo):
  key = hashlib.sha256(
      os.path.abspath(repo).encode()).hexdigest()[:16]
  return os.path.join(tempfile.gettempdir(),
      "ruru-phrase-audit-" + key + ".json")
def phrase_bias_audit(repo, texts=None):
  if texts is None:
    # signatureはsnapshot到着毎に変わり全走査(実測40秒)がenqueue毎に
    # 再発したため、600秒TTL+再計算lockで1プロセスだけ再計算する。
    cache = _audit_cache_path(repo)
    cached = None
    try:
      with open(cache, encoding="utf-8") as fh:
        cached = json.load(fh)
      if time.time() - float(cached.get("cached_at") or 0) < 600:
        return cached["audit"]
    except (OSError, ValueError, KeyError, TypeError):
      cached = None
    lock_fh = open(cache + ".lock", "a+", encoding="utf-8")
    try:
      try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        if cached is not None:
          return cached["audit"]
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        with open(cache, encoding="utf-8") as fh:
          return json.load(fh)["audit"]
      audit = phrase_bias_audit(repo, collect_own_texts(repo))
      try:
        tmp = cache + ".tmp-" + str(os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
          json.dump({"cached_at": time.time(), "audit": audit}, fh,
              ensure_ascii=False)
        os.replace(tmp, cache)
      except OSError:
        pass
      return audit
    finally:
      lock_fh.close()
  all_rows = texts
  # 機械VC挨拶/時報は定型が仕様であり、LLM定型句偏りに混ぜない。
  rows = [r for r in all_rows
      if r.get("source_kind", "llm") == "llm"]
  mechanical_texts = len(all_rows) - len(rows)
  total = len(rows)
  recent = rows[-80:]
  patterns = []
  for kind, phrase, threshold in PHRASE_PATTERNS:
    count = sum(_phrase_hit(kind, phrase, row["text"]) for row in rows)
    recent_count = sum(_phrase_hit(kind, phrase, row["text"])
             for row in recent)
    rate = count / total if total else 0.0
    recent_rate = (recent_count / len(recent)
           if recent else 0.0)
    exceeded = recent_count >= 3 and recent_rate >= threshold
    # 次の1件で閾値を超える段階で予防suppressし、到達後是正の往復を止める。
    prevent = (recent_count + 1 >= 3 and recent
               and (recent_count + 1) / len(recent) >= threshold)
    patterns.append({
      "kind": kind, "phrase": phrase, "count": count,
      "rate": round(rate, 4),
      "recent_count": recent_count,
      "recent_rate": round(recent_rate, 4),
      "threshold": threshold, "exceeded": exceeded,
      "prevent": prevent})
  exceeded = [p for p in patterns if p["exceeded"]]
  guarded = [p for p in patterns if p["exceeded"] or p["prevent"]]
  recent_phrases = []
  for row in reversed(rows[-20:]):
    for pattern in patterns:
      phrase = pattern["phrase"]
      if _phrase_hit(pattern["kind"], phrase, row["text"]) and \
          phrase not in recent_phrases:
        recent_phrases.append(phrase)
  alternatives = []
  for pattern in guarded:
    for alt in PHRASE_ALTERNATIVES.get(pattern["kind"], []):
      if alt not in alternatives:
        alternatives.append(alt)
  findings = []
  if exceeded:
    findings.append({
      "kind": "phrase_bias",
      "key": "phrase-bias:ruru-own-texts",
      "title": "るる発言の定型句偏り是正",
      "detail": {
        "total_texts": total,
        "recent_window": len(recent),
        "exceeded": exceeded,
        "recent_phrases": recent_phrases[:12],
        "suppress": _suppress_phrases(guarded),
        "alternatives": alternatives[:8],
        "route": "自走ライブラリ診断→エラー→"
            "自走ライブラリデバッガー／直接転送 "
            "詳細→詳細",
      }})
    detail = findings[0]["detail"]
    detail["transfers"] = [
      {"component": "エラー・プッシュ・コンポーネント",
      "target": "エラーモジュール-"
           "エラー・レシーブ・コンポーネント",
      "detail": copy.deepcopy(detail)},
      {"component": "自走ライブラリデバッガー・"
             "プッシュ・コンポーネント",
      "target": "自走ライブラリデバッガーモジュール",
      "detail": copy.deepcopy(detail)},
    ]
  return {
    "total_texts": total,
    "mechanical_texts_excluded": mechanical_texts,
    "by_source": dict(_Counter(r["source"] for r in rows)),
    "recent_window": len(recent),
    "patterns": patterns,
    "exceeded": exceeded,
    "recent_phrases": recent_phrases[:12],
    "suppress": _suppress_phrases(guarded),
    "alternatives": alternatives[:8],
    "findings": findings,
  }
def _overused(repo, minimum):
  counts = _Counter(u.get("expression") for u in _load_usage(repo)
      if u.get("expression") and classify_usage(u) == "llm")
  return [e for e, n in counts.most_common() if n >= minimum]
def suppressed_hits(repo, text):
  """閾値超過定型句・過剰使用表現を候補文が使っていたら機械検出。"""
  if not text or is_mechanical_text(text):
    return []
  hits = [p["phrase"] for p in phrase_bias_audit(repo)["patterns"]
      if (p["exceeded"] or p.get("prevent"))
      and _phrase_hit(p["kind"], p["phrase"], text)]
  return hits + [e for e in _overused(repo, 10)
      if e.lstrip("~〜") in text and e not in hits]
def style_guard(repo):
  audit = phrase_bias_audit(repo)
  # 代替候補自体が過剰使用なら偏りを移すだけなので機械除外し、
  # 過剰使用表現はavoidへ回す（LLM入力は増やさない）。
  overused = _overused(repo, 5)
  alternatives = [a for a in audit["alternatives"]
      if a not in overused]
  avoid = list(dict.fromkeys(
      audit["recent_phrases"][:4] + overused[:2]))
  return {
    "avoid_recent": avoid[:6],
    "suppress": audit["suppress"][:8],
    "alternatives": alternatives[:6],
    "rule": "断言・機械的知性感を抑え純粋・可愛い・情緒的に。suppressは使わず代替で言い換える",
  }
def _category_file(category):
  # 人間が見つけられるカテゴリ名ファイル。区切り文字だけ置換。
  name = re.sub(r'[\\/:*?"<>|\s]+', '-', str(category)).strip('-')
  return (name or hashlib.sha256(
      category.encode()).hexdigest()[:12]) + ".md"
def _parse_library(lines):
  cats, current = {}, None
  for line in lines:
    line = line.rstrip("\n")
    if line.startswith("### "):
      current = line[4:].strip(); cats.setdefault(current, [])
    elif current and line.startswith("- "):
      expr = line[2:].strip()
      if expr: cats[current].append(expr)
  return {k: v for k, v in cats.items() if v}
def _load_index(repo):
  try:
    with open(os.path.join(repo, LIB_INDEX_REL), encoding="utf-8") as fh:
      data = json.load(fh)
    return data if isinstance(data.get("categories"), dict) else None
  except (OSError, ValueError, AttributeError):
    return None
def load_library(repo, categories=None):
  """索引があれば指定カテゴリの小ファイルだけ読む。旧単一ファイル互換。"""
  index = _load_index(repo)
  if index is None:
    with open(os.path.join(repo, LIB_REL), encoding="utf-8") as fh:
      lib = _parse_library(fh)
    return ({c: lib[c] for c in categories if c in lib}
            if categories else lib)
  known = index["categories"]
  targets = list(categories) if categories else list(known)
  lib = {}
  for cat in targets:
    meta = known.get(cat)
    if not meta: continue
    path = os.path.join(repo, LIB_DIR_REL, meta["file"])
    with open(path, encoding="utf-8") as fh:
      lib.update(_parse_library(fh))
  return {c: lib[c] for c in targets if lib.get(c)}
def library_counts(repo):
  index = _load_index(repo)
  if index:
    return {c: int(m.get("count") or 0)
            for c, m in index["categories"].items()}
  return {c: len(v) for c, v in load_library(repo).items()}
def _load_usage(repo):
  path = os.path.join(repo, USAGE_REL)
  if not os.path.exists(path):
    return []
  try:
    with open(path, encoding="utf-8") as fh:
      raw = fh.read()
    try:
      data = json.loads(raw)
    except ValueError:
      # 旧・並行書き込み破損（先頭[]＋空行＋配列本体）を救済し、
      # 次回recordのatomic書き込みで正規化する。
      body = raw.replace("\x00", "")
      start = body.find("\n {")
      data = json.loads("[" + body[start + 1:]) if start >= 0 else []
    return data if isinstance(data, list) else []
  except (ValueError, OSError):
    return []
def mechanical_pick(repo, category, seed=None, recent_n=4):
  """機械挨拶用: 直近同カテゴリを避け使用頻度逆重みで1件抽出。"""
  pool = load_library(repo, [category]).get(category) or []
  if not pool:
    raise ValueError("unknown vocabulary category: " + category)
  usage = [u for u in _load_usage(repo)
      if u.get("category") == category
      and classify_usage(u) == "mechanical"]
  recent = []
  for row in reversed(usage):
    expr = row.get("expression")
    if expr in pool and expr not in recent:
      recent.append(expr)
    if len(recent) >= recent_n:
      break
  candidates = [e for e in pool if e not in recent] or pool
  freq = _Counter(u.get("expression") for u in usage)
  weights = [1.0 / (1.0 + freq.get(e, 0)) for e in candidates]
  return random.Random(seed).choices(
      candidates, weights=weights, k=1)[0]
def sample(repo, categories=None, per_category=5, seed=None,
     recent_limit=RECENT_LIMIT, source_kind=None):
  counts = library_counts(repo)
  lib = load_library(repo, categories)
  if categories:
    unknown = [c for c in categories if c not in counts]
    if unknown:
      raise ValueError(
        "unknown vocabulary categories: "
        + ", ".join(unknown)
        + " (available: " + ", ".join(sorted(counts)) + ")")
    targets = list(categories)
  else:
    targets = sorted(counts); lib = load_library(repo, targets)
  if source_kind is None:
    source_kind = ("mechanical" if targets and all(
      infer_source_kind(c) == "mechanical" for c in targets)
      else "llm")
  _check_kind(source_kind)
  # 偏り・直近除外は同source_kind内のみ
  usage = [u for u in _load_usage(repo)
       if classify_usage(u) == source_kind]
  recent = [u.get("expression") for u in usage[-recent_limit:]]
  recent_set = set(recent)
  freq = _Counter(u.get("expression") for u in usage
       if u.get("expression"))
  rng = random.Random(seed)
  guard = style_guard(repo)
  suppress = guard["suppress"]
  picked = {}
  for cat in targets:
    pool = [e for e in lib[cat] if e not in recent_set
            and not any(p in e for p in suppress)]
    if len(pool) < per_category:
      for expr in recent + lib[cat]:
        if expr in lib[cat] and expr not in pool and not any(
            p in expr for p in suppress):
          pool.append(expr)
        if len(pool) >= per_category:
          break
    chosen = []
    rest = list(pool)
    while rest and len(chosen) < per_category:
      weights = [
        (1.0 / (1.0 + freq.get(e, 0)))
        * (0.05 if any(p in e for p in
         ("逆に考えると", "視点を", "別の角度", "要するに"))
         or e.endswith("た。") else 1.0)
        for e in rest]
      pick = rng.choices(rest, weights=weights, k=1)[0]
      chosen.append(pick)
      rest.remove(pick)
    picked[cat] = chosen
  return {
    "categories": picked,
    "library_size": sum(counts.values()),
    "category_count": len(counts),
    "recent_excluded": len(recent_set),
    "source_kind": source_kind,
    "style_guard": guard,
  }
def periodic_note_opening(repo, mode, sampled=None, seed=None):
  period = PERIODIC_NOTE_PERIODS.get(mode)
  if not period:
    return None
  templates = ((sampled or {}).get("categories") or {}).get(
    PERIODIC_NOTE_CATEGORY) or []
  if not templates:
    templates = sample(
      repo, categories=[PERIODIC_NOTE_CATEGORY],
      per_category=1, seed=seed)["categories"][
        PERIODIC_NOTE_CATEGORY]
  template = templates[0]
  avoid = []
  for usage in reversed(_load_usage(repo)):
    if usage.get("category") != PERIODIC_NOTE_CATEGORY:
      continue
    if classify_usage(usage) != "mechanical":
      continue
    opening = str(usage.get("expression") or "").replace(
      "{period}", period)
    if opening and opening not in avoid:
      avoid.append(opening)
    if len(avoid) >= 4:
      break
  return {
    "category": PERIODIC_NOTE_CATEGORY,
    "template": template,
    "opening": template.replace("{period}", period),
    "avoid_recent": avoid,
  }
def periodic_note_template(repo, mode, opening):
  period = PERIODIC_NOTE_PERIODS.get(mode)
  if not period or not opening:
    return None
  for template in load_library(repo, [PERIODIC_NOTE_CATEGORY]).get(
      PERIODIC_NOTE_CATEGORY, []):
    if template.replace("{period}", period) == opening:
      return template
  return None
def record(repo, expressions, category="", now=None,
     channel_id=None, source_kind=None):
  """使用記録。kind/category/channel必須(categoryは一意推定可、無ければ例外)。"""
  channel_id = str(channel_id or "").strip()
  if channel_id in ("", "unknown"):
    raise ValueError("channel_id is required")
  _check_kind(source_kind)
  if isinstance(expressions, (str, dict)):
    expressions = [expressions]
  def norm(item):
    d = item if isinstance(item, dict) else {}
    raw = d.get("expression") if isinstance(item, dict) else item
    return [str(raw or "").strip(),
            str(d.get("category") or category or "").strip(),
            d.get("source_kind") or source_kind]
  items = [x for x in map(norm, expressions or []) if x[0]]
  if not items:
    raise ValueError("expressions must not be empty")
  inferred = {}
  if any(not cat for _e, cat, _k in items):
    try:
      for cat_name, exprs in load_library(repo).items():
        for expr in exprs:
          inferred.setdefault(expr, []).append(cat_name)
    except OSError:
      inferred = {}
  rows = []; unresolved = []
  for expr, cat, kind in items:
    if not cat:
      cats = inferred.get(expr) or []
      if len(cats) != 1:
        # 部分一致で一意なら推定（活用形・付加語尾の吸収）
        cats = sorted({c for e, cs in inferred.items()
                       if e and (e in expr or expr in e) for c in cs})
      if len(cats) == 1:
        cat = cats[0]
      else:
        # 1件の未解決で全件記録を落とさない。未解決は返却し
        # 候補審査へ回す（vocab_error再発防止）。
        unresolved.append(expr); continue
    _check_kind(kind)
    rows.append({"expression": expr, "category": cat,
           "channel_id": channel_id,
           "source_kind": kind or infer_source_kind(cat, expr)})
  stamp = now or datetime.now(timezone.utc).isoformat()
  path = os.path.join(repo, USAGE_REL)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  # 並行laneのrecordが同一fileを切り詰め合って破損させたため、
  # lock内で再読込し、tmp→replaceのatomic書き込みに統一する。
  with open(path + ".lock", "a+", encoding="utf-8") as lock_fh:
    fcntl.flock(lock_fh, fcntl.LOCK_EX)
    usage = _load_usage(repo)
    for row in rows:
      usage.append({**row, "at": stamp})
    usage = usage[-1000:]
    tmp = path + ".tmp-" + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
      json.dump(usage, fh, ensure_ascii=False, indent=1)
      fh.write("\n")
    os.replace(tmp, path)
  return {"recorded": [r["expression"] for r in rows],
      "unresolved": unresolved,
      "records": rows,
      "usage_total": len(usage),
      "publish_paths": [USAGE_REL.replace(os.sep, "/")]}
REVIEW_STATE_REL = os.path.join("responder", "state",
                "vocabulary_review.json")
MAX_CHANGES_PER_REVIEW = 20
MAX_REMOVALS_PER_REVIEW = 5
EXPR_MIN_LEN = 2
EXPR_MAX_LEN = 30
OVERUSE_COUNT = 5
RECENT_CONCENTRATION = 2
CANDIDATE_REVIEW_THRESHOLD = 1
REVIEW_COOLDOWN_SECONDS = 3 * 3600
_BROKEN_RE = re.compile(
  "[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|Ã.|â€|ã€|ï¼")
_PRIVATE_RE = re.compile(
  r"https?://|www\.|[\w.+-]+@[\w-]+\.[\w.]+|@\w{2,}"
  r"|\d{4,}|0\d{1,4}-\d{1,4}-\d{3,4}")
_FIRST_PERSON_DRIFT = ("私は", "私が", "俺は", "俺が",
           "あたしは", "あたしが", "わたしは")
def _normalize(expr):
  return re.sub(r"[\s　、。！？!?〜~・…]+", "", expr or "")
def _broken_reason(expr):
  if _BROKEN_RE.search(expr):
    return "文字化け・制御文字"
  if len(expr) < EXPR_MIN_LEN:
    return "短すぎる"
  if len(expr) > EXPR_MAX_LEN:
    return "長すぎる"
  return None
def _load_review_state(repo):
  path = os.path.join(repo, REVIEW_STATE_REL)
  try:
    with open(path, encoding="utf-8") as fh:
      data = json.load(fh)
    return data if isinstance(data, dict) else {}
  except (ValueError, OSError):
    return {}
def _parse_now(now):
  if isinstance(now, datetime):
    return now if now.tzinfo else now.replace(
      tzinfo=timezone.utc)
  if now:
    try:
      parsed = datetime.fromisoformat(
        str(now).replace("Z", "+00:00"))
      return parsed if parsed.tzinfo else parsed.replace(
        tzinfo=timezone.utc)
    except ValueError:
      pass
  return datetime.now(timezone.utc)
def audit(repo, now=None):
  lib = load_library(repo)
  usage = _load_usage(repo)
  counts = {cat: len(exprs) for cat, exprs in lib.items()}
  total = sum(counts.values())
  thin = [c for c, n in counts.items() if n < 12]
  locations = {}
  for cat, exprs in lib.items():
    for expr in exprs:
      locations.setdefault(expr, []).append(cat)
  duplicates = [{"expression": e, "categories": cats}
         for e, cats in sorted(locations.items())
         if len(cats) > 1]
  broken = [{"category": cat, "expression": expr,
       "reason": _broken_reason(expr)}
       for cat, exprs in lib.items() for expr in exprs
       if _broken_reason(expr)]
  # 偏りはkind別。既存キーはllm側、機械側は別キー
  usage_by_kind = {kind: [u for u in usage
               if classify_usage(u) == kind]
           for kind in SOURCE_KINDS}
  def counts_of(rows):
    return _Counter(u.get("expression") for u in rows
            if u.get("expression"))
  usage_counts = counts_of(usage_by_kind["llm"])
  mechanical_counts = counts_of(usage_by_kind["mechanical"])
  lib_set = set(locations)
  used_in_lib = {e: n for e, n in usage_counts.items()
         if e in lib_set}
  def overused_of(counts, kind):
    return [{"expression": e, "count": n, "source_kind": kind}
            for e, n in counts.most_common() if n >= OVERUSE_COUNT]
  overused = overused_of(usage_counts, "llm")
  overused_mechanical = overused_of(mechanical_counts, "mechanical")
  def concentration(rows, kind):
    by_channel = {}
    for item in rows:
      if item.get("expression"):
        by_channel.setdefault(
          str(item.get("channel_id") or "unknown"),
          []).append(item)
    out = []
    for channel_id, chan_rows in sorted(by_channel.items()):
      recent = chan_rows[-50:]
      recent_counts = _Counter(u["expression"] for u in recent)
      out.extend(
        {"channel_id": channel_id, "expression": e,
        "count": n, "recent_total": len(recent),
        "source_kind": kind}
        for e, n in recent_counts.most_common()
        if n >= RECENT_CONCENTRATION)
    out.sort(key=lambda x: (-x["count"], x["channel_id"],
              x["expression"]))
    return out
  recent_concentration = concentration(
    usage_by_kind["llm"], "llm")
  recent_concentration_mechanical = concentration(
    usage_by_kind["mechanical"], "mechanical")
  unused_by_category = {
    cat: sum(1 for e in exprs if e not in usage_counts)
    for cat, exprs in lib.items()}
  rejected_candidates = (_load_review_state(repo).get(
    "rejected_candidates") or {})
  candidates = []
  for e, n in usage_counts.most_common():
    if e in lib_set or _normalize(e) in rejected_candidates:
      continue
    rows = [u for u in usage_by_kind["llm"]
        if u.get("expression") == e]
    candidates.append({
      "expression": e, "count": n,
      "channels": sorted({str(u.get("channel_id")
                  or "unknown") for u in rows}),
      "categories": sorted({u.get("category") for u in rows
                 if u.get("category")})})
    if len(candidates) >= 30:
      break
  def category_bias(category):
    recent = [
      u.get("expression") for u in usage
      if u.get("category") == category
      and u.get("expression")][-12:]
    kinds = sorted({classify_usage(u) for u in usage
            if u.get("category") == category})
    return [
      {"expression": e, "count": n,
      "recent_total": len(recent), "source_kinds": kinds}
      for e, n in _Counter(recent).most_common()
      if n >= 3 or (len(recent) >= 6
             and n / len(recent) >= 0.34)]
  periodic_bias = category_bias(PERIODIC_NOTE_CATEGORY)
  pin_bias = category_bias(PIN_REACTION_CATEGORY)
  vc_greeting_bias = {
    kind: category_bias(cat)
    for kind, cat in VC_GREETING_CATEGORIES.items()}
  def missing(key):
    return sum(1 for u in usage if not u.get(key))
  quality = {
    "records": len(usage),
    "missing_category": missing("category"),
    "unknown_category": sum(
      1 for u in usage
      if u.get("category") and u["category"] not in lib
      and u["category"] not in (
        "ノート独り言", "ノート定期まとめ", "VC挨拶", "時報")),
    "missing_expression": missing("expression"),
    "missing_timestamp": missing("at"),
    "missing_channel": missing("channel_id"),
    "missing_source_kind": sum(
      1 for u in usage if u.get("source_kind") not in SOURCE_KINDS),
    "by_source_kind": {kind: len(rows) for kind, rows
               in usage_by_kind.items()},
  }
  severe, soft = [], []
  if broken:
    severe.append("破損表現 {}件".format(len(broken)))
  if duplicates:
    severe.append("重複表現 {}件".format(len(duplicates)))
  if thin:
    soft.append("薄いカテゴリ: " + ",".join(thin))
  if len(candidates) >= CANDIDATE_REVIEW_THRESHOLD:
    soft.append("新規候補 {}件".format(len(candidates)))
  phrase_bias = phrase_bias_audit(repo)
  word_diag = _word_diag_cached(repo)
  coverage = category_coverage_diagnosis(repo, lib)
  if coverage["shortages"]:
    soft.append("経路・用途カテゴリ不足: " + ",".join(sorted({
      x["library_category"] for x in coverage["shortages"]})))
  if word_diag["shortages"]:
    soft.append("単語カテゴリ不足: " + ",".join(
      x["library_category"] for x in word_diag["shortages"]))
  if phrase_bias["exceeded"]:
    soft.append("発言定型句偏り {}件".format(
      len(phrase_bias["exceeded"])))
  if overused:
    soft.append("過剰使用 {}件".format(len(overused)))
  if recent_concentration:
    soft.append("直近集中 {}件".format(
      len(recent_concentration)))
  if periodic_bias:
    soft.append("定期まとめ言い回し偏り {}件".format(
      len(periodic_bias)))
  if pin_bias:
    soft.append("ピン留め反応言い回し偏り {}件".format(
      len(pin_bias)))
  for kind, bias in vc_greeting_bias.items():
    if bias:
      soft.append("VC挨拶{}言い回し偏り {}件".format(
        kind, len(bias)))
  if usage and quality["missing_category"] > len(usage) * 0.5:
    soft.append("使用記録のカテゴリ未記録が過半")
  state = _load_review_state(repo)
  last_review = state.get("last_review_at")
  review_needed = bool(severe or soft)
  signature = _review_signature({
    "phrase_bias": phrase_bias, "severe_reasons": severe,
    "thin_categories": thin, "overused": overused,
    "recent_concentration": recent_concentration,
    "new_candidates": candidates})
  # signatureは直近集中で数分ごとに変わるため、cooldownが
  # ないとレビュー直後も再wakeしライブラリが膨らむ。
  # 破損・重複（severe）だけは即時dueのままにする。
  cooled = bool(severe) or not last_review
  if not cooled:
    try:
      cooled = (_parse_now(now) - datetime.fromisoformat(
        str(last_review).replace("Z", "+00:00"))
        ).total_seconds() >= REVIEW_COOLDOWN_SECONDS
    except (ValueError, TypeError):
      cooled = True
  llm_review_due = bool(cooled and (candidates or (
    review_needed and signature != state.get(
      "review_signature"))))
  return {
    "library_size": total,
    "category_count": len(lib),
    "category_counts": counts,
    "thin_categories": thin,
    "duplicates": duplicates,
    "broken": broken,
    "usage_total": len(usage),
    "used_expressions": len(used_in_lib),
    "unused_total": total - len(used_in_lib),
    "unused_by_category": unused_by_category,
    "overused": overused,
    "overused_mechanical": overused_mechanical,
    "recent_concentration": recent_concentration,
    "recent_concentration_mechanical":
      recent_concentration_mechanical,
    "periodic_note_bias": periodic_bias,
    "pin_reaction_bias": pin_bias,
    "vc_greeting_bias": vc_greeting_bias,
    "new_candidates": candidates,
    "usage_quality": quality,
    "review_needed": review_needed,
    "llm_review_due": llm_review_due,
    "review_reasons": severe + soft,
    "severe_reasons": severe,
    "soft_reasons": soft,
    "last_review_at": last_review,
    "review_signature": signature,
    "phrase_bias": phrase_bias,
    "word_categories": word_diag,
    "category_coverage": coverage,
    "findings": phrase_bias["findings"] + coverage["findings"],
  }
def _crew_names(repo):
  directory = os.path.join(repo, "responder", "permanent")
  names = []
  if os.path.isdir(directory):
    for name in os.listdir(directory):
      if name.endswith(".md") and name not in (
          "INDEX.md", "vocabulary.md", "ruru.md"):
        names.append(name[:-3])
  return names
def _validate_expression(repo, expr, lib, crew):
  if not isinstance(expr, str) or not expr.strip():
    return "表現が空"
  expr = expr.strip()
  if "\n" in expr or expr.startswith(("-", "#")):
    return "書式不正"
  reason = _broken_reason(expr)
  if reason:
    return reason
  if _PRIVATE_RE.search(expr):
    return "URL・連絡先・数字列など私的情報らしきもの"
  if any(name and name in expr for name in crew):
    return "船員名の混入"
  if any(p in expr for p in _FIRST_PERSON_DRIFT):
    return "一人称の漂流（メインるる・サブ僕以外）"
  return None
def apply_review(repo, proposals, now=None,
        max_changes=MAX_CHANGES_PER_REVIEW):
  if not isinstance(proposals, list):
    raise ValueError("proposals must be a list")
  lib = load_library(repo)
  crew = _crew_names(repo)
  accepted, rejected = [], []
  rejected_candidates = dict(_load_review_state(repo).get(
    "rejected_candidates") or {})
  removals = 0
  work = {cat: list(exprs) for cat, exprs in lib.items()}
  lib_set_all = {e for exprs in lib.values() for e in exprs}
  for index, proposal in enumerate(proposals):
    def reject(reason):
      rejected.append({"proposal": proposal,
              "reason": reason})
    if index >= max_changes:
      reject("1回の変更量上限（{}件）超過".format(
        max_changes))
      continue
    if not isinstance(proposal, dict):
      reject("提案形式不正")
      continue
    action = proposal.get("action")
    category = proposal.get("category")
    expr = (proposal.get("expression") or "").strip()
    if action == "reject_candidate":
      reason = str(proposal.get("reason") or
            proposal.get("reason_code") or "").strip()
      if not expr or not reason:
        reject("候補却下にはexpression/reason必須")
      else:
        rejected_candidates[_normalize(expr)] = {
          "expression": expr, "reason": reason,
          "at": _parse_now(now).isoformat()}
        accepted.append(proposal)
      continue
    if category not in work:
      required = {v[1] for v in WORD_CATEGORIES.values()} | {
          c for _p, cats in ROUTE_VOCAB_REQUIREMENTS.values()
          for c in cats}
      if action == "add" and category in required:
        work[category] = []  # 単語カテゴリ補完: 不足カテゴリ新設
      else:
        reject("カテゴリが存在しない")
        continue
    all_exprs = [e for exprs in work.values() for e in exprs]
    if action == "add":
      problem = _validate_expression(repo, expr, work, crew)
      if problem:
        reject(problem)
      elif expr in all_exprs:
        reject("既存表現と重複")
      elif _normalize(expr) in {
          _normalize(e) for e in all_exprs}:
        reject("正規化すると既存表現と重複")
      else:
        work[category].append(expr)
        accepted.append(proposal)
    elif action == "remove":
      reason_code = proposal.get("reason_code")
      if removals >= MAX_REMOVALS_PER_REVIEW:
        reject("削除上限（{}件）超過".format(
          MAX_REMOVALS_PER_REVIEW))
      elif expr not in work[category]:
        reject("対象表現がカテゴリに無い")
      elif reason_code == "duplicate" and \
          all_exprs.count(expr) < 2:
        reject("重複の裏が取れない")
      elif reason_code == "broken" and \
          not _broken_reason(expr):
        reject("破損の裏が取れない")
      elif reason_code not in (
          "duplicate", "broken", "unnatural"):
        reject("削除理由が許可範囲外"
           "（未使用だけでは削除しない）")
      else:
        work[category].remove(expr)
        removals += 1
        accepted.append(proposal)
    elif action == "replace":
      replacement = (
        proposal.get("replacement") or "").strip()
      problem = _validate_expression(
        repo, replacement, work, crew)
      if expr not in work[category]:
        reject("対象表現がカテゴリに無い")
      elif problem:
        reject(problem)
      elif replacement in all_exprs:
        reject("置換先が既存表現と重複")
      else:
        pos = work[category].index(expr)
        work[category][pos] = replacement
        accepted.append(proposal)
    else:
      reject("未知のaction")
  publish = []
  if accepted:
    publish.extend(_rewrite_library(repo, lib, work))
  for item in rejected:
    prop = item["proposal"]
    if isinstance(prop, dict) and prop.get("action") == "add":
      expr = str(prop.get("expression") or "").strip()
      if expr and expr not in lib_set_all and not any(
          x in item["reason"] for x in
          ("上限", "カテゴリ")):
        rejected_candidates[_normalize(expr)] = {
          "expression": expr, "reason": item["reason"],
          "at": _parse_now(now).isoformat()}
  stamp = _parse_now(now).isoformat()
  summary, rejected_reasons = {}, {}
  for item in accepted:
    key = (item.get("category") or "candidate") + ":" + \
      item.get("action")
    summary[key] = summary.get(key, 0) + 1
  for item in rejected:
    rejected_reasons[item["reason"]] = \
      rejected_reasons.get(item["reason"], 0) + 1
  state = {"last_review_at": stamp,
      "accepted": len(accepted),
      "rejected": len(rejected),
      "review_signature": _review_signature(
        audit(repo, now=now)),
      "rejected_candidates": rejected_candidates}
  state_path = os.path.join(repo, REVIEW_STATE_REL)
  os.makedirs(os.path.dirname(state_path), exist_ok=True)
  with open(state_path, "w", encoding="utf-8") as fh:
    json.dump(state, fh, ensure_ascii=False, indent=1)
    fh.write("\n")
  publish.append(REVIEW_STATE_REL.replace(os.sep, "/"))
  return {"accepted": accepted, "rejected": rejected,
      "summary": summary,
      "rejected_reasons": rejected_reasons,
      "library_size": sum(len(v) for v in work.values()),
      "publish_paths": publish}
def _rewrite_library(repo, before, after):
  """変更カテゴリだけ小ファイルへ書き、索引と入口を更新。"""
  folder = os.path.join(repo, LIB_DIR_REL)
  os.makedirs(folder, exist_ok=True)
  index = _load_index(repo)
  changed = [c for c in after if before.get(c) != after[c]]
  if index is None: changed = list(after)
  paths = []
  for cat in changed:
    name = _category_file(cat)
    with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
      fh.write("### " + cat + "\n" + "".join("- " + e + "\n" for e in after[cat]))
    paths.append(os.path.join(LIB_DIR_REL, name).replace(os.sep, "/"))
  data = {"categories": {c: {"file": _category_file(c), "count": len(v)}
                         for c, v in after.items()}}
  with open(os.path.join(repo, LIB_INDEX_REL), "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=1); fh.write("\n")
  with open(os.path.join(repo, LIB_REL), "w", encoding="utf-8") as fh:
    fh.write("# ボキャブラリライブラリ（恒久モジュール）\n\n"
             "カテゴリ別小ファイルは `vocabulary/`、索引は "
             "`vocabulary/index.json`。必要なカテゴリだけ読む。\n")
  return paths + [LIB_INDEX_REL.replace(os.sep, "/"),
                  LIB_REL.replace(os.sep, "/")]
def split_library(repo):
  """旧単一ファイルからカテゴリ別へ移行し、欠落・重複を機械検証。"""
  before = load_library(repo)
  paths = _rewrite_library(repo, {}, before)
  after = load_library(repo)
  if before != after:
    raise ValueError("vocabulary split verification failed")
  return {"categories": len(after),
          "expressions": sum(len(v) for v in after.values()),
          "publish_paths": paths}
def _review_signature(a):
  import hashlib
  p = [x["phrase"] for x in (a.get("phrase_bias") or {}).get(
    "exceeded") or []]
  p += (a.get("severe_reasons") or []) + \
    (a.get("thin_categories") or [])
  p += [x["expression"] for x in a.get("overused") or []]
  p += [x["channel_id"] + ":" + x["expression"] for x in
     a.get("recent_concentration") or []]
  p += [x["expression"] for x in
     a.get("overused_mechanical") or []]
  p += [x["channel_id"] + ":" + x["expression"] for x in
     a.get("recent_concentration_mechanical") or []]
  for kind, bias in (a.get("vc_greeting_bias") or {}).items():
    p += [kind + ":" + x["expression"] for x in bias]
  return hashlib.sha256("|".join(sorted(p)).encode()
             ).hexdigest()[:12]
def review_packet(repo, now=None, audit_result=None):
  a = audit_result or audit(repo, now=now)
  lib, usage = load_library(repo), _load_usage(repo)
  targets = []
  def add(cat, why):
    if cat in lib and cat not in [x[0] for x in targets]:
      targets.append((cat, why))
  for cat in a["thin_categories"]:
    add(cat, "薄い")
  if a["periodic_note_bias"]:
    add(PERIODIC_NOTE_CATEGORY, "偏り")
  if a["pin_reaction_bias"]:
    add(PIN_REACTION_CATEGORY, "偏り")
  for kind, bias in (a.get("vc_greeting_bias") or {}).items():
    if bias:
      add(VC_GREETING_CATEGORIES[kind], "偏り・新規表現生成")
  for item in (a.get("word_categories") or {}).get("shortages") or []:
    cat = item["library_category"]
    if cat not in [x[0] for x in targets]:
      targets.append((cat, "単語カテゴリ不足・補完"))
  for item in (a.get("category_coverage") or {}).get(
      "shortages") or []:
    cat = item["library_category"]
    if cat not in [x[0] for x in targets]:
      targets.append((cat, "経路・用途カテゴリ不足・補完"))
  for item in a["duplicates"] + a["broken"]:
    for cat in item.get("categories") or [item.get("category")]:
      add(cat, "重複/破損")
  kind_cats = {"接続": "接続-転換", "冒頭": "導入-話題拾い",
        "文末": "語尾-共感求め", "固定句": "弱め・ぼかし"}
  exceeded = (a.get("phrase_bias") or {}).get("exceeded") or []
  for item in exceeded:
    add(kind_cats.get(item["kind"]), "定型句偏り")
  locate = {e: c for c, exprs in lib.items() for e in exprs}
  for item in (a["overused"] + a["recent_concentration"]
      + a.get("overused_mechanical", [])
      + a.get("recent_concentration_mechanical", [])):
    add(locate.get(item["expression"]), "使用集中・新規表現生成")
  if not targets and a["llm_review_due"]:
    for cat in sorted(lib, key=lambda c: len(lib[c]))[:3]:
      add(cat, "増量")
  rows = []
  for cat, why in targets[:6]:
    exprs = lib.get(cat) or []
    sample = [exprs[i * len(exprs) // min(6, len(exprs))]
         for i in range(min(6, len(exprs)))] if exprs else []
    recent = []
    for item in reversed(usage):
      if item.get("category") == cat and \
          classify_usage(item) == infer_source_kind(cat) and \
          item.get("expression") not in recent:
        recent.append(item["expression"])
      if len(recent) >= 6:
        break
    row = {"category": cat, "why": why,
       "count": len(exprs),
       "existing": [e for e in sample
              if e not in recent]}
    if recent:
      row["recent_used"] = recent
    rows.append(row)
  signature = _review_signature(a)
  wake = bool(a["llm_review_due"])
  bias = [{"phrase": x["phrase"], "kind": x["kind"],
      "recent_rate": x["recent_rate"]}
      for x in exceeded[:8]]
  packet = {"packet": "vocab_review", "wake_llm": wake,
      "dispatch": {"library_diagnosis": "mechanical_worker",
                   "library_debugger": "subagent"},
      "signature": signature,
      "reasons": a["review_reasons"][:8], "targets": rows,
      "bias": bias,
      "recent_phrases": [x for x in
        (a.get("phrase_bias") or {}).get(
          "recent_phrases", [])
        if x not in {b["phrase"] for b in bias}][:8],
      "channel_concentration": [
        {k: x[k] for k in ("expression", "count")}
        for x in a["recent_concentration"][:8]],
      "new_candidates": [
        {k: x[k] for k in ("expression", "count",
                 "categories") if k in x}
        if isinstance(x, dict) else x
        for x in a["new_candidates"][:20]],
      "word_category_shortages": [
        {k: x[k] for k in ("word_category", "library_category",
                 "library_count", "texts", "adoption_candidates")}
        for x in (a.get("word_categories") or {}).get(
          "shortages") or []],
      "route_category_shortages": [
        {k: x[k] for k in ("route", "purpose", "library_category",
                 "library_count", "minimum", "missing")}
        for x in (a.get("category_coverage") or {}).get(
          "shortages") or []],
      "duplicates": a["duplicates"][:8],
      "broken": a["broken"][:8],
      "contract": "wake時、候補は1件ごとadd/reject_candidate"
            "(reason必須)。拡充最大20件。"
            "削除は重複/破損/不自然のみ。"
            "報告にsummary/rejected_reasons必須"}
  # targets/new_candidatesはcomponent契約の出力。空でも欠落させない。
  return {k: v for k, v in packet.items()
          if v not in ([], {}) or k in ("targets", "new_candidates")}
