#!/usr/bin/env python3
"""返信済台帳復活モジュール (B2): daily 00:15 mechanical scan.

Lists replied targets older than 7 days that could be re-replied
to. Tagging (タグ:再返信可) is an LLM judgment (極端に面白い/
慎重判断) done by the waking worker; --tag ID applies it.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import third_structure  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", default="responder/state/ledger.json")
    ap.add_argument("--now", default=None)
    ap.add_argument("--tag", default=None,
                    help="message id judged re-replyable; append tag")
    ap.add_argument("--reject", default=None,
                    help="message id judged not revivable; cutout tag")
    args = ap.parse_args()
    with open(args.ledger, encoding="utf-8") as fh:
        ledger = json.load(fh)
    now = (third_structure.parse_ts(args.now) if args.now
           else datetime.now(timezone.utc))
    candidates = third_structure.revival_candidates(ledger, now)
    target = args.tag or args.reject
    if target:
        if str(target) not in {c["id"] for c in candidates}:
            print(json.dumps(
                {"error": "id is not a revival candidate: "
                          + str(target)}, ensure_ascii=False))
            return 2
        tags = ledger.setdefault("tags", {})
        tags[str(target)] = third_structure.append_tag(
            tags.get(str(target), ""),
            "再返信可" if args.tag else "再返信済", now)
        tmp = args.ledger + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(ledger, fh, ensure_ascii=False,
                      separators=(",", ":"), sort_keys=True)
            fh.write("\n")
        os.replace(tmp, args.ledger)
        print(json.dumps({"tagged": str(target),
                          "tags": tags[str(target)]},
                         ensure_ascii=False))
        return 0
    print(json.dumps({"candidates": candidates},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
