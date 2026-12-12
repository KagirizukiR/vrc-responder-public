#!/usr/bin/env python3

import argparse
import importlib.util
import json
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone

def _load_sibling(name):
    # sibling解決統一: sys.modules再利用→HERE→RESPONDER_REPO順。
    # sys.path依存のimportと混在させない（public実行で解決が割れる）。
    if name in sys.modules:
        return sys.modules[name]
    here=os.path.dirname(os.path.abspath(__file__))
    repo=os.environ.get("RESPONDER_REPO",os.path.expanduser("~/workspace/vrc-news-discord"))
    candidates=[os.path.join(here,name+".py"),
                os.path.join(repo,"responder","scripts",name+".py")]
    path=next((p for p in candidates if os.path.exists(p)),None)
    if path is None:
        raise ImportError("sibling not found: "+name)
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec)
    sys.modules[name]=module;spec.loader.exec_module(module)
    return module
cap_accounting=_load_sibling("cap_accounting")
components=_load_sibling("components")
voluntary_action=_load_sibling("voluntary_action")
phase_timing=_load_sibling("phase_timing")
third_structure=_load_sibling("third_structure")

DEFAULT_LIMITS={"recent_window_hours":3,"recent_max_simultaneous_replies":3,"recent_max_posts_per_hour":280,"periodic_max_posts_per_hour":50,"longterm_max_posts_per_hour":50,"most_recent_primary_max_per_hour":100,"most_recent_fallback_max_per_hour":50,"recent_primary_max_per_hour":80,"recent_fallback_max_per_hour":50,"post_max_posts_per_hour":50,"longterm_band_edges_hours":[168,720,2160,4320,8760,26280,43800,87600],"recent_post_max_per_hour":280,"periodic_longterm_max_per_hour":100,"interval_seconds":0,"combined_max_posts_per_hour":430,"cooldown_minutes":0,"periodic_min_age_hours":3,"periodic_band_edges_hours":[3,6,12,24,72,168],"random_probability":1.0,"max_consecutive_text_replies":2}

STAGE_BOUNDARIES_HOURS = [3, 6, 12, 24, 72, 168]

DENGON_ACK_MAX_AGE_HOURS = 24
_DENGON_RELAY = (
    r"(?:伝えて|伝達して|取り次いで|中継して|言っておいて|"
    r"言っといて|知らせておいて|知らせといて|教えておいて|"
    r"教えといて|共有しておいて|共有しといて|連絡しておいて|"
    r"連絡しといて|声を?かけておいて|声を?かけといて|"
    r"回しておいて|流しておいて|渡しておいて|届けておいて|"
    r"アナウンスしておいて)")
_DENGON_THIRD_PARTY = (
    r"(?:教えてあげて|知らせてあげて|言ってあげて|"
    r"連絡してあげて|声を?かけてあげて|伝えてあげて)")
_DENGON_REMIND = (
    r"(?:リマインド\s*(?:よろしく|して|お願い|頼む|ください|"
    r"下さい|しといて|しておいて|しといてください)|"
    r"リマインドを\s*(?:よろしく|お願い|頼む)|"
    r"思い出させて|思い出させといて|"
    r"催促(?:してあげて|しておいて|しといて)|"
    r"念押し(?:しておいて|しといて))")
_DENGON_CONDITION = (
    r"(?:来たら|来た人|会ったら|見かけたら|参加したら|"
    r"参加した人|入ってきたら|入ってきた人|戻ってきたら|"
    r"起きたら|オンラインになったら|ログインしたら|"
    r"現れたら|顔を出したら)")
_DENGON_BROADCAST = (
    r"(?:みんな|皆|全員|来た人|参加した人|いる人|来訪者)")
_DENGON_ABSENCE = (
    r"(?:不在|いないこと|ここにいない|ダウン|寝落ち|寝る|"
    r"落ちる|帰れない|帰る|遅れる|遅刻|参加できない|"
    r"行けない|離席|席を外す|オフライン)")
_DENGON_ABSENCE_STRONG = (
    r"(?:不在|いないこと|ここにいない|ダウンして|"
    r"参加できない|行けない|遅れる|帰れない)")
_DENGON_KEEP = (
    r"(?:覚えておいて|覚えといて|メモしておいて|"
    r"記録しておいて|預かって|保持しておいて)")
_DENGON_VERB_LOOSE = (
    r"(?:伝えて|知らせて|教えて|言っておいて|言っといて|"
    r"共有して|連絡して|声を?かけて|リマインド)")

DENGON_FLAGS = {
    "relay_request": re.compile(
        _DENGON_RELAY + r"|" + _DENGON_THIRD_PARTY +
        r"|伝言(?:を|があれば)?(?:お願い|頼む|よろしく|預か)" +
        r"|(?:伝言|メッセージ)を(?:渡して|届けて)" +
        r"|(?:^|[、。\s])(?!俺に|私に|僕に|自分に)"
        r"[^、。\s]{1,16}に(?:連絡|声を?かけ)して"),
    "reminder_request": re.compile(
        _DENGON_REMIND +
        r"|忘れないよう.{0,24}(?:伝|言|知らせ|リマインド|"
        r"声を?かけ|教えて)"),
    "conditional_recipient": re.compile(
        _DENGON_CONDITION + r".{0,32}(?:" + _DENGON_RELAY + r"|" +
        _DENGON_THIRD_PARTY + r"|" + _DENGON_VERB_LOOSE + r")"),
    "broadcast_recipient": re.compile(
        _DENGON_BROADCAST + r"に.{0,16}(?:" + _DENGON_RELAY +
        r"|" + _DENGON_THIRD_PARTY + r"|" + _DENGON_VERB_LOOSE +
        r")"),
    "absence_notice": re.compile(
        _DENGON_ABSENCE + r".{0,48}(?:" + _DENGON_RELAY + r"|" +
        _DENGON_REMIND + r")" +
        r"|(?:" + _DENGON_RELAY + r"|" + _DENGON_REMIND +
        r").{0,48}" + _DENGON_ABSENCE +
        r"|" + _DENGON_ABSENCE_STRONG +
        r".{0,40}(?:よろしく|お願い)"),
    "ruru_addressed": re.compile(
        r"るる.{0,24}(?:" + _DENGON_RELAY + r"|" +
        _DENGON_THIRD_PARTY + r"|" + _DENGON_REMIND + r"|" +
        _DENGON_KEEP + r"|伝言|" + _DENGON_BROADCAST + r"に)"),
    "keep_request": re.compile(
        _DENGON_KEEP + r".{0,32}(?:" + _DENGON_CONDITION + r"|" +
        _DENGON_BROADCAST + r"|" + _DENGON_ABSENCE + r")" +
        r"|(?:" + _DENGON_CONDITION + r"|" + _DENGON_BROADCAST +
        r").{0,32}" + _DENGON_KEEP),
}

DENGON_PATTERN = re.compile(
    "|".join("(?:%s)" % pat.pattern
             for pat in DENGON_FLAGS.values()))

