-- SALES-01 R3 返工（GPT 裁决 M-07-R1-R1：容量交接代次确认）

-- 交接代次：每次交接递增；已交接预留 stamp 当时的代次，
-- committed 观察须证明其代次已覆盖该交接才停止在预留侧计数（防漏计窗口）
ALTER TABLE capacity_reservations ADD COLUMN handover_generation INTEGER;
INSERT OR IGNORE INTO capacity_config (key, value) VALUES ('handover_generation', '0');
