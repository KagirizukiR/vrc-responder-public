#!/usr/bin/env python3
"""GitHub Actions side: recent + periodic + longterm decisions.

Runs select_target.py in --selection-mode recent (response
triggers + recent window pool) and --selection-mode periodic
(age bands from 3h), brief mode, and writes
responder/recent/decision.json and
responder/periodic/decision.json and (長期コンポーネント,
2026-12-07 21:57 JST) --selection-mode longterm writing
responder/longterm/decision.json. Pure set operations on the
snapshot and the ledger -- no LLM, no reply text is created
here. The VM hooks only watch the decision files and wake an
LLM when one carries an un-woken decision=reply.

Periodic selection moved onto this same base on 2026-12-07
21:54 JST (あ〜る): VM hook poll 3min -> public workflow fetch
+ decision computation -> VM worker wake, exactly like recent.
The old VM-side 10-minute mechanical selection is abolished.
"""
import argparse
import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import components  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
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
               "forward_to_channel_id")


def run_selection(snapshot, ledger, config, mode):
    proc = subprocess.run(
        [sys.executable, SELECT,
         "--snapshot", snapshot,
         "--ledger", ledger,
         "--config", config,
         "--selection-mode", mode,
         "--brief"],
        capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise SystemExit(proc.returncode or 1)
    return json.loads(proc.stdout)


GENERATOR_VERSION = "b2-2026-12-08"


def _code_stamp():
    """生成コードのバージョン印（public/privateドリフト機械検出）。"""
    digest = hashlib.sha256()
    for name in ("select_target.py", "third_structure.py",
                 "cap_accounting.py", "components.py",
                 "recent_decision.py"):
        path = os.path.join(HERE, name)
        if os.path.exists(path):
            with open(path, "rb") as fh:
                digest.update(fh.read())
    return {"version": GENERATOR_VERSION,
            "code_sha256": digest.hexdigest(),
            "generated_at": datetime.now(timezone.utc).isoformat()}


def decision_record(snapshot, result, fallback_allowed=True):
    targets = result.get("targets") or (
        [result["target"]] if result.get("target") else [])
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
        "cap_counts": result.get("cap_counts"),
        "recent": result.get("recent"),
        # B2: 候補なし→APIラベル「投稿」をDBSへ。調停により
        # 全モード合算で候補ゼロのときだけ1回発火する。
        "api_label": "投稿" if fallback else result.get("api_label"),
        "digest": result.get("digest"),
        "remaining_digests": bool(result.get("remaining_digests")),
        "fallback_post": fallback,
        "generator": _code_stamp(),
    }


def write_decision(path, decision):
    text = json.dumps(decision, ensure_ascii=False, indent=2,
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
        json.dump(ledger, fh, ensure_ascii=False, indent=2,
                  sort_keys=True)
        fh.write("\n")
    os.replace(tmp, ledger_path)
    print(f"rejected ledger: +{len(added)} non-human ids")
    return len(added)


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
    results = {}
    for mode in ("recent", "periodic", "longterm"):
        results[mode] = run_selection(
            args.snapshot, args.ledger, args.config, mode)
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
                              and not any_candidate)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
