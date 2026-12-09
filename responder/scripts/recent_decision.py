#!/usr/bin/env python3
"""Recent/periodic/longterm decisions; no LLM text."""
import argparse
import hashlib
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import components  # noqa: E402
import dengon  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.environ.get("RESPONDER_REPO") or os.path.join(HERE, "..", ".."))
SELECT = os.path.join(HERE, "select_target.py")

TARGET_KEYS = ("id", "channel_id", "channel_name", "author_id",
               "author_name", "timestamp",
               # Image descriptors (metadata, not text): the woken
               # judge needs them to download and view an image
               # post before reacting (spec 2026-12-06 23:49 JST).
               "attachments",
               # 日記！ forwarded reply landing channel (spec
               # 2026-12-07 03:29 JST): the woken judge must queue
               # the reply via make_outbox --forward-to-channel-id.
               "forward_to_channel_id", "component")


def _selection_proc(snapshot, ledger, config, mode):
    return subprocess.run(
        [sys.executable, SELECT,
         "--snapshot", snapshot,
         "--ledger", ledger,
         "--config", config,
         "--selection-mode", mode,
         "--brief"],
        capture_output=True, text=True)




def run_selections(snapshot, ledger, config, modes):
    """Modes parallel (recent unblocked); failure exits
    before any decision write, as sequential did."""
    with ThreadPoolExecutor(max_workers=len(modes) + 1) as pool:
        futures = {mode: pool.submit(
            _selection_proc, snapshot, ledger, config, mode)
            for mode in modes}
        # Read-only due check rides the same pool.
        due_future = pool.submit(
            dengon_broadcast_due, snapshot)
        procs = {mode: fut.result()
                 for mode, fut in futures.items()}
        broadcast_due = due_future.result()
    results = {}
    for mode in modes:
        proc = procs[mode]
        if proc.returncode != 0:
            sys.stderr.write(proc.stderr)
            raise SystemExit(proc.returncode or 1)
        results[mode] = json.loads(proc.stdout)
    return results, broadcast_due


GENERATOR_VERSION = "b2-2026-12-09"


def _code_stamp():
    """生成コードのバージョン印（public/privateドリフト機械検出）。"""
    digest = hashlib.sha256()
    for name in ("select_target.py", "third_structure.py",
                 "cap_accounting.py", "components.py",
                 "dengon.py", "recent_decision.py"):
        path = os.path.join(HERE, name)
        if os.path.exists(path):
            with open(path, "rb") as fh:
                digest.update(fh.read())
    return {"version": GENERATOR_VERSION,
            "code_sha256": digest.hexdigest(),
            "generated_at": datetime.now(timezone.utc).isoformat()}


def dengon_broadcast_due(snapshot, repo=REPO, now=None):
    """みんな宛て伝言の期限を decision 生成時点で機械判定する。"""
    try:
        result = dengon.broadcast_due(
            repo, snapshot=snapshot, now=now)
    except Exception as exc:  # noqa: BLE001
        print(f"dengon broadcast due check failed: {exc!r}",
              file=sys.stderr)
        return []
    return result.get("due") or []


def decision_record(snapshot, result, fallback_allowed=True,
                    dengon_due=None):
    targets = result.get("targets") or (
        [result["target"]] if result.get("target") else [])
    # Wake aggregation cap: random targets max 3/wake;
    # response triggers are single + immediate by construction.
    if result.get("component") != "response":
        targets = targets[:3]
    brief_targets = [
        {k: t.get(k) for k in TARGET_KEYS} for t in targets]
    fallback = bool(result.get("fallback_post")) and fallback_allowed
    return {
        "version": 1,
        "snapshot": os.path.basename(snapshot),
        "decision": result.get("decision"),
        "reason": result.get("reason"),
        "component": result.get("component"),
        "mention_kind": result.get("mention_kind"),
        "stage_hours": result.get("stage_hours"),
        "target": brief_targets[0] if brief_targets else None,
        "targets": brief_targets,
        "transfer_required": bool(result.get("transfer_required")),
        "suppress_forward_fallback": bool(
            result.get("suppress_forward_fallback")),
        "worker_contract": result.get("worker_contract"),
        "cap_counts": result.get("cap_counts"),
        "recent": result.get("recent"),
        # B2: 候補なし→APIラベル「投稿」をDBSへ。調停により
        # 全モード合算で候補ゼロのときだけ1回発火する。
        "api_label": "投稿" if fallback else result.get("api_label"),
        "digest": result.get("digest"),
        "remaining_digests": bool(result.get("remaining_digests")),
        "fallback_post": fallback,
        # 伝言ブロードキャスト期限（recent decision のみ）。
        # hook はこの有無を wake 条件に含めるため、返信候補
        # ゼロ・VC参加だけの時でも初回／リマインドが届く。
        "dengon_broadcast_due": dengon_due or [],
        "generator": _code_stamp(),
    }


def write_decision(path, decision):
    text = json.dumps(decision, ensure_ascii=False, separators=(",", ":"),
                      sort_keys=True) + "\n"
    existing = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            existing = fh.read()
    if existing != text:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
        print(f"{os.path.basename(os.path.dirname(path))}"
              "/decision.json updated")
    else:
        print(f"{os.path.basename(os.path.dirname(path))}"
              "/decision.json unchanged")
    print(json.dumps(decision, ensure_ascii=False))