def dengon_flags(msg):
    content = (msg.get("content") if isinstance(msg, dict)
               else msg) or ""
    flags = [flag for flag, pat in DENGON_FLAGS.items()
             if pat.search(content)]
    if "ruru_addressed" in flags and not components.ruru_named(content):
        flags.remove("ruru_addressed")
    return flags

def is_dengon_candidate(msg):
    return bool(dengon_flags(msg))

def parse_ts(value):
    return components.parse_ts(value)

def load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)

CONTENT_METADATA_KEYS = (
    "attachment_count", "embed_count", "sticker_count",
    "has_poll", "component_count",
)

def content_metadata(msg):
    msg = msg if isinstance(msg, dict) else {}
    return {
        "attachment_count": int(msg.get("attachment_count") or 0),
        "embed_count": int(msg.get("embed_count") or 0),
        "sticker_count": int(msg.get("sticker_count") or 0),
        "has_poll": bool(msg.get("has_poll")),
        "component_count": int(msg.get("component_count") or 0),
    }

def has_non_text_content(msg):
    meta = content_metadata(msg)
    return bool(
        meta["attachment_count"] or meta["embed_count"]
        or meta["sticker_count"] or meta["has_poll"]
        or meta["component_count"])

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp",
                    ".bmp", ".avif")

def image_attachments(msg):
    msg = msg if isinstance(msg, dict) else {}
    out = []
    for att in msg.get("attachments") or []:
        if not isinstance(att, dict) or not att.get("url"):
            continue
        ctype = str(att.get("content_type") or "").lower()
        fname = str(att.get("filename") or "").lower()
        if ctype.startswith("image/") or fname.endswith(
                IMAGE_EXTENSIONS):
            out.append(att)
    return out

def has_image_attachment(msg):
    return bool(image_attachments(msg))

def is_content_less(msg):
    return (not (msg.get("content") or "").strip()
            and not has_non_text_content(msg))

def build_context(snapshot_by_id, msg):
    ref = msg.get("referenced_message")
    if isinstance(ref, dict) and (
            (ref.get("content") or "").strip()
            or has_non_text_content(ref)):
        return {"referenced_message": {
            "id": str(ref.get("id") or msg.get("referenced_message_id")),
            "channel_id": str(ref.get("channel_id")
                              or msg.get("channel_id")),
            "author_id": str(ref.get("author_id") or ""),
            "author_name": ref.get("author_name") or "",
            "author_bot": bool(ref.get("author_bot", False)),
            "content": ref.get("content") or "",
            **content_metadata(ref),
            "attachments": image_attachments(ref),
            "timestamp": ref.get("timestamp") or "",
        }}
    ref_id = msg.get("referenced_message_id")
    if not ref_id:
        return None
    original = snapshot_by_id.get(str(ref_id))
    if original is None:
        return {"referenced_message": None,
                "referenced_message_id": str(ref_id), "resolved": False}
    return {"referenced_message": {
        "id": str(original.get("id")),
        "channel_id": str(original.get("channel_id")),
        "author_id": str(original.get("author_id") or ""),
        "author_name": original.get("author_name") or "",
        "author_bot": bool(original.get("author_bot", False)),
        "content": original.get("content") or "",
        **content_metadata(original),
        "attachments": image_attachments(original),
        "timestamp": original.get("timestamp") or "",
    }}

def with_context(snapshot_by_id, msg):
    target = dict(msg)
    target.update(content_metadata(msg))
    ctx = build_context(snapshot_by_id, msg)
    if ctx and ctx.get("referenced_message"):
        target["referenced_message"] = ctx["referenced_message"]
    return target, ctx

def _refers_to_note(ref, notes_channel_id, notes_webhook_id):
    return bool(
        notes_channel_id and notes_webhook_id
        and isinstance(ref, dict)
        and str(ref.get("channel_id") or "") == notes_channel_id
        and ref.get("webhook_id")
        and str(ref["webhook_id"]) == notes_webhook_id
    )

def _is_news_webhook_reply(msg, ref, news_webhook_channel_ids):
    if msg.get("reply_to_note"):
        return False
    if msg.get("reply_to_news_webhook"):
        return True
    webhook_id = None
    channel_id = None
    if isinstance(ref, dict):
        webhook_id = ref.get("webhook_id")
        channel_id = str(ref.get("channel_id") or "")
    if not webhook_id:
        webhook_id = msg.get("referenced_webhook_id")
        channel_id = str(msg.get("channel_id") or "")
    if not webhook_id:
        return False
    ids = {str(x) for x in (news_webhook_channel_ids or [])}
    return channel_id in ids

def transfer_post_ids(ledger):
    """転送投稿のbot_message_id集合（ピン反応対象）。"""
    return {str(p.get("bot_message_id")) for p in (ledger or {}).get("posts") or []
            if p.get("bot_message_id") and (p.get("forward_to_channel_id") or "forward" in str(p.get("fallback") or ""))}

def pin_kind(msg, ledger=None):
    if (msg or {}).get("message_type") != 6: return None
    if msg.get("reply_to_bot") or str(msg.get("referenced_message_id") or "") in transfer_post_ids(ledger):
        return "pin_to_bot"
    return "pin_to_note" if msg.get("reply_to_note") else None

def mention_kind(msg, snapshot_by_id, bot_id, notes_channel_id,
                 notes_webhook_id, news_webhook_channel_ids=None, ledger=None):
    to_bot = bool(msg.get("reply_to_bot"))
    to_note = bool(msg.get("reply_to_note"))
    ref = msg.get("referenced_message")
    original = None
    if isinstance(ref, dict):
        if bot_id and str(ref.get("author_id") or "") == bot_id:
            to_bot = True
        if _refers_to_note(ref, notes_channel_id, notes_webhook_id):
            to_note = True
    if not (to_bot or to_note):
        ref_id = msg.get("referenced_message_id")
        original = snapshot_by_id.get(str(ref_id)) if ref_id else None
        if original is not None:
            if bot_id and str(original.get("author_id") or "") == bot_id:
                to_bot = True
            if _refers_to_note(original, notes_channel_id,
                               notes_webhook_id):
                to_note = True
    if msg.get("message_type") == 6:
        if to_bot or str(msg.get("referenced_message_id") or "") in transfer_post_ids(ledger):
            return "pin_to_bot"
        if to_note:
            return "pin_to_note"
        return None
    if msg.get("mentions_bot"):
        return "mention"
    if to_bot:
        return "reply_to_bot"
    if to_note:
        return "reply_to_note"
    ref_for_webhook = ref if isinstance(ref, dict) else original
    if _is_news_webhook_reply(msg, ref_for_webhook,
                              news_webhook_channel_ids):
        return "reply_to_webhook"
    return None

def _home_channel_id(msg):
    return components.home_channel_id(msg)

