# るる音声ノード (GitHub Actions)

Actions上でVOICEVOX COREにより合成し、Discord VC(りびんぐ＆寝室)へ再生する単発job。
espeak等の低品質合成は使わない。全部無料(Actions無料枠+VOICEVOX無料)。

- 声: 雨晴はう style 10(大人しめの女の子声、VM側と同一)。同一モデル `0.vvm` 内の
  春日部つむぎ style 8 へは workflow env `RURU_TTS_STYLE_ID=8` で切替可。
- クレジット表記(利用規約で必須): **VOICEVOX:雨晴はう**
  (春日部つむぎ使用時は **VOICEVOX:春日部つむぎ**)。商用・非商用ともクレジット表記で利用可。
  生成音声の素材としての二次配布はしない(wavはActions内のみ、repoへ置かない)。
- 依存(初回のみ取得し `actions/cache` に保存、約180MB):
  voicevox_core 0.17.1 wheel / onnxruntime 1.17.3 / OpenJTalk辞書 / models/0.vvm(57MB)。
  取得は公式downloader(`--only onnxruntime models dict --models-pattern 0.vvm`)。
- 起動: `voice-requests/test.txt` へ発話文を書いてpush(公開repoなので発話文は公開される点に注意)。
  結果は `voice-requests/result.txt` へ書き戻される(合成時間・再生着地・クレジット含む)。
