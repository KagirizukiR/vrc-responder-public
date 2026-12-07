#!/usr/bin/env python3
"""Third-structure (B2) mechanical layer for るる.

Implements the mechanical parts of あ〜る's third-structure design
(DESIGN_B2.md): STB API labels, ledger tags (再返信可/ノート済/
再ノート可/投稿済), flag routing, time extraction pools, context
A/B/C assembly, digest definition, random selection with digest
resend, restriction checks (consecutive/interval/caps), and the
replied-ledger revival scan. Judgment and text generation stay
with the LLM worker (DBS); this module is pure/mechanical.
"""
import re
from datetime import datetime, timedelta, timezone

API_LABELS = ("直近", "定期", "長期", "応答", "投稿")
# B2「投稿」(候補なしフォールバックの自発投稿) と B1「ノート」
# (ノートモジュールの発信) は別ラベル。混同しない。
LABEL_BY_COMPONENT = {
    "recent": "直近", "periodic": "定期", "longterm": "長期",
    "response": "応答", "post": "投稿", "note": "ノート",
}
COMPONENT_BY_LABEL = {v: k for k, v in LABEL_BY_COMPONENT.items()}

TAG_NAMES = ("再返信可", "再返信済", "ノート済", "再ノート可",
             "投稿済")
# 統一タグ文法（書込みは append_tag の形式に一本化、読取りは
# 旧表記を許容）: 全角コロン／括弧／区切り無し／「タグ」接頭辞
# 無しの継続表記（, 再ノート可 1回yyyy/...）も読める。
TAG_RE = re.compile(
    r"(?:タグ\s*[:：]?\s*)?[\[\(（]?"
    r"(再返信可|再返信済|ノート済|再ノート可|投稿済)[\]\)）]?\s*"
    r"(\d+)回\s*[:：/]?\s*"
    r"([0-9]{4}/[0-9]{2}/[0-9]{2}/[0-9]{2}:[0-9]{2}:[0-9]{2})")


def tag_region(text):
    """タグ解釈はヘッダ領域（冒頭のタグ/題名行ブロックと末尾の
    タグ行ブロック）に限定する。本文中のタグ様文字列で判定が
    汚染されないため。台帳のタグ文字列（1行）はそのまま全体。"""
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


def parse_ts(value):
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def fmt_tag_time(dt):
    jst = timezone(timedelta(hours=9))
    return dt.astimezone(jst).strftime("%Y/%m/%d/%H:%M:%S")


def parse_tags(text, header_only=False):
    """Parse ledger tags. 不正な日時は落とさず読み飛ばす。"""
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


def re_replyable(ledger, message_id):
    """再返信可 count > 再返信済 count なら再返信を許可する共通判定。

    claim / 投稿 / 上限の重複判定はすべてこれを使う。"""
    rec = ledger_records(ledger)
    tags = parse_tags(rec["tags"].get(str(message_id), ""))
    return tag_count(tags, "再返信可") > tag_count(tags, "再返信済")


def note_eligible_tags(tags):
    """ノート済 count > 再ノート可 count のときだけ使用不可。"""
    return tag_count(tags, "ノート済") <= tag_count(tags, "再ノート可")


def append_tag(text, name, now):
    """Append タグ:<name> N回:yyyy/mm/dd/hh:mm:ss, counting up.

    書込み形式はこの形に統一。タグ名はホワイトリストのみ。"""
    if name not in TAG_NAMES:
        raise ValueError("unknown tag name: " + str(name))
    existing = [t for t in parse_tags(text) if t["name"] == name]
    count = (max(t["count"] for t in existing) + 1) if existing else 1
    sep = ", " if (text or "").strip() else ""
    return f"{text or ''}{sep}タグ:{name} {count}回:{fmt_tag_time(now)}"


def ledger_records(ledger):
    """Tag records keyed by message/file id from the ledger.

    Ledger may carry ``tags`` {id: tag-string}, ``rejected_message_ids``
    (却下台帳), ``replied_message_ids`` (返信済台帳) and
    ``noted_message_ids``. Missing keys default empty (back-compat).
    """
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
    """高速照合: 台帳照合コンポーネント 1.1-1.3.

    却下台帳 -> drop. 返信済台帳 -> drop unless タグ:再返信可
    (without a later 再返信済 of same/higher count). ノート済 ->
    drop unless タグ:再ノート可. Failed stays dropped.
    """
    rec = ledger_records(ledger)
    # 成功投稿がある target は failed より成功を優先する
    # （replied/failed 重複時に failed で再返信可まで潰さない）。
    succeeded = {
        str(p.get("target_message_id") or "")
        for p in (ledger or {}).get("posts", [])
        if p.get("kind", "reply") == "reply"
        and p.get("target_message_id")}
    excluded = set(rec["rejected"]) | (set(rec["failed"]) - succeeded)
    excluded |= {str(x) for x in (excluded_ids or [])}
    for mid in rec["replied"]:
        if re_replyable(ledger, mid):
            continue
        excluded.add(mid)
    for mid, tag_text in rec["tags"].items():
        if not note_eligible_tags(parse_tags(tag_text)):
            excluded.add(mid)
    excluded |= {m for m in rec["noted"]
                 if not note_eligible_tags(
                     parse_tags(rec["tags"].get(m, "")))}
    return excluded


