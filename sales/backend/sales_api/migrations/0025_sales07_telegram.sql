-- SALES-07 Telegram 子批（备工稿 §3.2/§3.3 冻结口径）：
-- 1) notification_outbox 加 dedupe_key：OPS_TELEGRAM 幂等第二层。
--    入队行 id 已是 sha256(kind|order_no|event) 确定性派生（第一层），
--    dedupe_key 存同一派生值，部分唯一索引只约束 OPS_TELEGRAM 行。
-- 2) next_attempt_at 升为正式列：骨架期存于 payload._dispatch 的
--    下次可发时刻改由本列承载，分发器只读本列排期。
ALTER TABLE notification_outbox ADD COLUMN dedupe_key TEXT;
ALTER TABLE notification_outbox ADD COLUMN next_attempt_at TEXT;

UPDATE notification_outbox SET dedupe_key = id
WHERE kind = 'OPS_TELEGRAM' AND dedupe_key IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_ops_telegram_dedupe
    ON notification_outbox (dedupe_key) WHERE kind = 'OPS_TELEGRAM';