def record_nonhuman_rejections(snapshot_path, ledger_path,
                               config_path):
    """B2人間抽出: 非人間を却下台帳へ記録する（範囲は裁量決定
    2026-12-08 06:57 JST、components.nonhuman_rejection_ids）。
    台帳ファイルへ追記のみ・重複なし。変更が無ければ書かない。
    commit-back は workflow の git add が台帳を含む。"""
    try:
        with open(snapshot_path, encoding="utf-8") as fh:
            snapshot = json.load(fh)
        with open(config_path, encoding="utf-8") as fh:
            config = json.load(fh)
        with open(ledger_path, encoding="utf-8") as fh:
            ledger = json.load(fh)
    except (OSError, ValueError):
        return 0
    ids = components.nonhuman_rejection_ids(
        snapshot.get("messages", []),
        config.get("bot_application_id", ""),
        {str(c["id"]) for c in config.get("channels", [])})
    rejected = ledger.setdefault("rejected_message_ids", [])
    known = {str(x) for x in rejected}
    added = [i for i in ids if i not in known]
    if not added:
        return 0
    rejected.extend(added)
    tmp = ledger_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(ledger, fh, ensure_ascii=False, separators=(",", ":"),
                  sort_keys=True)
        fh.write("\n")
    os.replace(tmp, ledger_path)
    print(f"rejected ledger: +{len(added)} non-human ids")
    return len(added)



def queue_voice_greetings(snapshot_path, ledger_path, config_path,
                          repo=REPO, now=None):
    """voice-log参加イベントを既存outboxへ挨拶として積む。"""
    try:
        with open(snapshot_path, encoding="utf-8") as fh:
            snapshot = json.load(fh)
        with open(config_path, encoding="utf-8") as fh:
            config = json.load(fh)
        with open(ledger_path, encoding="utf-8") as fh:
            ledger = json.load(fh)
    except (OSError, ValueError):
        return 0
    now = now or datetime.now(timezone.utc)
    out_dir = os.path.join(repo, "responder", "outbox")
    queued_participants = set()
    if os.path.isdir(out_dir):
        for name in os.listdir(out_dir):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(out_dir, name),
                          encoding="utf-8") as fh:
                    item = json.load(fh)
            except (OSError, ValueError):
                continue
            if item.get("vc_participant_id"):
                queued_participants.add(
                    str(item["vc_participant_id"]))
    events = components.voice_join_events(
        snapshot, config, ledger, now,
        queued_participant_ids=queued_participants)
    queued = 0
    os.makedirs(out_dir, exist_ok=True)
    for event in events:
        item = {
            "kind": "reply",
            "dedupe_key": f"reply:{event['event_id']}",
            "target_message_id": event["event_id"],
            "channel_id": event["channel_id"],
            "content": components.voice_greeting_text(event),
            "reason": "random",
            "component": "post",
            "exempt_kind": "vc_greeting",
            "cap_exempt": True,
            "consecutive_exempt": True,
            "created_at": now.isoformat(),
            "vc_participant_id": event["participant_id"],
            "vc_participant_name": event["participant_name"],
            "vc_event_message_id": event["message_id"],
            "vc_event_at": event["event_at"],
        }
        path = os.path.join(
            out_dir, f"reply-{event['event_id']}.json")
        try:
            with open(path, "x", encoding="utf-8") as fh:
                json.dump(item, fh, ensure_ascii=False, separators=(",", ":"))
                fh.write("\n")
        except FileExistsError:
            continue
        _record_greeting(repo, item, event, now)
        queued += 1
        print(f"voice greeting queued: {event['participant_name']} "
              f"({event['event_id']})")
    return queued


def _record_greeting(repo, item, event, now):
    path = os.path.join(repo, "responder", "state",
                        "vocabulary_usage.json")
    try:
        usage = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        usage = []
    expr = item["content"].replace(
        event["participant_name"], "{name}", 1)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    usage.append({"expression": expr,
                  "category": "VC挨拶-参加",
                  "channel_id": event["channel_id"],
                  "at": now.isoformat()})
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(usage[-1000:], fh, ensure_ascii=False, separators=(",", ":"))
        fh.write("\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--ledger", default=os.path.join(
        REPO, "responder", "state", "ledger.json"))
    parser.add_argument("--config", default=os.path.join(
        REPO, "responder", "config.json"))
    parser.add_argument("--output", default=os.path.join(
        REPO, "responder", "recent", "decision.json"))
    parser.add_argument("--periodic-output", default=os.path.join(
        REPO, "responder", "periodic", "decision.json"))
    parser.add_argument("--longterm-output", default=os.path.join(
        REPO, "responder", "longterm", "decision.json"))
    args = parser.parse_args()

    record_nonhuman_rejections(args.snapshot, args.ledger,
                               args.config)
    queue_voice_greetings(args.snapshot, args.ledger, args.config)
    results, broadcast_due = run_selections(
        args.snapshot, args.ledger, args.config,
        ("recent", "periodic", "longterm"))
    # 調停: 投稿フォールバックは全モード合算で候補ゼロのとき
    # だけ、recent decision に1回だけ付ける。
    any_candidate = any(
        r.get("decision") == "reply" or r.get("targets")
        or r.get("target") for r in results.values())
    all_fallback = all(r.get("fallback_post")
                       for r in results.values())
    for mode, output in (("recent", args.output),
                         ("periodic", args.periodic_output),
                         ("longterm", args.longterm_output)):
        write_decision(output, decision_record(
            args.snapshot, results[mode],
            fallback_allowed=(mode == "recent" and all_fallback
                              and not any_candidate),
            dengon_due=(broadcast_due if mode == "recent"
                        else None)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
