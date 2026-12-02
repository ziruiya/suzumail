-- SALES-04 R5（M-02-R1-R1-R1）：账户级改密执行互斥状态。
-- password_reset_state：IDLE（允许领取）/ EXECUTING（已有执行者，
-- 禁止第二次领取）/ UNKNOWN（远端结果未知，保持保护，仅受控人工
-- 核实后解除）。password_reset_executor：当前执行者令牌 id，收敛
-- 与解除都按执行身份核对。
ALTER TABLE mail_accounts ADD COLUMN password_reset_state TEXT NOT NULL DEFAULT 'IDLE';
ALTER TABLE mail_accounts ADD COLUMN password_reset_executor TEXT;
