-- SALES-03 支付链 schema（契约 §D 订单与支付 / U-04 退款裁决）
-- 金额一律整数分（minor）；时间一律 UTC ISO8601 文本。
-- 本批只建本批拥有的表：payment_attempts / payment_events / refunds。
-- 四组状态继续分开建模：orders 的 order/payment/fulfillment/refund 四列
-- 只是投影，资金事实以 payment_events 为准、退款事实以 refunds 为准。
-- 商户密钥（key）绝不落库：payment_events.payload_json 只存脱敏参数集
-- （通知参数本身不含 key；查单 URL 含 key，永不落库）。

CREATE TABLE IF NOT EXISTS payment_attempts (
    id               TEXT PRIMARY KEY,      -- UUID hex
    order_no         TEXT NOT NULL REFERENCES orders(order_no),
    out_trade_no     TEXT NOT NULL UNIQUE,  -- 本次尝试的商户订单号：首试＝order_no，重发新尝试换新号映射回原订单（§D）
    payment_type     TEXT NOT NULL,         -- wxpay / alipay（§D）
    amount_minor     INTEGER NOT NULL,      -- 下单金额快照（整数分），与 orders.amount_minor 必须一致
    currency         TEXT NOT NULL,
    attempt_status   TEXT NOT NULL,         -- CREATED / SUBMITTED / PAID / FAILED / UNKNOWN
    gateway_trade_no TEXT,                  -- 平台订单号（mapi 返回 / 通知 / 查单回填，全局绑定唯一性由 payment_events 守）
    pay_kind         TEXT,                  -- payurl / qrcode / urlscheme（mapi 三选一）
    pay_target       TEXT,                  -- 跳转 URL 或二维码内容（给用户用的，非敏感）
    client_ip        TEXT,                  -- mapi 必填 clientip 的下单时快照
    last_query_at    TEXT,                  -- 最近一次主动查单时刻（对账节奏依据）
    submitted_at     TEXT,
    paid_at          TEXT,
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_attempts_order ON payment_attempts (order_no);
CREATE INDEX IF NOT EXISTS idx_attempts_status ON payment_attempts (attempt_status);

CREATE TABLE IF NOT EXISTS payment_events (
    id               TEXT PRIMARY KEY,      -- UUID hex
    source           TEXT NOT NULL,         -- NOTIFY / QUERY（资金事件来源；查单与通知共用同一处理函数）
    order_no         TEXT,                  -- 解析到的本地订单；未知订单的拒绝事件为 NULL 并留 out_trade_no 原文
    attempt_id       TEXT,
    out_trade_no     TEXT,
    gateway_trade_no TEXT,                  -- 平台订单号（资金事实的全局身份）
    gateway_status   TEXT,                  -- 通知 trade_status / 查单 status 原文
    amount_minor     INTEGER,               -- 解析后的金额（整数分）；解析失败为 NULL
    currency         TEXT,
    pid              TEXT,                  -- 通知/查单回带的商户号（核对对象）
    payload_json     TEXT NOT NULL,         -- 脱敏参数集（不含 key；sign 为 MD5 摘要可存，供审计复算）
    payload_hash     TEXT NOT NULL,         -- 参数集 SHA-256 指纹
    dedupe_key       TEXT,                  -- 已应用资金事件的去重键：PAY:<gateway_trade_no>
    disposition      TEXT NOT NULL,         -- APPLIED / APPLIED_LATE / APPLIED_DUPLICATE_PAYMENT / DUPLICATE /
                                            -- REJECTED_FORMAT / REJECTED_SIGNATURE / REJECTED_PID /
                                            -- REJECTED_UNKNOWN_ORDER / REJECTED_AMOUNT / REJECTED_CONFLICT /
                                            -- IGNORED_NOT_SUCCESS / IGNORED_UNPAID
    rejection_reason TEXT,
    received_at      TEXT NOT NULL,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_order ON payment_events (order_no);
CREATE INDEX IF NOT EXISTS idx_events_trade ON payment_events (gateway_trade_no);
-- 同一笔真实付款（同一平台单号）只许有一条已应用资金事件：重复通知/查单
-- 再次到达时以 DUPLICATE 等处置另行落行，不占去重键。
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_dedupe
    ON payment_events (dedupe_key) WHERE dedupe_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS refunds (
    id               TEXT PRIMARY KEY,      -- UUID hex
    order_no         TEXT NOT NULL REFERENCES orders(order_no),
    kind             TEXT NOT NULL,         -- ENTITLEMENT（退订单权益款）/ DUPLICATE_PAYMENT（退同订单第二笔真实付款）
    reason_category  TEXT NOT NULL,         -- NOT_PROVISIONED / DUPLICATE_PAYMENT / SERVICE_FAULT / LEGAL（U-04 必退四类）/ NO_REASON（政策拒绝）
    payment_event_id TEXT,                  -- DUPLICATE_PAYMENT 必填：指向被退的那笔重复付款事件
    attempt_id       TEXT,
    out_trade_no     TEXT,                  -- 退款调用使用的商户订单号（网关按此/平台单号定位原单）
    gateway_trade_no TEXT,
    amount_minor     INTEGER NOT NULL,
    currency         TEXT NOT NULL,
    refund_status    TEXT NOT NULL,         -- PENDING_REVIEW / APPROVED / EXECUTING / SUCCEEDED / FAILED / MANUAL_REVIEW / REJECTED
    out_refund_no    TEXT NOT NULL UNIQUE,  -- 本地退款单号 RF＋32 位大写十六进制（内部台账身份；V1 退款 API 不收此参数）
    gateway_msg      TEXT,                  -- 网关返回信息原文（脱敏：不含 key）
    requested_by     TEXT NOT NULL,         -- operator:<id> / system（重复付款自动登记）
    decided_by       TEXT,
    decision_reason  TEXT,
    executed_at      TEXT,
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds (order_no);
CREATE INDEX IF NOT EXISTS idx_refunds_status ON refunds (refund_status);
