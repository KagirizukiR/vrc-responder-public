#!/usr/bin/env python3
"""VC聴取ストリーミング回収: 聴取と並行にSTTし、flush間隔で暗号化push。

従来は窓(600秒)終了後に発話毎subprocessで直列STT（モデル読込が毎回）
していたため、最初の発話が届くまで窓+全STT分かかっていた。本scriptは
listen.mjsと並走し、常駐STT worker（モデル読込1回/worker）で発話が
確定した順に文字起こし、flush_sec毎に累積結果を暗号化して
voice-results/listen.encへpushする。未flush分に「るる」名指しがあれば
間隔を待たず即flushする（判定は送信タイミングのみ、応答分類は回収側）。
回収側は(user_id,started_at)で冪等取込するため累積上書きでよい。
音声wavはSTT直後に削除する。
usage: collect.py --inbox DIR --cert PEM --done-file PATH
       [--flush-sec 30] [--workers 2] [--threads 2] [--push]
       [--listen-log PATH] [--stt-runtime /tmp] [--model /tmp/sensevoice]
"""
import argparse, glob, json, os, queue, subprocess, sys, threading, time

T0 = time.time()


def log(msg):
    print("[+%dms] collect %s" % (int((time.time() - T0) * 1000), msg),
          flush=True)


class SttWorker(threading.Thread):
    def __init__(self, idx, args, jobs, results, lock):
        super().__init__(daemon=True)
        self.idx, self.args, self.jobs = idx, args, jobs
        self.results, self.lock = results, lock
        self.proc = None

    def start_proc(self):
        env = {**os.environ, "RURU_STT_MODEL": self.args.model,
               "RURU_STT_THREADS": str(self.args.threads)}
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(os.path.dirname(
                os.path.abspath(__file__)), "stt.py"),
             self.args.stt_runtime, "--serve"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, env=env)
        ready = self.proc.stdout.readline()
        log("worker%d ready %s" % (self.idx, ready.strip()[:80]))

    def run(self):
        self.start_proc()
        while True:
            item = self.jobs.get()
            if item is None:
                break
            meta_path, meta = item
            entry = {k: meta.get(k) for k in
                     ("user_id", "user_name", "speaker_kind",
                      "channel_id", "started_at")}
            try:
                self.proc.stdin.write(meta["wav"] + "\n")
                self.proc.stdin.flush()
                res = json.loads(self.proc.stdout.readline())
                if res.get("error"):
                    entry["error"] = res["error"]
                else:
                    entry.update({k: res.get(k) for k in
                                  ("text", "language", "emotion", "event",
                                   "duration_sec", "elapsed_sec")})
            except Exception as exc:  # worker死亡: 記録して再起動
                entry["error"] = "stt worker: %s" % str(exc)[-200:]
                try:
                    self.start_proc()
                except Exception:
                    pass
            for p in (meta.get("wav"), meta_path):
                if p and os.path.exists(p):
                    os.remove(p)
            with self.lock:
                self.results[meta_path] = entry
            self.jobs.task_done()


def flush(args, results, final, stats):
    utterances = sorted(results.values(),
                        key=lambda e: e.get("started_at") or "")
    plain = "/tmp/transcripts.json"
    with open(plain, "w", encoding="utf-8") as f:
        json.dump({"utterances": utterances, "partial": not final}, f,
                  ensure_ascii=False)
    subprocess.run(["openssl", "cms", "-encrypt", "-binary", "-in", plain,
                    "-out", "/tmp/listen.enc", "-outform", "DER",
                    args.cert], check=True)
    os.remove(plain)
    lines = []
    if args.listen_log and os.path.exists(args.listen_log):
        lines = open(args.listen_log, encoding="utf-8",
                     errors="replace").read().splitlines()
    stats["flushes"] += 1
    if stats["first_flush_sec"] is None:
        stats["first_flush_sec"] = round(time.time() - T0, 1)
    lines.append("enc_bytes=%d utterances=%d partial=%s flushes=%d "
                 "first_flush_sec=%s elapsed_sec=%.1f" % (
                     os.path.getsize("/tmp/listen.enc"), len(utterances),
                     str(not final).lower(), stats["flushes"],
                     stats["first_flush_sec"], time.time() - T0))
    with open("/tmp/status.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    log("flush utterances=%d final=%s" % (len(utterances), final))
    return push() if args.push else True


def push():
    for attempt in range(5):
        r = subprocess.run(
            "git fetch -q origin main && git reset -q --hard origin/main"
            " && mkdir -p voice-results"
            " && cp /tmp/listen.enc voice-results/listen.enc"
            " && cp /tmp/status.txt voice-results/listen-status.txt"
            " && git add voice-results/listen.enc"
            " voice-results/listen-status.txt"
            " && (git commit -q -m 'VC聴取結果(暗号文) [skip ci]' || exit 0)"
            " && git push -q origin HEAD:main",
            shell=True, capture_output=True, text=True)
        if r.returncode == 0:
            return True
        log("push retry %d: %s" % (attempt, (r.stderr or "")[-160:]))
        time.sleep(3)
    log("push failed; 未flush扱いで累積再送する")
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", required=True)
    ap.add_argument("--cert", required=True)
    ap.add_argument("--done-file", required=True)
    ap.add_argument("--flush-sec", type=float, default=30)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--stt-runtime", default="/tmp")
    ap.add_argument("--model", default="/tmp/sensevoice")
    ap.add_argument("--listen-log", default="")
    ap.add_argument("--push", action="store_true")
    args = ap.parse_args()
    jobs, results, lock, seen = queue.Queue(), {}, threading.Lock(), set()
    workers = [SttWorker(i, args, jobs, results, lock)
               for i in range(max(1, args.workers))]
    for w in workers:
        w.start()
    stats = {"flushes": 0, "first_flush_sec": None}
    flushed_keys, last_flush, push_failed = set(), 0.0, False
    while True:
        for meta_path in sorted(glob.glob(os.path.join(args.inbox, "*.json"))):
            if meta_path in seen:
                continue
            try:
                meta = json.load(open(meta_path, encoding="utf-8"))
            except (OSError, ValueError):
                continue  # 書込途中。次pollで拾う
            seen.add(meta_path)
            jobs.put((meta_path, meta))
        done = os.path.exists(args.done_file)
        with lock:
            snapshot = dict(results)
        pending = {k: v for k, v in snapshot.items()
                   if k not in flushed_keys}
        # 名指し即flush: 誤検出のコストは余分なpush1回のみ。失敗直後は
        # 5秒だけ間を置き、push連打で競合を悪化させない。
        urgent = any(any(w in (v.get("text") or "").lower()
                         for w in ("るる", "ルル", "ruru"))
                     for v in pending.values())
        interval = 5 if push_failed else args.flush_sec
        if pending and (time.time() - last_flush >= interval
                        or (urgent and not push_failed)):
            if flush(args, snapshot, final=False, stats=stats):
                flushed_keys, push_failed = set(snapshot), False
            else:
                push_failed = True
            last_flush = time.time()
        if done and jobs.empty() and len(snapshot) == len(seen):
            break
        time.sleep(0.5)
    with lock:
        snapshot = dict(results)
    flush(args, snapshot, final=True, stats=stats)
    for _ in workers:
        jobs.put(None)
    log("done utterances=%d flushes=%d first_flush_sec=%s" % (
        len(results), stats["flushes"], stats["first_flush_sec"]))


if __name__ == "__main__":
    main()
