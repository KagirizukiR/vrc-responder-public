# vrc-responder-public（public B）
Webhook/Actions経路のみ。workflowとrequest/ledger triggerだけを置く。
- private A `vrc-news-discord`: データ/ログ/state/configのみ。書込先`path: data`、secret`PRIVATE_REPO_TOKEN`(Contents書込)。
- private B `vrc-ruru-private`: code本体のみ。実行code`path: code`、secret`PRIVATE_B_REPO_TOKEN`(Contents読取)。
- public A `vrc-snapshot-public`: snapshot取得のみ。本repo: Webhook Actionsのみ。
`RURU_CODE_ROOT=.../code`、`RURU_DATA_ROOT=.../data`。private A経由code取得なし、複製・同期なし。
secret登録・probe手順は`.github/workflows/private-b-probe.yml`冒頭に1つずつ明記。
- `discord-send.yml`: 送信のみfallback口（新規repoなし）。primaryはVM direct_post。payloadはchannel_id/reply_to/text/nonce/lane/target_idのみ、egress単一経路・nonce必須。push payload（`post-requests/send/*.json`）はpublic履歴に残るため実返信文禁止（テスト/公開前提文のみ）、送信後消費commitで削除。実返信はrepository_dispatchかprivate A outbox sweep（responder-post）。
