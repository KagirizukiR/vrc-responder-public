# vrc-responder-public
Actions限定の薄い実行面。本体code・data・logはprivate
KagirizukiR/vrc-news-discord単一正本で、workflowがsparse
checkoutして実行する。ここに置くのはworkflowとrequest/
ledger等のtrigger interfaceのみ。news/・responder/等の
複製・同期は禁止(private側publish allowlistでも遮断)。
