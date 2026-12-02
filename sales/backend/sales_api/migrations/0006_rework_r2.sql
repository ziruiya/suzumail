-- SALES-02 R1 返工（GPT 裁决 M-05/M-07/M-08 的 schema 部分）
-- 凭据预置加有效期；Outbox 与验证令牌绑定；订阅加 JST 日期锚点。

ALTER TABLE credential_presets ADD COLUMN expires_at TEXT;
ALTER TABLE notification_outbox ADD COLUMN token_id TEXT;
ALTER TABLE subscriptions ADD COLUMN anchor_jst TEXT;
CREATE INDEX IF NOT EXISTS idx_outbox_token ON notification_outbox (token_id);