def consecutive_channel_states(snapshot, config, limits, now, bot_id,
                               ignore_message_ids=None):
    return components.consecutive_channel_states(
        snapshot, config, limits, now, bot_id,
        ignore_message_ids=ignore_message_ids)

def _ml_crew_role_id(config):
    return str((config.get("ml_crew_role") or {}).get("id") or "") or None

def _is_participant_message(msg, config):
    return components.is_participant_message(
        msg, config.get("bot_application_id", ""),
        _ml_crew_role_id(config))

def _participant_role_ok(msg, config, required_role_id):
    return components.participant_role_ok(
        msg, required_role_id, _ml_crew_role_id(config))

def recent_metadata_entries(snapshot, config, limits, now,
                            ledger=None):
    target_channels = {str(c["id"]) for c in config.get("channels", [])}
    snapshot_by_id = {
        str(m.get("id")): m for m in snapshot.get("messages", [])
    }
    bot_id = str(config.get("bot_application_id")
                 or snapshot.get("bot_application_id") or "")
    notes_cfg = config.get("notes") or {}
    required_role_id = str(
        (config.get("required_role") or {}).get("id") or "")
    try:
        search_hours = float(limits.get("recent_window_hours", 3))
    except (TypeError, ValueError):
        search_hours = 3
    ledger_excluded = components.ledger_excluded_ids(ledger or {})
    search_start = now - timedelta(hours=search_hours)
    entries = []
    for msg in snapshot.get("messages", []):
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, ValueError):
            continue
        if ts <= search_start or ts > now:
            continue
        if str(msg.get("id")) in ledger_excluded:
            continue
        home_id = _home_channel_id(msg)
        if home_id not in target_channels:
            continue
        scope = msg.get("scope")
        if scope is not None and scope != "reply":
            continue
        if not _is_participant_message(msg, config):
            continue
        if not _participant_role_ok(msg, config, required_role_id):
            continue
        if not (msg.get("content") or "").strip() \
                and not has_image_attachment(msg):
            continue
        kind = mention_kind(
            msg, snapshot_by_id, bot_id,
            str(notes_cfg.get("channel_id") or ""),
            str(notes_cfg.get("webhook_id") or ""),
            (config.get("response_module") or {}).get(
                "news_webhook_channel_ids"), ledger=ledger)
        if kind is not None or components.flagless_response_detect(
                msg, bot_id, _ml_crew_role_id(config)
                )["classification"] in ("clear", "ambiguous"):
            continue
        entries.append({
            "id": str(msg.get("id")),
            "channel_id": str(msg.get("channel_id") or ""),
            "parent_id": (str(msg["parent_id"])
                          if msg.get("parent_id") else None),
            "author_id": str(msg.get("author_id") or ""),
            "timestamp": msg.get("timestamp"),
        })
    entries.sort(key=lambda e: (e.get("timestamp") or "", e["id"]))
    return entries

def fast_collate_route(ctx):
    """高速照合振分モジュール（STB内）。
    入力: ctx{messages,snapshot_by_id,config,bot_id,notes_channel_id,
      notes_webhook_id,target_channels,ledger_excluded,now,
      empty_content_cutoff}
    出力: {flagged:[(idx,ts,msg,kind)], unflagged:[(idx,msg)], kinds}
    台帳照合とフラグあり/なし振分のみ。抽出条件は扱わない。"""
    config=ctx["config"]; now=ctx["now"]
    flagged=[]; unflagged=[]; kinds={}
    for idx,msg in enumerate(ctx["messages"]):
        kind = mention_kind(
            msg, ctx["snapshot_by_id"], ctx["bot_id"],
            ctx["notes_channel_id"], ctx["notes_webhook_id"],
            (config.get("response_module") or {}).get(
                "news_webhook_channel_ids"))
        pin_trigger = kind in ("pin_to_bot", "pin_to_note")
        if pin_trigger:
            if (msg.get("author_bot") or msg.get("webhook_id")
                    or str(msg.get("author_id") or "") == ctx["bot_id"]):
                continue
        elif kind is not None and not _is_participant_message(msg, config):
            continue
        if str(msg.get("id")) in ctx["ledger_excluded"]:
            continue
        if kind is None:
            # 応答フラグ無しは高速照合振分を貫徹し抽出へ。
            unflagged.append((idx, msg)); continue
        if not pin_trigger and not _is_participant_message(msg, config):
            continue
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        if ts > now:
            continue
        if pin_trigger:
            try:
                pin_max_age = float(
                    (config.get("response_module") or {}).get(
                        "pin_max_age_minutes", 60))
            except (TypeError, ValueError):
                pin_max_age = 60
            if ts < now - timedelta(minutes=pin_max_age):
                continue
        if not (msg.get("content") or "").strip():
            cutoff = ctx["empty_content_cutoff"]
            if not pin_trigger \
                    and cutoff is not None and ts < cutoff:
                continue
        resolved = kind
        kinds[str(msg.get("id"))] = resolved
        flagged.append((idx, ts, msg, resolved))
    return {"flagged": flagged, "unflagged": unflagged, "kinds": kinds}

def extract_unflagged(ctx, unflagged):
    """抽出: 人間→時間→フラグ無し検出→帰還。明瞭/曖昧は文脈へskip。"""
    config=ctx["config"]; now=ctx["now"]; out=[]; kinds={}; flagless={}
    previous={}; last_by_channel={}
    for m in ctx.get("messages") or []:
        cid=str(m.get("channel_id") or "")
        if cid in last_by_channel:
            previous[str(m.get("id"))]=last_by_channel[cid]
        last_by_channel[cid]=m
    for idx,msg in unflagged:
        if not _is_participant_message(msg, config):
            continue
        try:
            ts = parse_ts(msg["timestamp"])
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        if ts > now:
            continue
        if ctx["max_start"] is not None and ts < ctx["max_start"]:
            continue
        home_id = msg.get("parent_id") if msg.get("is_thread") \
            else msg.get("channel_id")
        scope = msg.get("scope")
        detect = components.flagless_response_detect(
            msg, ctx["bot_id"], _ml_crew_role_id(config),
            previous_message=previous.get(str(msg.get("id"))))
        if detect.get("internal_log"):
            msg={**msg,"internal_log":True}
        if detect["classification"] in ("clear", "ambiguous"):
            kinds[str(msg.get("id"))] = detect["kind"]
            flagless[str(msg.get("id"))] = detect
            out.append((idx, ts, msg)); continue
        flags = dengon_flags(msg)
        action_route = voluntary_action.route(
            msg.get("content"), flags,
            context=_action_context(msg))
        # 媒体船員の通常会話/ログ中の依頼語は任意行動にしない。
        # 伝言系flagがある場合だけ応答へ回し、他は通常候補として扱う。
        if components.is_ml_crew_message(
                msg, _ml_crew_role_id(config)) and not flags:
            action_route = {"requested": False}
        if (str(home_id) in ctx["target_channels"]
                and (scope is None or scope == "reply")
                and action_route.get("requested")
                and ts >= now - timedelta(
                    hours=DENGON_ACK_MAX_AGE_HOURS)):
            kinds[str(msg.get("id"))] = (
                "dengon_ack" if is_dengon_candidate(msg)
                else "action_request")
            out.append((idx, ts, msg)); continue
        if not _participant_role_ok(
                msg, config, ctx["required_role_id"]):
            continue
        if not (msg.get("content") or "").strip() \
                and not has_image_attachment(msg):
            continue
        if str(home_id) not in ctx["target_channels"]:
            continue
        if scope is not None and scope != "reply":
            continue
        home_cfg = ctx["config_by_id"].get(str(home_id)) or {}
        dest_id = str(home_cfg.get("reply_via_forward_channel_id")
                      or msg.get("channel_id") or "")
        state = ctx["channel_states"].get(dest_id)
        if state and state.get("blocked"):
            # 連続制限で候補を消さない。blocked候補としてdecisionへ
            # 可視化し、投稿fallback誤発火と無言脱落を防ぐ。宛先が
            # 空けば次snapshotで通常候補へ戻る（新規stateなし）。
            out.append((idx, ts, {**msg, "consecutive_blocked": True}))
            continue
        out.append((idx, ts, msg))
    return {"candidates": out, "kinds": kinds, "flagless": flagless,
            "return": components.return_component(len(out))}

