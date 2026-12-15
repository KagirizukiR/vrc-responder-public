# vrc-responder-public（public B）
Webhook/Actions経路のみ。workflowとrequest/ledger triggerだけを置く。
- private A `vrc-news-discord`: データ/ログ/state/configのみ。書込先`path: data`、secret`PRIVATE_REPO_TOKEN`(Contents書込)。
- private B `vrc-ruru-private`: code本体のみ。実行code`path: code`、secret`PRIVATE_B_REPO_TOKEN`(Contents読取)。
- public A `vrc-snapshot-public`: snapshot取得のみ。本repo: Webhook Actionsのみ。
`RURU_CODE_ROOT=.../code`、`RURU_DATA_ROOT=.../data`。private A経由code取得なし、複製・同期なし。
secret登録・probe手順は`.github/workflows/private-b-probe.yml`冒頭に1つずつ明記。
