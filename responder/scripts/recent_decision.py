#!/usr/bin/env python3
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
import phase_timing  # noqa: E402
import vocabulary  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.environ.get("RESPONDER_REPO") or os.path.join(HERE, "..", ".."))
SELECT = os.path.join(HERE, "select_target.py")

TARGET_KEYS = ("id", "channel_id", "channel_name", "author_id",
       "author_name", "timestamp",
       # image descriptors for the judge
       "attachments",
       # 日記！転送先channel
       "forward_to_channel_id", "component", "api_label",
       "flagless_classification", "llm_review_required",
       "internal_log", "parent_id", "dbs_lane")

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
  with ThreadPoolExecutor(max_workers=len(modes) + 1) as pool:
    futures = {mode: pool.submit(
      _selection_proc, snapshot, ledger, config, mode)
      for mode in modes}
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
  digest = hashlib.sha256()
  for name in ("select_target.py", "third_structure.py",
        "cap_accounting.py", "components.py",
        "dengon.py", "recent_decision.py", "phase_timing.py"):
    path = os.path.join(HERE, name)
    if os.path.exists(path):
      with open(path, "rb") as fh:
        digest.update(fh.read())
  return {"version": GENERATOR_VERSION,
      "code_sha256": digest.hexdigest(),
      "generated_at": datetime.now(timezone.utc).isoformat()}

def dengon_broadcast_due(snapshot, repo=REPO, now=None):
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
  # DBSレーン数分（既定3）を保持。レーン間並列・同一レーン連鎖。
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
    # quietイベント定義: 最直近・直近の候補が無い状態
    # (pool0・対象なし・blocked候補なし)。
    "quiet": (not targets
      and not ((result.get("recent") or {}).get("pool"))
      and not (result.get("blocked_candidates") or [])),
    # B2 fallback: 全mode候補ゼロ時のみ
    "api_label": "投稿" if fallback else result.get("api_label"),
    "digest": result.get("digest"),
    "remaining_digests": bool(result.get("remaining_digests")),
    "fallback_post": fallback,
    "blocked_candidates": result.get("blocked_candidates") or [],
    "candidate_stock": result.get("candidate_stock") or [],
    "acquisition_regression": result.get(
      "acquisition_regression"),
    # 伝言期限（recentのみ、hook wake条件）
    "dengon_broadcast_due": dengon_due or [],
    "phase_ms": result.get("phase_ms"),
    "phase_s": result.get("phase_s"),
    # decision_ms=選定内部のみ
    "decision_ms": round(sum((result.get("phase_ms") or {}).get(k,0)
      for k in phase_timing.DECISION_PHASES),1),
    "trace_id": result.get("trace_id"),
    "priority": phase_timing.priority_for(
      result.get("component"), result.get("mention_kind")),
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
    {str(c["id"]) for c in config.get("channels", [])},
    (config.get("ml_crew_role") or {}).get("id"))
  archive_dir = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(ledger_path))),
    "posted")
  archive_items = []
  # snapshot内bot返信の対象archiveだけ読む（全件走査回避）。
  bot_id = str(config.get("bot_application_id") or "")
  for m in snapshot.get("messages", []):
    if str(m.get("author_id")) != bot_id:
      continue
    ref = str(m.get("referenced_message_id") or "")
    if not ref:
      continue
    try:
      with open(os.path.join(archive_dir, f"reply-{ref}.json"),
                encoding="utf-8") as fh:
        archive_items.append(json.load(fh))
    except (OSError, ValueError):
      continue
  # posted archive名だけ列挙し、台帳欠落でも誤タグを防ぐ
  # (本文は読まない)。snapshot証拠なきarchive単独では
  # 台帳へ実投稿として復元しない既存規則は維持する。
  try:
    archive_ids = {
      name[len("reply-"):-len(".json")]
      for name in os.listdir(archive_dir)
      if name.startswith("reply-") and name.endswith(".json")}
  except OSError:
    archive_ids = set()
  def mutate(fresh):
    restored = components.reconcile_posted_archive(
      snapshot.get("messages", []), fresh, archive_items,
      config.get("bot_application_id", ""))
    if restored:
      print(f"ledger archive restored: {len(restored)} posts")
    reconciled = components.reconcile_participant_ledger(
      snapshot.get("messages", []), fresh,
      config.get("bot_application_id", ""),
      (config.get("ml_crew_role") or {}).get("id"),
      archive_target_ids=archive_ids)
    revived = (reconciled["revived_rejected"]
               + reconciled["revived_replied"])
    rejected = fresh.setdefault("rejected_message_ids", [])
    known = {str(x) for x in rejected}
    added = [i for i in ids if i not in known]
    rejected.extend(added)
    return added, revived
  added, revived = components.update_ledger(ledger_path, mutate)
  if added or revived:
    print(f"rejected ledger: +{len(added)} non-human ids, revived {len(revived)} ml-crew ids")
  return len(added) + len(revived)