def _archive_terminal_ids():
    # 台帳欠落でもfailed/posted archiveは終端証拠。選出側と
    # wake側(cross_batch terminal_closed)の判定を一致させ、
    # 終端対象の再選出でlaneが塞がるのを防ぐ。
    repo = os.environ.get(
        "RESPONDER_REPO",
        os.path.expanduser("~/workspace/vrc-news-discord"))
    out = set()
    for d in ("failed", "posted"):
        try:
            names = os.listdir(os.path.join(repo, "responder", d))
        except OSError:
            continue
        for name in names:
            m = re.match(r"(?:reply|reaction|transfer)-(\d+)\.json$",
                         name)
            if m:
                out.add(m.group(1))
    return out

def _ledger_excluded(snapshot, ledger, config, excluded_ids=None):
    excluded = components.ledger_excluded_ids(
        ledger, excluded_ids=excluded_ids)
    for mid in _archive_terminal_ids():
        if not (third_structure and
                third_structure.re_replyable(ledger, mid)):
            excluded.add(mid)
    # ロール対応前の非人間却下は、ロール照合で候補へ戻す。
    rejected = {str(x) for x in
                (ledger or {}).get("rejected_message_ids") or []}
    posted = {str(p.get("target_message_id")) for p in
              (ledger or {}).get("posts") or []}
    other = ({str(x) for x in
              (ledger or {}).get("failed_message_ids") or []}
             | posted)
    replied = {str(x) for x in
               (ledger or {}).get("replied_message_ids") or []}
    # 台帳欠落でもsnapshot内るる返信が実投稿証拠。再選出で
    # laneを塞がない（再返信可タグは台帳照合側で許可）。
    bot_id = str(config.get("bot_application_id") or "")
    for msg in snapshot.get("messages", []):
        if str(msg.get("author_id") or "") == bot_id:
            ref = str(msg.get("referenced_message_id") or "")
            if ref and not (third_structure and
                            third_structure.re_replyable(ledger, ref)):
                excluded.add(ref)
    for msg in snapshot.get("messages", []):
        mid = str(msg.get("id"))
        if (mid in rejected or mid in replied) \
                and mid not in other \
                and mid not in {str(x) for x in (excluded_ids or [])} and \
                components.is_ml_crew_message(
                    msg, _ml_crew_role_id(config)):
            excluded.discard(mid)
    return excluded

def build_collect_ctx(snapshot, ledger, config, limits, now,
                      excluded_ids=None, max_age_hours=None):
    """高速照合振分/抽出の共有入力契約ctxを構築する。"""
    target_channels = {str(c["id"]) for c in config.get("channels", [])}
    stages = sorted(STAGE_BOUNDARIES_HOURS)
    snapshot_by_id = {
        str(m.get("id")): m for m in snapshot.get("messages", [])
    }
    bot_id = str(config.get("bot_application_id")
                 or snapshot.get("bot_application_id") or "")
    notes_cfg = config.get("notes") or {}
    config_by_id = {
        str(c.get("id")): c for c in config.get("channels", [])
    }
    channel_states = consecutive_channel_states(
        snapshot, config, limits, now, bot_id,
        ignore_message_ids=cap_accounting
        .consecutive_exempt_bot_message_ids(ledger))
    bound = stages[-1] if max_age_hours is None else max_age_hours
    empty_cutoff_raw = (config.get("response_module") or {}).get(
        "empty_content_trigger_cutoff")
    try:
        empty_content_cutoff = (
            parse_ts(empty_cutoff_raw) if empty_cutoff_raw else None)
    except (TypeError, ValueError, AttributeError):
        empty_content_cutoff = None
    ctx = {
        "messages": snapshot.get("messages", []),
        "snapshot_by_id": snapshot_by_id, "config": config,
        "bot_id": bot_id,
        "notes_channel_id": str(notes_cfg.get("channel_id") or ""),
        "notes_webhook_id": str(notes_cfg.get("webhook_id") or ""),
        "target_channels": target_channels,
        "config_by_id": config_by_id,
        "channel_states": channel_states,
        "ledger": ledger,
        "ledger_excluded": _ledger_excluded(snapshot, ledger,
                                            config, excluded_ids),
        "required_role_id": str(
            (config.get("required_role") or {}).get("id") or ""),
        "now": now,
        "max_start": (None if bound == float("inf")
                      else now - timedelta(hours=bound)),
        "empty_content_cutoff": empty_content_cutoff,
    }
    return ctx, stages, snapshot_by_id, channel_states

def collect_candidates(snapshot, ledger, config, limits, now,
                       excluded_ids=None, max_age_hours=None,timing=None):
    """STB内一巡: 高速照合振分 -> 抽出（フラグなしのみ）。"""
    ctx, stages, snapshot_by_id, channel_states = build_collect_ctx(
        snapshot, ledger, config, limits, now,
        excluded_ids=excluded_ids, max_age_hours=max_age_hours)
    if timing:timing.mark("collate")
    routed = fast_collate_route(ctx)
    if timing:timing.mark("extract")
    extracted = extract_unflagged(ctx, routed["unflagged"])
    merged = sorted(
        [(idx, ts, msg) for idx, ts, msg, _k in routed["flagged"]]
        + extracted["candidates"], key=lambda e: e[0])
    candidates = [(ts, msg) for _idx, ts, msg in merged]
    kinds = {**routed["kinds"], **extracted["kinds"]}
    return candidates, kinds, snapshot_by_id, stages, channel_states

def _stage_of(ts, stages, now):
    for hours in stages:
        if ts >= now - timedelta(hours=hours):
            return hours
    return None