def flag_of(msg, mention_kind_value):
    """振分コンポーネント flags."""
    if mention_kind_value == "mention":
        return "フラグ-メンション"
    if mention_kind_value in ("reply_to_bot", "reply_to_note",
                              "reply_to_webhook"):
        return "フラグ-リプライメンション"
    return "フラグ-リプライメンションなし"


def time_pool(candidates, label, now):
    """時間抽出コンポーネント. candidates=[(ts,msg)] random only.

    直近: within 1h, newest first; if none, widen to 3h.
    定期: bands 3/6/12/24/72-168h in order (youngest non-empty).
    長期: stages 1週間/1カ月/3カ月/6カ月/1年/3年/5年/10年.
    Returns (pool_messages, stage_hours).
    """
    now = parse_ts(now)
    aged = []
    for ts, msg in candidates or []:
        age = (now - parse_ts(ts)).total_seconds() / 3600.0
        if age >= 0:
            aged.append((age, parse_ts(ts), msg))
    if label == "直近":
        for limit in (1.0, 3.0):
            pool = [a for a in aged if a[0] < limit]
            if pool:
                pool.sort(key=lambda a: (a[1], str(a[2].get("id"))),
                          reverse=True)
                return [a[2] for a in pool], limit
        return [], 3.0
    if label == "定期":
        edges = [3, 6, 12, 24, 72, 168]
        for i in range(len(edges) - 1):
            pool = [a for a in aged if edges[i] <= a[0] < edges[i + 1]]
            if pool:
                pool.sort(key=lambda a: (a[1], str(a[2].get("id"))))
                return [a[2] for a in pool], edges[i + 1]
        # ちょうど168hは長期側に寄せる（定期/長期の二重所属回避）。
        return [], 168
    if label == "長期":
        edges = [168, 720, 2160, 4320, 8760, 26280, 43800, 87600]
        for i, start in enumerate(edges):
            end = edges[i + 1] if i + 1 < len(edges) else float("inf")
            pool = [a for a in aged if start <= a[0] < end]
            if pool:
                pool.sort(key=lambda a: (a[1], str(a[2].get("id"))))
                return [a[2] for a in pool], start
        return [], edges[0]
    return [], None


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
    """文脈モジュール A/B/C + 整理(時系列) -> ダイジェスト."""
    msgs = list(snapshot_by_id.values())
    chan = [m for m in msgs
            if str(m.get("channel_id")) ==
            str(candidate.get("channel_id"))]
    chan.sort(key=lambda m: (str(m.get("timestamp")),
                             str(m.get("id"))))
    idx = next((i for i, m in enumerate(chan)
                if str(m.get("id")) == str(candidate.get("id"))),
               None)
    picked = {str(candidate.get("id")): candidate}
    if idx is not None:
        # B: previous 1-2; extend up to 2 more rounds while the
        # boundary message is same-author or near-identical.
        start = max(0, idx - 2)
        for _ in range(2):
            if start == 0:
                break
            boundary = chan[start]
            prev = chan[start - 1]
            if (str(boundary.get("author_id")) ==
                    str(prev.get("author_id"))
                    or _similar(boundary.get("content"),
                                prev.get("content"))):
                start = max(0, start - 2)
            else:
                break
        for m in chan[start:idx]:
            picked[str(m.get("id"))] = m
    # C: reply chain, up to 2 more rounds.
    frontier = list(picked.values())
    for _ in range(3):
        added = []
        for m in frontier:
            ref_id = m.get("referenced_message_id")
            ref = None
            if ref_id and str(ref_id) in snapshot_by_id:
                ref = snapshot_by_id[str(ref_id)]
            elif isinstance(m.get("referenced_message"), dict):
                ref = m["referenced_message"]
            if ref and str(ref.get("id")) not in picked:
                picked[str(ref.get("id"))] = ref
                added.append(ref)
        if not added:
            break
        frontier = added
    ordered = sorted(picked.values(),
                     key=lambda m: (str(m.get("timestamp")),
                                    str(m.get("id"))))
    return {
        "candidate_id": str(candidate.get("id")),
        "messages": ordered,
        "message_ids": [str(m.get("id")) for m in ordered],
    }


def random_select_digests(digests, rng, count=1):
    """ランダムコンポーネント: pick count digests; report rest."""
    pool = list(digests or [])
    if not pool:
        return [], False
    chosen = rng.sample(pool, min(count, len(pool)))
    return chosen, len(pool) > len(chosen)


def cap_status_b2(counts, limits=None):
    """互換ラッパ: 上限式の正本は cap_accounting.cap_status_from_counts。"""
    import cap_accounting
    return cap_accounting.cap_status_from_counts(counts, limits)


def revival_candidates(ledger, now, min_age_days=7):
    """返信済台帳復活: replied >7d ago, not already re-replyable.

    Mechanical scan only; the LLM judges 極端に面白い/慎重判断
    before tagging. Returns [{id, replied_at, tags}].
    """
    now = parse_ts(now)
    rec = ledger_records(ledger)
    latest = {}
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
    for mid in sorted(rec["replied"]):
        ts = latest.get(mid)
        if ts is None or now - ts <= timedelta(days=min_age_days):
            continue
        if re_replyable(ledger, mid):
            continue
        out.append({"id": mid, "replied_at": ts.isoformat(),
                    "tags": rec["tags"].get(mid, "")})
    return out


def post_file_eligible(tag_text, now, min_age_days=7):
    """投稿 Decision: タグ:投稿済 files only if >7d since last tag."""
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
