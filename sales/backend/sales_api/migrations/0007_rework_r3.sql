-- SALES-02 R3 返工（GPT R2 裁决 M-05-R1 / M-07-R1）：
-- 1) notification_outbox 增加领取归属（claimed_at/claim_id）：SENDING
--    崩溃恢复与结果回写所有权校验（M-07-R1）。
-- 2) credential_presets 旧记录补齐 expires_at（M-05-R1）：0006 只加了
--    可空列，历史预置 expires_at 为 NULL 永不进清扫；按 created_at
--    ＋48 小时补齐（与新记录 TTL 口径一致），格式化回带 +00:00 的
--    ISO 文本以保持 parse_iso 的 aware 语义。
ALTER TABLE notification_outbox ADD COLUMN claimed_at TEXT;
ALTER TABLE notification_outbox ADD COLUMN claim_id TEXT;

UPDATE credential_presets
SET expires_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, '+48 hours')
WHERE expires_at IS NULL;