def periodic_band_edges(limits):
    edges = limits.get("periodic_band_edges_hours")
    if not edges:
        min_age = limits.get("periodic_min_age_hours", 3)
        edges = [min_age] + [
            h for h in STAGE_BOUNDARIES_HOURS if h > min_age]
    return sorted(edges)

def _text_before_vc(queue, config):
    by_id = {str(c.get("id")): c
             for c in (config or {}).get("channels", [])}
    return sorted(queue, key=lambda pair: (
        1 if components.channel_kind(pair[1], by_id) == "voice"
        else 0,))

def periodic_band_pool(c, e, now, rotation=0):
    return components.periodic_band_pool(c, e, now, rotation)
def _action_context(msg):
    return {"mentions_bot": bool(msg.get("mentions_bot")),
      "reply_to_bot": bool(msg.get("reply_to_bot")),
      "channel_id": str(msg.get("channel_id") or "")}

def longterm_band_edges(limits):
    edges = limits.get("longterm_band_edges_hours")
    if not edges:
        edges = DEFAULT_LIMITS["longterm_band_edges_hours"]
    return sorted(edges)

def longterm_band_pool(c, e, now, rotation=0):
    return components.longterm_band_pool(c, e, now, rotation)

def band_rotation(ledger, component):
    """帯回転位置=過去random投稿数(帯数回以内に全帯先頭)。"""
    return sum(1 for post in (ledger or {}).get("posts", [])
               if post.get("component") == component
               and post.get("reason") == "random"
               and not post.get("resend"))

def rotated_band_queue(groups, ledger, snapshot_by_id, config,
                       component):
    """帯内多様化/VC後置後に巡回(全体sortは帯保証を壊す)。"""
    prepared = [(edge, q) for edge, queue in groups or []
      if (q := _text_before_vc(diversify_queue(
        queue, ledger, snapshot_by_id), config))]
    staged = components.interleave_band_groups(
        prepared, band_rotation(ledger, component))
    if not staged:
        return staged
    edge, queue = staged
    # 内部ログは帯を跨いでも最低優先度。通常候補が1件でもあれば後回し。
    return edge, sorted(queue, key=lambda pair:
        bool(pair[1].get("internal_log")))

def snapshot_coverage(snapshot):
    """取得範囲明示。範囲外の古さは『候補なし』と区別不可。"""
    scope = (snapshot or {}).get("fetch_scope") or {}
    messages = (snapshot or {}).get("messages", [])
    stamps = sorted(str(m["timestamp"]) for m in messages
                    if m.get("timestamp"))
    out = {"message_count": len(messages),
      "oldest_message_at": scope.get("oldest_message_at")
        or (stamps[0] if stamps else None),
      "newest_message_at": scope.get("newest_message_at")
        or (stamps[-1] if stamps else None)}
    for key, skey in (("per_channel_limit", "reply_limit_per_channel"),
        ("mention_scan_limit", "mention_scan_limit_per_channel"),
        ("truncated_channels", "truncated_channels"),
        ("retention_snapshots", "retention_snapshots")):
        out[key] = scope.get(skey)
    out["longterm_scope"] = scope.get("longterm_scope") or (
        "snapshot保持範囲内の候補のみ。取得上限より古い履歴は"
        "未取得であり長期候補なしとは判定しない")
    return out

def annotate_forward_target(target, config, kind=None, component=None):
    route = components.transfer_route(
        target, config, kind, component, is_content_less(target))
    target["transfer"] = route
    if route["required"]:
        target["forward_to_channel_id"] = route["destination_channel_id"]
    if route["suppress_forward_fallback"]:
        target["suppress_forward_fallback"] = True
    return target

def _recent_random_posts(ledger, count=20):
    posts = [
        p for p in (ledger or {}).get("posts", [])
        if p.get("kind", "reply") == "reply"
        and p.get("reason") == "random" and not p.get("resend")]
    posts.sort(key=lambda p: str(p.get("posted_at") or ""))
    return list(reversed(posts[-count:]))

def diversify_queue(queue, ledger, snapshot_by_id):
    if len(queue) < 2:
        return queue
    chan_counts = {}
    author_counts = {}
    for post in _recent_random_posts(ledger, count=20):
        target = snapshot_by_id.get(
            str(post.get("target_message_id") or "")) or {}
        home = str(post.get("target_channel_id")
                   or target.get("parent_id")
                   or target.get("channel_id")
                   or post.get("channel_id") or "")
        if home:
            chan_counts[home] = chan_counts.get(home, 0) + 1
        author = str(target.get("author_id") or "")
        if author:
            author_counts[author] = author_counts.get(author, 0) + 1
    if not chan_counts and not author_counts:
        return queue

    def key(pair):
        ts, msg = pair
        home = str(msg.get("parent_id") if msg.get("is_thread")
                   else msg.get("channel_id") or "")
        return (bool(msg.get("internal_log")), chan_counts.get(home, 0),
                author_counts.get(str(msg.get("author_id") or ""), 0),
                ts, str(msg.get("id") or ""))

    return sorted(queue, key=key)

# DBSレーンは経路ごとに3（直近プライマリ3/フォールバック3/応答3）。
# 同一レーン内は1つずつ連鎖、レーン間は並列。同一対象の二重選出は
# claim/exactly-onceで防ぎ、レーンを単一ロックで塞がない。
WAKE_TARGET_MAX = components.DBS_LANES
WORKER_CONTRACT = {
    "max_targets": WAKE_TARGET_MAX,
    "dbs_lanes": WAKE_TARGET_MAX,
    "independent_packets": True,
    "per_target_recheck": ["cap", "consecutive", "claim"],
    "response_immediate": True,
}

def _wake_targets(queue, component, count, snapshot_by_id, config,
                  api_label=None, now=None):
    # レーン数分を同時選出。同一宛先は連続制限で同時投稿できない
    # ため宛先重複分は残ダイジェストへ回し、他宛先を繰り上げる。
    targets, contexts, dests, skipped = [], [], set(), []
    limit = max(0, min(WAKE_TARGET_MAX, count))
    for item in queue:
        msg = item[1] if isinstance(item, tuple) else item
        if len(targets) >= limit:
            skipped.append(msg)
            continue
        target, ctx = with_context(snapshot_by_id, msg)
        annotate_forward_target(target, config, component=component)
        dest = str(target.get("forward_to_channel_id")
                   or target.get("channel_id") or "")
        if dest in dests:
            skipped.append(msg)
            continue
        dests.add(dest)
        target["component"] = component
        target["api_label"] = api_label or components.random_band_label(
            components._digest_age_hours(msg, now)) or (
            third_structure.LABEL_BY_COMPONENT.get(component)
            if third_structure else None)
        target["dbs_lane"] = len(targets) + 1
        if components.has_lowest_priority_tag(msg):
            target["internal_log"] = True
            target["tags"] = components.digest_tags(msg)
        targets.append(target)
        contexts.append(ctx)
    return targets, contexts, skipped

