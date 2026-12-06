#!/usr/bin/env python3
"""GitHub Actions side: recent-component decision for the responder.

Runs select_target.py in --selection-mode recent (response triggers +
truly-new recent candidates only; NO periodic fallback), brief mode,
and writes responder/recent/decision.json. Pure set operations on the
snapshot, the ledger and the recent metadata log -- no LLM, no reply
text is created here. The VM hook only watches decision.json and wakes
an LLM when it carries an un-woken decision=reply.
"""
import argparse
import json
import os
import subprocess
import sys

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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--ledger", default=os.path.join(
        REPO, "responder", "state", "ledger.json"))
    parser.add_argument("--config", default=os.path.join(
        REPO, "responder", "config.json"))
    parser.add_argument("--recent-log", default=os.path.join(
        REPO, "responder", "recent", "metadata_log.json"))
    parser.add_argument("--output", default=os.path.join(
        REPO, "responder", "recent", "decision.json"))
    args = parser.parse_args()

    proc = subprocess.run(
        [sys.executable, SELECT,
         "--snapshot", args.snapshot,
         "--ledger", args.ledger,
         "--config", args.config,
         "--recent-log", args.recent_log,
         "--selection-mode", "recent",
         "--brief"],
        capture_output=True, text=True)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        return proc.returncode or 1
    result = json.loads(proc.stdout)
    target = result.get("target") or {}
    decision = {
        "version": 1,
        "snapshot": os.path.basename(args.snapshot),
        "decision": result.get("decision"),
        "reason": result.get("reason"),
        "component": result.get("component"),
        "mention_kind": result.get("mention_kind"),
        "stage_hours": result.get("stage_hours"),
        "target": ({k: target.get(k) for k in TARGET_KEYS}
                   if target else None),
        "transfer_required": bool(result.get("transfer_required")),
        "suppress_forward_fallback": bool(
            result.get("suppress_forward_fallback")),
        "cap_counts": result.get("cap_counts"),
        "recent_diff": result.get("recent_diff"),
    }
    text = json.dumps(decision, ensure_ascii=False, indent=2,
                      sort_keys=True) + "\n"
    existing = None
    if os.path.exists(args.output):
        with open(args.output, encoding="utf-8") as fh:
            existing = fh.read()
    if existing != text:
        os.makedirs(os.path.dirname(args.output), exist_ok=True)
        tmp = args.output + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, args.output)
        print("decision.json updated")
    else:
        print("decision.json unchanged")
    print(json.dumps(decision, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
