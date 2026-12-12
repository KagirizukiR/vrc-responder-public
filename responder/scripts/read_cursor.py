"""取得深度キャッシュモジュール: channel別「どこまで読んだか」。

前回snapshot頼みだと、channel更新・snapshot入替で深掘り済み
履歴が捨てられ掘削深度がリセットする(2026-12-13実測)。
channelごとに newest_id / oldest_id(beforeカーソル) / held /
exhausted(履歴終端到達) を単調に保持し、state正本
(responder/state/read_cursor.json)とsnapshot埋め込みの二重で
運ぶ。どちらか残れば深度は後退しない。終端済みchannelは
before再掘削を機械的に省く。
"""
import json, os

STATE_REL = os.path.join("responder", "state", "read_cursor.json")

def _entry(raw):
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for k in ("newest_id", "oldest_id"):
        v = str(raw.get(k) or "")
        if v.isdigit():
            out[k] = v
    if raw.get("exhausted"):
        out["exhausted"] = True
    for k in ("held", "scope", "name", "updated_at"):
        if raw.get(k) is not None:
            out[k] = raw[k]
    return out

def merge(a, b):
    """単調merge: newestは最大、oldestは最小、exhaustedはsticky。"""
    out = {}
    for src in (a or {}, b or {}):
        for cid, raw in src.items():
            e = _entry(raw)
            if not e:
                continue
            cur = out.setdefault(str(cid), {})
            if "newest_id" in e and int(e["newest_id"]) > int(
                    cur.get("newest_id") or 0):
                cur["newest_id"] = e["newest_id"]
            if "oldest_id" in e and ("oldest_id" not in cur or int(
                    e["oldest_id"]) < int(cur["oldest_id"])):
                cur["oldest_id"] = e["oldest_id"]
            if e.get("exhausted"):
                cur["exhausted"] = True
            for k in ("held", "scope", "name", "updated_at"):
                if k in e:
                    cur[k] = e[k]
    return out

def from_messages(messages):
    """snapshot本体から深度を種付けする(旧snapshot移行用)。"""
    out = {}
    for m in messages or []:
        cid, mid = str(m.get("channel_id") or ""), str(m.get("id") or "")
        if cid and mid.isdigit():
            out = merge(out, {cid: {"newest_id": mid, "oldest_id": mid}})
    return out

def load(repo, prior_snapshot=None):
    """state正本+前回snapshot埋め込み+本体種付けを単調merge。"""
    state = {}
    try:
        with open(os.path.join(repo, STATE_REL), encoding="utf-8") as fh:
            state = json.load(fh) or {}
    except (OSError, ValueError):
        state = {}
    prior = prior_snapshot or {}
    return merge(merge(state.get("channels") or state,
                       prior.get("read_cursor") or {}),
                 from_messages(prior.get("messages")))

def save(repo, cursor):
    path = os.path.join(repo, STATE_REL)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"channels": cursor}, fh, ensure_ascii=False,
                  separators=(",", ":"), sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)
    return STATE_REL

def update(cursor, plan, fetched, exhausted_ids=(), now=None):
    """今回取得分を単調に畳む。深度(oldest)は後退しない。"""
    exhausted = {str(x) for x in exhausted_ids or ()}
    out = merge(cursor, {})
    for entry in plan or []:
        if entry.get("container") or entry.get("scope") != "reply":
            continue
        raw_list, exc, _c = (fetched or {}).get(
            entry["id"], (None, 1, False))
        if exc is not None or not raw_list:
            continue
        ids = [int(r["id"]) for r in raw_list
               if str(r.get("id") or "").isdigit()]
        if not ids:
            continue
        e = {"newest_id": str(max(ids)), "oldest_id": str(min(ids)),
             "held": len(ids), "scope": entry.get("scope"),
             "name": entry.get("name"), "updated_at": now}
        if entry["id"] in exhausted or len(raw_list) < entry.get(
                "limit", 0):
            e["exhausted"] = True
        out = merge(out, {entry["id"]: e})
    return out

def is_exhausted(cursor, channel_id):
    return bool(((cursor or {}).get(str(channel_id)) or {}).get(
        "exhausted"))

def refill_needed(cursor, channel_id, held_oldest_id):
    """深度は知っているが本体を保持していない(再充填が要る)。"""
    oldest = ((cursor or {}).get(str(channel_id)) or {}).get("oldest_id")
    return bool(oldest and held_oldest_id
                and int(oldest) < int(held_oldest_id))

def status(cursor, channel_id=None):
    if channel_id:
        return {"channel_id": str(channel_id),
                "cursor": (cursor or {}).get(str(channel_id))}
    return {"channels": cursor or {}, "channel_count": len(cursor or {}),
            "exhausted_count": sum(1 for e in (cursor or {}).values()
                                   if e.get("exhausted"))}