def _band_order(rng, candidates, component, now):
    """定期/長期: 最新帯優先・帯内ランダムの全量順序と先頭帯edge。
    旧帯巡回・古い順は2026-12-11是正で最新順へ置換。残りは
    ストック連鎖で全て選出できる。"""
    if component == "periodic":
        msgs = [m for _ts, m in candidates
                if 3 <= (components._digest_age_hours(m, now)
                         or -1) < 168]
        edges = [3, 6, 12, 24, 72, 168]
    else:
        msgs = [m for _ts, m in candidates
                if (components._digest_age_hours(m, now)
                    or -1) >= 168]
        edges = [168, 720, 2160, 4320, 8760, 26280, 43800, 87600]
    if not msgs:
        return [], None
    order, _blocked = components.random_digest_order(rng, msgs, now)
    age = components._digest_age_hours(order[0], now)
    edge = next((e for e in edges if age is not None and age < e),
                edges[-1])
    return order, edge

def _timed_digest(by_id,targets,timing):
    if not third_structure or not targets:return None
    d=third_structure.build_digest(by_id,targets[0])
    if timing:timing.mark("context")
    return d
def decide(snapshot, ledger, config, now, rng, probability,
           excluded_ids=None, selection_mode="all",timing=None,
           preferred_target_id=None, lanes=WAKE_TARGET_MAX):
    limits = dict(DEFAULT_LIMITS)
    limits.update(config.get("limits", {}))
    if probability is not None:
        limits["random_probability"] = probability
    try:
        recent_window = float(limits.get("recent_window_hours", 3))
    except (TypeError, ValueError):
        recent_window = 3
    try:
        max_simultaneous = int(
            limits.get("recent_max_simultaneous_replies", 1))
    except (TypeError, ValueError):
        max_simultaneous = 1
    try:
        lanes = max(0, min(WAKE_TARGET_MAX, int(lanes)))
    except (TypeError, ValueError):
        lanes = WAKE_TARGET_MAX
    max_simultaneous = lanes
    stock_order = []  # 残ダイジェスト（最新帯順・帯内ランダム順）

    _internal_ids={str(m.get("id")) for m in snapshot.get("messages",[])
        if components.is_internal_log_message(m,_ml_crew_role_id(config))}
    cap_counts = cap_accounting.random_posts_last_hour_by_component(
        ledger, now, _internal_ids)
    last_random_time = cap_accounting.last_counted_random_time(
        ledger, _internal_ids)
    cooldown_active = (
        limits["cooldown_minutes"] > 0
        and last_random_time is not None
        and last_random_time >= now - timedelta(
            minutes=limits["cooldown_minutes"])
    )
    bot_id = str(config.get("bot_application_id")
                 or snapshot.get("bot_application_id") or "")
    candidates, kinds, snapshot_by_id, stages, _channel_states = \
        collect_candidates(
            snapshot, ledger, config, limits, now,
            excluded_ids=excluded_ids,
            max_age_hours=(float("inf")
                           if selection_mode == "longterm"
                           else None),timing=timing)
    blocked_candidates = [
        (ts, msg) for ts, msg in candidates
        if msg.get("consecutive_blocked")]
    random_candidates = [
        (ts, msg) for ts, msg in candidates
        if str(msg.get("id")) not in kinds
        and not msg.get("consecutive_blocked")
    ]
    if selection_mode in ("periodic", "longterm", "response"):
        pool = []
    else:
        # 最直近(5分以内)+直近(5分-3h)全量。帯分けはランダム
        # コンポーネント側で最新帯優先・帯内ランダムに配る。
        pool = components.recent_pool(
            random_candidates, recent_window, now)
    recent_stats = {
        "pool": len(pool),
        "window_hours": recent_window,
        "max_simultaneous_replies": max_simultaneous,
    }

    def result(decision, reason, component=None, stage_hours=None,
               target=None, context=None, targets=None,
               contexts=None, mention_kind_value=None,
               dengon_flag_ids=None, api_label_value=None,
               transfer_required=False,
               suppress_forward_fallback=False):
        if decision == "none" and blocked_candidates \
                and reason.startswith("no_"):
            # blocked候補残存時は候補ゼロではない。投稿fallback不可。
            reason = "consecutive_blocked"
        if targets is None:
            targets = [target] if target else []
        if contexts is None:
            contexts = [context] if context else []
        for i, t in enumerate(targets):
            t.setdefault("dbs_lane", i + 1)
            if api_label_value and not t.get("api_label"):
                t["api_label"] = api_label_value
        _label = api_label_value or (
            third_structure.LABEL_BY_COMPONENT.get(component)
            if third_structure and component else None)
        _regression = (
            components.fast_regression(len(blocked_candidates), _label)
            if decision == "none" and (
                reason.startswith("no_")
                or reason == "consecutive_blocked") else None)
        return {
            "decision": decision,
            "reason": reason,
            "component": component,
            "mention_kind": mention_kind_value,
            "dengon_flags": dengon_flag_ids or [],
            "stage_hours": stage_hours,
            "target": targets[0] if targets else None,
            "targets": targets,
            "context": contexts[0] if contexts else None,
            "contexts": contexts,
            "transfer_required": transfer_required,
            "suppress_forward_fallback": suppress_forward_fallback,
            "cap_counts": cap_counts,
            "snapshot_coverage": snapshot_coverage(snapshot),
            "recent": recent_stats,
            "api_label": api_label_value or (
                "投稿" if (decision == "none" and reason in (
                    "no_candidates", "no_recent_candidates",
                    "no_periodic_candidates",
                    "no_longterm_candidates"))
                else third_structure.LABEL_BY_COMPONENT.get(component)
                if third_structure and component else None),
            "digest": _timed_digest(snapshot_by_id,targets,timing),
            "digests": [
                _timed_digest(snapshot_by_id, [t], None)
                for t in targets],
            "dbs_lanes": lanes,
            "remaining_digests": bool(stock_order),
            # 候補ストック: 残ダイジェストを最新帯順のまま保持し、
            # レーンが空くたび再取得・再抽出なしに次を1つ選出する。
            # blockedは入れない（snapshot側で残存可視化・解除で復帰）。
            "candidate_stock": [
                {"target_id": str(m.get("id")),
                 "channel_id": str(m.get("channel_id") or ""),
                 "timestamp": m.get("timestamp"),
                 "api_label": components.random_band_label(
                     components._digest_age_hours(m, now)),
                 "tags": components.digest_tags(m),
                 "digest": _timed_digest(snapshot_by_id, [m], None)}
                for m in stock_order
                if str(m.get("id")) not in
                {str(t.get("id")) for t in targets}][:20]
            if component in ("recent", "periodic", "longterm")
            else [],
            "acquisition_regression": _regression,
            # 候補なし（exhausted証拠あり・blocked無し）はAPI
            # フォールバック送信で「投稿」へ転送し、その回の
            # 返信・応答基盤を終了する。
            "api_fallback_transfer": (
                {"to_api_label": "投稿", "end_round": True}
                if decision == "none" and reason in (
                    "no_candidates", "no_recent_candidates",
                    "no_periodic_candidates",
                    "no_longterm_candidates")
                and not blocked_candidates
                and isinstance(snapshot.get("acquisition"), dict)
                and all((snapshot["acquisition"].get(b) or {}).get(
                    "exhausted") is True
                    for b in ("periodic", "longterm"))
                else None),
            "blocked_candidates": [
                {"target_id": str(m.get("id")),
                 "channel_id": str(m.get("channel_id") or ""),
                 "timestamp": m.get("timestamp")}
                # 直近滞留を先頭へ（古いblockedで埋もれさせない）
                for _ts, m in sorted(blocked_candidates,
                    key=lambda p: (p[0], str(p[1].get("id"))),
                    reverse=True)][:20],
            "worker_contract": (WORKER_CONTRACT
                                if decision == "reply" else None),
            # 投稿fallbackはbeforeを尽くした証拠(exhausted)がある
            # 時だけ。snapshotに取得証拠があればここでも機械判定し、
            # blocked残存時はreason変換で既に不可。証拠が無い
            # 経路は下流(gateway/recent_decision)のexhausted照合必須。
            "fallback_post": decision == "none" and reason in (
                "no_candidates", "no_recent_candidates",
                "no_periodic_candidates",
                "no_longterm_candidates") and not (
                isinstance(snapshot.get("acquisition"), dict)
                and not all(
                    (snapshot["acquisition"].get(b) or {}).get(
                        "exhausted") is True
                    for b in ("periodic", "longterm"))),
            # phase_s転送: decision→decision.json→hook wake payload。
            **({"phase_ms": timing.summary()["phase_ms"],
                "phase_s": timing.summary()["phase_s"]}
               if timing else {}),
        }

    if timing:timing.mark("decision")
    if not candidates:
        return result("none", "no_candidates")

    if selection_mode in ("all", "primary", "response"):
        # 応答はランダム選出せずそのまま通過し、応答3レーンへ
        # 1つずつ配る（伝言/任意行動を先頭に既存順を維持）。
        # 復活候補(返信済/却下済ml-crewの再投入)が最古順で
        # 全レーンを塞ぎ新規メンションが飢餓した(2026-12-13
        # 01:34/01:38実測)。未処理を先に、復活分は後回し。
        _done = ({str(x) for x in
                  (ledger or {}).get("replied_message_ids") or []}
                 | {str(x) for x in
                    (ledger or {}).get("rejected_message_ids")
                    or []})
        _resp_key = lambda p: (
            str(p[1].get("id")) != str(preferred_target_id or ""),
            str(p[1].get("id")) in _done,
            p[0], str(p[1].get("id")))
        dengons = sorted(
            ((ts, msg) for ts, msg in candidates
             if kinds.get(str(msg.get("id"))) in (
                 "dengon_ack", "action_request")), key=_resp_key)
        mentions = sorted(
            ((ts, msg) for ts, msg in candidates
             if kinds.get(str(msg.get("id"))) not in (
                 "dengon_ack", "action_request")
             and str(msg.get("id")) in kinds), key=_resp_key)
        queue = dengons + mentions
        if queue:
            targets, contexts = [], []
            for ts, chosen in queue[:lanes]:
                kind = kinds[str(chosen.get("id"))]
                target, ctx = with_context(snapshot_by_id, chosen)
                annotate_forward_target(
                    target, config, kind, "response")
                target["component"] = "response"
                target["dbs_lane"] = len(targets) + 1
                if kind in ("dengon_ack", "action_request"):
                    target["api_label"] = "応答"
                    target["dengon_ack"] = kind == "dengon_ack"
                else:
                    _prev = max(
                        (m for m in snapshot_by_id.values()
                         if str(m.get("channel_id") or "")
                         == str(chosen.get("channel_id") or "")
                         and str(m.get("timestamp") or "")
                         < str(chosen.get("timestamp") or "")),
                        key=lambda m: str(m.get("timestamp") or ""),
                        default=None)
                    detect = components.flagless_response_detect(
                        chosen, bot_id, _ml_crew_role_id(config),
                        previous_message=_prev)
                    target["api_label"] = (
                        detect.get("api_label") or "応答")
                    target["flagless_classification"] = (
                        detect.get("classification"))
                    target["llm_review_required"] = bool(
                        detect.get("llm_review_required"))
                    target["reply_to_bot"] = kind == "reply_to_bot"
                    target["reply_to_note"] = kind == "reply_to_note"
                    if kind in ("pin_to_bot", "pin_to_note"):
                        target["pin_to_bot"] = kind == "pin_to_bot"
                        target["pin_to_note"] = kind == "pin_to_note"
                        target["pin_to_transfer"] = str(
                            chosen.get("referenced_message_id")
                            or "") in transfer_post_ids(ledger)
                        target["pinned_message_id"] = (
                            str(chosen.get("referenced_message_id")
                                or "") or None)
                        target["pinner_id"] = str(
                            chosen.get("author_id") or "")
                        target["pinner_name"] = (
                            chosen.get("author_name") or "")
                    target["reply_to_webhook"] = bool(
                        target.get("reply_to_webhook")
                        or kind == "reply_to_webhook")
                    target["reply_to_news_webhook"] = bool(
                        target.get("reply_to_news_webhook")
                        or kind == "reply_to_webhook")
                target["dengon_flags"] = dengon_flags(chosen)
                target["voluntary_action"] = voluntary_action.route(
                    chosen.get("content"), target["dengon_flags"],
                    context=_action_context(chosen))
                targets.append(target)
                contexts.append(ctx)
            stock_order = [m for _ts, m in queue[lanes:]]
            first = targets[0]
            return result(
                "reply",
                kinds[str(queue[0][1].get("id"))]
                if kinds[str(queue[0][1].get("id"))] in (
                    "dengon_ack", "action_request") else "mention",
                component="response",
                stage_hours=_stage_of(queue[0][0], stages, now),
                targets=targets, contexts=contexts,
                mention_kind_value=kinds[str(queue[0][1].get("id"))],
                dengon_flag_ids=first["dengon_flags"],
                api_label_value=first.get("api_label") or "応答",
                transfer_required=bool(
                    (first.get("transfer") or {}).get("required")),
                suppress_forward_fallback=bool(
                    (first.get("transfer") or {}).get(
                        "suppress_forward_fallback")))

    if selection_mode == "response":
        return result("none", "no_candidates", component="response")
    if not random_candidates:
        return result("none", "no_candidates")
    if cooldown_active:
        return result("none", "cooldown")
    b2caps = cap_accounting.cap_status_b2(ledger, now, limits, _internal_ids)
    pl_room = b2caps["periodic_longterm_room"]
    if b2caps["longterm_blocked"] and selection_mode == "longterm":
        return result("none", "hourly_cap", component="longterm")
    # 合算安全capで最直近を止めない。レーン別roomで判定する。

    if pool and not b2caps["recent_blocked"]:
        count = min(lanes, b2caps["recent_room"])
        if count <= 0:
            return result("none", "hourly_cap", component="recent",
                          stage_hours=recent_window)
        # 最新帯（最直近→直近）優先・帯内ランダムでレーン数分。
        sel = components.random_select_digests(
            rng, pool, lanes=count,
            probability=limits["random_probability"], now=now)
        if not sel["passed"]:
            stock_order = sel["remaining"]
            return result("none", "random_gate", component="recent",
                          stage_hours=recent_window)
        order = sel["selected"] + sel["remaining"]
        targets, contexts, skipped = _wake_targets(
            order, "recent", count, snapshot_by_id, config, now=now)
        stock_order = skipped
        if not targets:
            return result("none", "no_recent_candidates",
                          component="recent",
                          stage_hours=recent_window)
        return result(
            "reply", "random", component="recent",
            stage_hours=recent_window,
            targets=targets, contexts=contexts,
            api_label_value=targets[0].get("api_label"))

    if selection_mode == "recent":
        if pool:
            return result("none", "hourly_cap", component="recent",
                          stage_hours=recent_window)
        return result("none", "no_recent_candidates",
                      component="recent",
                      stage_hours=recent_window)

    def _band_reply(component):
        order, edge = _band_order(
            rng, random_candidates, component, now)
        if not order:
            return None
        if not components.random_gate(
                rng, limits["random_probability"]):
            return result("none", "random_gate",
                          component=component, stage_hours=edge)
        # DBS worker pool: 定期1/長期1（応答3/直近各3と分離）。
        count = min(1, b2caps[component + "_room"])
        if count <= 0:
            return result("none", "hourly_cap",
                          component=component, stage_hours=edge)
        targets, contexts, skipped = _wake_targets(
            order, component, count, snapshot_by_id, config,
            api_label="定期" if component == "periodic" else "長期",
            now=now)
        stock_order[:] = skipped
        return result(
            "reply", "random", component=component,
            stage_hours=edge, targets=targets, contexts=contexts,
            api_label_value="定期" if component == "periodic"
            else "長期")

    if selection_mode == "longterm":
        if b2caps["longterm_blocked"]:
            return result("none", "hourly_cap",
                          component="longterm")
        return _band_reply("longterm") or result(
            "none", "no_longterm_candidates", component="longterm")

    if selection_mode == "periodic":
        if b2caps["periodic_blocked"]:
            return result("none", "hourly_cap",
                          component="periodic")
        return _band_reply("periodic") or result(
            "none", "no_candidates", component="periodic")

    # all: 直近枯渇後は定期→長期の最新帯から選出。
    if not b2caps["periodic_blocked"]:
        reply = _band_reply("periodic")
        if reply:
            return reply
    if pool:
        return result("none", "hourly_cap", component="recent",
                      stage_hours=recent_window)
    if not b2caps["longterm_blocked"]:
        reply = _band_reply("longterm")
        if reply:
            return reply
    return result("none", "no_candidates")

