-- SALES-03 返工 R2（GPT 裁决 M-04-R1）：退款对账裁决原语。
-- 结果未知的退款（MANUAL_REVIEW）不得经普通批准入口重新获得执行权；
-- 只能经独立裁决落账：持久化核实结论、证据引用与操作员，已退款 →
-- 收敛 SUCCEEDED，明确未退款 → 才允许重新批准，仍未知 → 继续保护。

CREATE TABLE IF NOT EXISTS refund_adjudications (
    id           TEXT PRIMARY KEY,      -- UUID hex
    refund_id    TEXT NOT NULL REFERENCES refunds(id),
    outcome      TEXT NOT NULL,         -- CONFIRMED_REFUNDED / CONFIRMED_NOT_REFUNDED / STILL_UNKNOWN
    evidence_ref TEXT NOT NULL,         -- 核实证据引用（网关后台记录/工单号等，不存密钥）
    operator_id  TEXT NOT NULL,
    note         TEXT,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_refund_adjudications_refund
    ON refund_adjudications(refund_id);
