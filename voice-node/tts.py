"""VOICEVOX CORE TTS (Actions音声ノード用)。

声=雨晴はう style 10(大人しめの女の子声、VM側voice_speakと同一)。
同一モデル0.vvm内の春日部つむぎは style 8 で、env RURU_TTS_STYLE_ID=8 で切替可。
高品質合成のみ(espeak等の低品質合成は不可)。
クレジット: VOICEVOX:雨晴はう (春日部つむぎ使用時は VOICEVOX:春日部つむぎ)
usage: tts.py <runtime-dir> <text-file> <out.wav>
runtime-dir に models/0.vvm, dict/,
voicevox_onnxruntime-linux-x64-1.17.3/lib/libvoicevox_onnxruntime.so を置く。
"""
import glob, os, sys, time
t0 = time.time()
from voicevox_core.blocking import Onnxruntime, OpenJtalk, Synthesizer, VoiceModelFile

runtime, text_file, out = sys.argv[1], sys.argv[2], sys.argv[3]
text = open(text_file, encoding="utf-8").read().strip() or "こんにちは。るるだよ。"
style_id = int(os.environ.get("RURU_TTS_STYLE_ID", "10"))
_so = sorted(glob.glob(os.path.join(runtime, "**/libvoicevox_onnxruntime.so*"),
                       recursive=True))
if not _so:
    raise FileNotFoundError("libvoicevox_onnxruntime.so not found under " + runtime)
ort = Onnxruntime.load_once(filename=_so[0])
_dict = os.path.join(runtime, "dict")
if not os.path.exists(os.path.join(_dict, "sys.dic")):
    _sub = glob.glob(os.path.join(_dict, "*/sys.dic"))
    if _sub:
        _dict = os.path.dirname(_sub[0])
synth = Synthesizer(ort, OpenJtalk(_dict))
with VoiceModelFile.open(os.path.join(runtime, "models/0.vvm")) as m:
    synth.load_voice_model(m)
print(f"tts load_ms={int((time.time()-t0)*1000)} style_id={style_id} chars={len(text)}", flush=True)
query = synth.create_audio_query(text, style_id)
query.speed_scale = float(os.environ.get("RURU_TTS_SPEED", "0.95"))
query.pitch_scale = float(os.environ.get("RURU_TTS_PITCH", "0.04"))
query.intonation_scale = float(os.environ.get("RURU_TTS_INTONATION", "0.95"))
query.volume_scale = 1.0
query.pre_phoneme_length = 0.12
query.post_phoneme_length = 0.15
wav = synth.synthesis(query, style_id)
with open(out, "wb") as fh:
    fh.write(wav)
credit = {10: "VOICEVOX:雨晴はう", 8: "VOICEVOX:春日部つむぎ"}.get(style_id, "VOICEVOX")
print(f"tts synth_ms={int((time.time()-t0)*1000)} wav_bytes={len(wav)} credit={credit}")