BRIEF_TARGET_KEYS = (
    "id", "channel_id", "channel_name", "author_id", "author_name",
    "author_bot", "timestamp", "mentions_bot", "reply_to_bot",
    "reply_to_note", "reply_to_webhook", "reply_to_news_webhook",
    "message_type", "pin_to_bot", "pin_to_note",
    "pinned_message_id", "pinner_id", "pinner_name",
    "referenced_webhook_id", "reply_ping",
    "referenced_message_id", "is_thread",
    "parent_id", "parent_name", "scope", "webhook_id", "component", "api_label", "dbs_lane",
    "forward_to_channel_id", "transfer", "internal_log",
    "attachment_count", "embed_count", "sticker_count", "has_poll",
    "component_count",
    "attachments",
)

def brief_result(result):
    out = dict(result)

    def brief_target(target):
        return components.metadata_projection(
            target, keys=BRIEF_TARGET_KEYS) if target else None

    def brief_context(ctx):
        if not ctx:
            return None
        ref = ctx.get("referenced_message")
        return {
            "referenced_message_id": (
                str(ref.get("id")) if ref
                else ctx.get("referenced_message_id")),
            "resolved": bool(ref),
        }

    def brief_digest(digest):
        if not digest:
            return digest
        return {
            "candidate_id": digest.get("candidate_id"),
            "message_ids": digest.get("message_ids", []),
        }

    # briefはmetadata-only: digest/digests/candidate_stock内の
    # 本文(content)も落とす（単数digestだけ落として複数側から
    # 漏れる再発を断つ）。
    out["digest"] = brief_digest(out.get("digest"))
    out["digests"] = [brief_digest(d)
                      for d in out.get("digests") or []]
    out["candidate_stock"] = [
        {**item, "digest": brief_digest(item.get("digest"))}
        for item in out.get("candidate_stock") or []]
    out["target"] = brief_target(out.get("target"))
    out["targets"] = [brief_target(t)
                      for t in out.get("targets") or []]
    out["context"] = brief_context(out.get("context"))
    out["contexts"] = [brief_context(c)
                       for c in out.get("contexts") or []]
    return out

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--now", default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--random-probability", type=float, default=None)
    parser.add_argument(
        "--selection-mode",
        choices=("all", "primary", "response", "recent", "periodic", "longterm"),
        default="all",
        help="primary = response + recent; response = "
             "response only; recent = recent pool only; periodic = periodic age bands only (youngest "
             "non-empty age band from periodic_band_edges_hours, "
             "oldest first within the band; no response/recent); "
             "longterm = 1-week-plus stages only")
    parser.add_argument("--brief", action="store_true",
                        help="metadata-only output (no message text)")
    parser.add_argument(
        "--exclude-ids", default="",
        help="comma-separated candidate ids rejected earlier in "
             "this judge phase (judgment/rejection loop; per-run "
             "only, never written to the ledger)")
    args = parser.parse_args()

    snapshot = load_json(args.snapshot)
    ledger = load_json(args.ledger)
    config = load_json(args.config) if args.config else {
        "bot_application_id": snapshot.get("bot_application_id", ""),
        "channels": [],
        "limits": {},
    }
    if not config.get("channels"):
        seen = []
        for msg in snapshot.get("messages", []):
            cid = str(msg.get("channel_id"))
            if cid not in seen:
                seen.append(cid)
        config["channels"] = [{"id": cid} for cid in seen]

    now = parse_ts(args.now) if args.now else datetime.now(timezone.utc)
    rng = random.Random(args.seed)
    excluded_ids = [x.strip() for x in args.exclude_ids.split(",")
                    if x.strip()]
    result = decide(
        snapshot, ledger, config, now, rng, args.random_probability,
        excluded_ids=excluded_ids,
        selection_mode=args.selection_mode,
        timing=phase_timing.Trace(module="select_target",
                                  process="decision")
    )
    if args.brief:
        result = brief_result(result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

if __name__ == "__main__":
    sys.exit(main())