def queue_voice_greetings(snapshot_path, ledger_path, config_path,
             repo=REPO, now=None):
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
  roots = [out_dir,
    os.path.expanduser("~/workspace/goals/"
    "discord-auto-posting-for-task-results/hidden_files/"
    "responder/gateway/direct_outbox")]
  for root in roots:
    if not os.path.isdir(root):
      continue
    paths = []
    for name in os.listdir(root):
      path = os.path.join(root, name)
      if name.endswith(".json"):
        paths.append(path)
      elif os.path.isdir(path):
        paths.extend(os.path.join(path, x)
            for x in os.listdir(path) if x.endswith(".json"))
    for path in paths:
      try:
        with open(path, encoding="utf-8") as fh:
          item = json.load(fh)
      except (OSError, ValueError):
        continue
      if item.get("vc_participant_id"):
        queued_participants.add("{}:{}".format(
          item["vc_participant_id"],
          item.get("vc_greeting_kind") or "join"))
  events = components.voice_join_events(
    snapshot, config, ledger, now,
    queued_participant_ids=queued_participants)
  queued = 0
  os.makedirs(out_dir, exist_ok=True)
  for event in events:
    choice = components.voice_greeting_choice(event, repo=repo)
    item = {
      "kind": "reply",
      "dedupe_key": f"reply:{event['event_id']}",
      "target_message_id": event["event_id"],
      "channel_id": event["channel_id"],
      "content": choice["text"],
      "reason": "random",
      "component": "post",
      "exempt_kind": "vc_greeting",
      "cap_exempt": True,
      "consecutive_exempt": True,
      "mention_allowed": True,
      "created_at": now.isoformat(),
      "vc_participant_id": event["participant_id"],
      "vc_participant_name": event["participant_name"],
      "vc_event_message_id": event["message_id"],
      "vc_event_at": event["event_at"],
      "vc_greeting_kind": choice["vc_greeting_kind"],
      "vocab_category": choice["category"],
      "vocab_expression": choice["expression"],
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
  try:
    vocabulary.record(repo, [{
        "expression": item["vocab_expression"],
        "category": item["vocab_category"],
        "source_kind": "mechanical"}],
        channel_id=event["channel_id"], now=now.isoformat())
  except (OSError, ValueError):
    pass

def acquisition_exhausted(snapshot_path):
  # snapshot範囲内全滅≠候補ゼロ。定期・長期とも帰還取得を
  # 尽くした証拠(acquisition.exhausted)がある場合だけTrue。
  # blocked候補・未取得履歴が残る/証拠なしは発火させない。
  try:
    with open(snapshot_path, encoding="utf-8") as fh:
      acq = json.load(fh).get("acquisition") or {}
  except (OSError, ValueError):
    return False
  return all((acq.get(band) or {}).get("exhausted") is True
             for band in ("periodic", "longterm"))

def other_lanes_empty(paths, now=None):
  # lane分離後は定期・長期decisionを機械照合し全モード合算する。
  now = now or datetime.now(timezone.utc)
  for path in paths:
    try:
      with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
      gen = datetime.fromisoformat(
        (d.get("generator") or {}).get("generated_at"))
    except (OSError, ValueError, TypeError):
      return False
    if (d.get("decision") != "none" or d.get("target")
        or d.get("targets")
        or not 0 <= (now - gen).total_seconds() <= 180):
      return False
  return True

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
  parser.add_argument("--modes", default="recent,periodic,longterm")
  parser.add_argument("--no-side-effects", action="store_true")
  args = parser.parse_args()
  modes = tuple(m.strip() for m in args.modes.split(",")
                if m.strip() in ("primary", "response", "recent", "periodic", "longterm"))
  if not modes:
    parser.error("--modes must include primary/response/recent/periodic/longterm")
  if not args.no_side_effects:
    record_nonhuman_rejections(args.snapshot, args.ledger,
                 args.config)
    queue_voice_greetings(args.snapshot, args.ledger, args.config)
  results, broadcast_due = run_selections(
    args.snapshot, args.ledger, args.config, modes)
  # 調停: 投稿フォールバックは全モード合算で候補ゼロのとき
  # だけ、recent decision に1回だけ付ける。
  any_candidate = any(
    r.get("decision") == "reply" or r.get("targets")
    or r.get("target") for r in results.values())
  all_fallback = acquisition_exhausted(args.snapshot) and (
    (len(modes) == 3 and all(
           r.get("fallback_post") for r in results.values())) or (
    modes == ("recent",)
    and os.path.basename(os.path.dirname(
      os.path.abspath(args.output))) == "recent"
    and results["recent"].get("fallback_post")
    and other_lanes_empty(
      (args.periodic_output, args.longterm_output))))
  outputs = {"primary": args.output, "response": args.output,
             "recent": args.output,
             "periodic": args.periodic_output,
             "longterm": args.longterm_output}
  for mode in modes:
    output = outputs[mode]
    record = decision_record(
      args.snapshot, results[mode],
      fallback_allowed=(mode == "recent" and all_fallback
               and not any_candidate),
      dengon_due=(broadcast_due if mode == "recent"
            else None))
    record["selection_mode"] = mode
    write_decision(output, record)
  if "recent" in results and not args.no_side_effects:
    # quiet検出を感情へ反映(private側のみ。public shellには
    # free_willが無くskipされ、decision.jsonのquietフラグだけ運ばれる)。
    try:
      import importlib
      fw = importlib.import_module("free_will")
      r = results["recent"]
      count = ((r.get("recent") or {}).get("pool") or 0) \
        + len(r.get("blocked_candidates") or []) \
        + len(r.get("targets") or [])
      fw.observe_recent_candidates(REPO, count)
    except Exception as exc:  # noqa: BLE001
      print(f"quiet observation skipped: {exc!r}", file=sys.stderr)
  return 0

if __name__ == "__main__":
  sys.exit(main())