-- SALES-07-A 风控（契约 §H，备工稿 §4 接口冻结）：
-- 1) risk_counters：滑动窗口计数（bucket_key 含动作与维度，window_start
--    为粒度对齐的窗口起点 ISO 文本；粒度由 risk.py 按窗口长度选
--    10 秒/分钟/小时）。事件流水不另建表，复用 audit_events。
-- 2) orders.client_ip：建单来源 IP（风控「同 IP 待支付锁名」与
--    「同 IP 新开户」统计的落点；只信可信反代头，见 risk.resolve_client_ip）。
CREATE TABLE IF NOT EXISTS risk_counters (
    bucket_key   TEXT NOT NULL,
    window_start TEXT NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket_key, window_start)
);

ALTER TABLE orders ADD COLUMN client_ip TEXT;
