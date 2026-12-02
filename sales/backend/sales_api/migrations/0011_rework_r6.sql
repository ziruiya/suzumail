-- SALES-03 R6 返工（GPT R5 裁决 M-07-R1-R1-R1-R1，方案 A）：
-- payment_attempts 增加远端重提保护。被超时回收（SUBMITTING→
-- UNKNOWN）的尝试置 resubmit_guard=1：旧执行者可能已通过执行
-- 代次栅栏、尚未真正发出 mapi，代次保护只护本地状态、护不住
-- 这次远端调用。带保护的尝试只许查单（含已付资金事件处理），
-- 不许同号重提；须凭旧执行者终止/隔离证明经 release_resubmit_
-- guard 解除，证明引用/解除人/解除时刻落本行（与 M-04 的
-- executor_termination_evidence_ref 口径同源）。
ALTER TABLE payment_attempts ADD COLUMN resubmit_guard INTEGER NOT NULL DEFAULT 0;
ALTER TABLE payment_attempts ADD COLUMN resubmit_guard_evidence_ref TEXT;
ALTER TABLE payment_attempts ADD COLUMN resubmit_guard_released_by TEXT;
ALTER TABLE payment_attempts ADD COLUMN resubmit_guard_released_at TEXT;
