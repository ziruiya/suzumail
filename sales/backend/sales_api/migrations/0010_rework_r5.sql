-- SALES-03 R5 返工（GPT R4 裁决 M-04-R1-R1-R1 / M-07-R1-R1-R1）：
-- 1) payment_attempts 增加独立下单执行代次 submit_generation：领取
--    SUBMITTING 时递增、由本次执行者保存，mapi 前栅栏与成功/失败/
--    传输异常/资格拦截四种结果回写均绑定该代次。独立于 version——
--    查单等普通更新推进 version 不得误伤执行权。
-- 2) refund_adjudications 增加 executor_termination_evidence_ref：
--    CONFIRMED_NOT_REFUNDED 重新批准必须同时具备旧执行者已终止或
--    已可靠隔离的证明引用；仅有网关未退款证据、无此证明时不得
--    重新批准（继续 MANUAL_REVIEW）。
ALTER TABLE payment_attempts ADD COLUMN submit_generation INTEGER NOT NULL DEFAULT 0;
ALTER TABLE refund_adjudications ADD COLUMN executor_termination_evidence_ref TEXT;
