-- SALES-04 R3（M-02-R1）：独立凭据代次——与 ownership_epoch（所有权
-- 隔离）分开的认证凭据变更代次。改密成功即递增，签发时把当代次
-- 盖进令牌，消费领取时核验代次未变；任何路径的改密都会使此前
-- 签发的全部访问令牌失效。
ALTER TABLE mail_accounts ADD COLUMN credential_generation INTEGER NOT NULL DEFAULT 0;
ALTER TABLE account_access_tokens ADD COLUMN credential_generation INTEGER NOT NULL DEFAULT 0;
