"""SenseVoiceSmall(int8 ONNX)文字起こし。usage:
  stt.py <runtime-dir> <wav> [wav...]   一括（モデル読込1回、JSON行/件）
  stt.py <runtime-dir> --serve          stdinのwavパス行→JSON行を逐次出力
stdout各行JSON {"text","language","emotion",...,"wav":path}。
モデル読込が支配的（VM実測24-35秒、decode3-7秒）ため、発話毎の
subprocess起動は禁止級に遅い。serve/一括で読込を1回に償却する。
モデルはRURU_STT_MODELか<runtime>/sensevoice。
env: RURU_STT_LANGUAGE(auto|ja|en|zh|ko|yue, 既定auto),
     RURU_STT_THREADS(既定1、共有CPU枠のため)。"""
import json, os, re, struct, sys, time

runtime = sys.argv[1]
model_dir = os.environ.get("RURU_STT_MODEL") or os.path.join(runtime, "sensevoice")
model = model_dir if model_dir.endswith(".onnx") else os.path.join(model_dir, "model.int8.onnx")
tokens = os.path.join(os.path.dirname(model), "tokens.txt")
if not (os.path.isfile(model) and os.path.isfile(tokens)):
    sys.exit("stt unavailable: sensevoice int8 model not found: " + model)
try:
    import sherpa_onnx
except ImportError:
    sys.exit("stt unavailable: sherpa-onnx not installed in voice runtime")


def read_wav(path):
    """PCM8/16/24/32・float32 wavをmono float listへ。numpy不要。"""
    data = open(path, "rb").read()
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("stt: not a wav file: " + path)
    fmt, pcm, pos = None, None, 12
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack_from("<I", data, pos + 4)[0]
        body = data[pos + 8:pos + 8 + size]
        if cid == b"fmt ":
            fmt = struct.unpack_from("<HHIIHH", body, 0)
            if fmt[0] == 0xFFFE and len(body) >= 26:
                fmt = (struct.unpack_from("<H", body, 24)[0],) + fmt[1:]
        elif cid == b"data":
            pcm = body
        pos += 8 + size + (size & 1)
    if fmt is None or pcm is None:
        raise ValueError("stt: wav fmt/data chunk missing")
    audio_format, channels, rate, bits = fmt[0], fmt[1], fmt[2], fmt[5]
    if audio_format == 3 and bits == 32:
        vals = struct.unpack("<%df" % (len(pcm) // 4), pcm[:len(pcm) // 4 * 4])
    elif audio_format == 1 and bits == 16:
        vals = [v / 32768.0 for v in struct.unpack("<%dh" % (len(pcm) // 2), pcm[:len(pcm) // 2 * 2])]
    elif audio_format == 1 and bits == 8:
        vals = [(v - 128) / 128.0 for v in pcm]
    elif audio_format == 1 and bits == 24:
        vals = [int.from_bytes(pcm[i:i + 3], "little", signed=True) / 8388608.0
                for i in range(0, len(pcm) - 2, 3)]
    elif audio_format == 1 and bits == 32:
        vals = [v / 2147483648.0 for v in struct.unpack("<%di" % (len(pcm) // 4), pcm[:len(pcm) // 4 * 4])]
    else:
        raise ValueError("stt: unsupported wav format=%s bits=%s" % (audio_format, bits))
    if channels > 1:
        vals = [sum(vals[i:i + channels]) / channels
                for i in range(0, len(vals) - channels + 1, channels)]
    return rate, list(vals)


_t0 = time.time()
_lang = os.environ.get("RURU_STT_LANGUAGE", "auto")
_recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
    model=model, tokens=tokens,
    num_threads=int(os.environ.get("RURU_STT_THREADS", "1")),
    language="" if _lang == "auto" else _lang, use_itn=True)
LOAD_SEC = round(time.time() - _t0, 3)


def transcribe(wav_path):
    t0 = time.time()
    rate, samples = read_wav(wav_path)
    stream = _recognizer.create_stream()
    stream.accept_waveform(rate, samples)
    _recognizer.decode_stream(stream)
    result = stream.result
    text = (result.text or "").strip()
    tags = re.findall(r"<\|([^|]+)\|>", text)
    text = re.sub(r"<\|[^|]+\|>", "", text).strip()

    def untag(v):
        m = re.fullmatch(r"<\|([^|]+)\|>", v or "")
        return m.group(1) if m else (v or None)

    language = untag(getattr(result, "lang", None)) or (tags[0] if tags else None)
    emotion = untag(getattr(result, "emotion", None)) or (tags[1] if len(tags) > 1 else None)
    if language in ("ja", "zh", "yue"):
        text = text.replace(" ", "")
    return {"text": text, "language": language or None,
            "emotion": emotion or None,
            "event": untag(getattr(result, "event", None)),
            "duration_sec": round(len(samples) / rate, 3) if rate else None,
            "elapsed_sec": round(time.time() - t0, 3),
            "load_sec": LOAD_SEC, "wav": wav_path,
            "engine": "sherpa-onnx/SenseVoiceSmall-int8"}


def emit(wav_path):
    try:
        out = transcribe(wav_path)
    except Exception as exc:  # 1件失敗でserve全体を落とさない
        out = {"text": "", "error": str(exc)[-300:], "wav": wav_path}
    print(json.dumps(out, ensure_ascii=False), flush=True)
    return "error" not in out


if len(sys.argv) > 2 and sys.argv[2] == "--serve":
    print(json.dumps({"ready": True, "load_sec": LOAD_SEC}), flush=True)
    for line in sys.stdin:
        path = line.strip()
        if path:
            emit(path)
else:
    ok = all([emit(p) for p in sys.argv[2:]])
    sys.exit(0 if ok else 1)
