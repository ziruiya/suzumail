# oneclick-configsvc — SuzuMail 一键配置描述文件服务（ONECLICK-01）

为 SuzuMail 邮箱生成 **按账户专属** 的 Apple 配置描述文件
（.mobileconfig），并用**专用描述文件签名证书**做 CMS 签名，
iPhone/Mac 点下载、装描述文件、输一次密码即完成配置。

> R2 返工（2026-12-08，GPT 终审 R1 的 M-01/M-02/M-06/M-10）：
> 签名密钥托管、全局资源硬上限、网络信任面、日志脱敏四项按
> 本文件现行口径。R1 前的旧口径（用 login 的 LE 证书签名、
> 任意内网对端可采信 X-Real-IP）已废止。

## 安全定性

- 描述文件**不含任何密码字段**（载荷里根本没有密码键）；安装时
  Apple Mail 向用户本人索要一次邮箱密码。
- 文件内容只有公开服务器参数（inbound.nopei.com 993/465，均在
  公开 autoconfig 文档里）＋请求方填写的邮箱地址。任意 @nopei.com
  地址可生成不构成越权：装上后仍须账户密码才能用。
- **签名密钥分离（M-02）**：签名用一对专为描述文件签名生成的
  独立密钥（宿主机 `/srv/suzumail/signing/`，只读挂载
  `/etc/suzumail-signing/`），**不是任何主机的 TLS 私钥**；
  login（Webmail）的 TLS 私钥不进本容器，本容器也不挂载任何
  Let's Encrypt lineage。签名证书轮换只需替换该目录文件，
  openssl 每次请求实时读取，服务不用重启。注意：该专用签名者
  在 iOS 上的信任显示效果（是否显示「已验证」）与 openssl
  验签成功是两回事，须主人真机单独确认（部署 Runbook 记账项
  IOS_PHYSICAL_DEVICE_VERIFICATION），不得以自签验签成功代替。
- **网络隔离（M-06）**：服务只在与代理共享的专用网络
  （compose `oneclick` 网，`internal: true`、无出站）监听，
  **不发布主机端口、不在邮件内网**；公网可达路径只有 Caddy 的
  两条路由（见下）。
- **限速**：按**真实客户端 IP** 20 次/60 秒：Caddy 以 header_up
  把 X-Real-IP 覆写为其直连对端地址（客户端无法伪造），服务
  仅当直接对端落在 `CONFIGSVC_TRUSTED_PROXIES`（专用代理网段）
  时才采信该头，其余一律按对端地址计（R1 前「任意内网地址
  均可采信」的口径已按 M-06 收窄）。计数表键数有上限
  （默认 4096）并自动清扫过期键（预审 S-03）。
- **全局资源硬上限（M-01）**：签名操作有全局并发信号量
  （默认 2），拿不到槽位在超时（默认 2 秒）后快速回 503，
  不无界排队；接入连接数有硬顶（默认 32），超限连接立即收到
  原始 503 并被关闭；请求体声明超过 64 KiB 回 413。容器层另有
  mem/pids 上限与有界 /tmp（32 MiB）作最后兜底。
- **日志脱敏（M-10）**：本进程输出的每一行日志（请求行与错误
  行）中的邮箱地址均被掩码（保留首字符与域名）。Caddy 侧：
  模板未启用访问日志；若在生产启用，须过滤查询串中的 email
  参数且保留期 ≤30 天（部署 Runbook 明示）。

## 路由（Caddy，deploy/proxy/Caddyfile 与 Sakura 活文件同步）

| 公网 URL | 形态 |
|---|---|
| `https://login.nopei.com/config/mobileconfig?email=<addr>` | Webmail 一键配置入口的下载按钮（同源） |
| `https://autoconfig.nopei.com/email.mobileconfig?email=<addr>` | iOS 约定形态（mailcow 式） |
| `https://login.nopei.com/config/healthz` | 探活（返回 ok） |

## 载荷

- `com.apple.mail.managed`：IMAP inbound.nopei.com:993 SSL、
  SMTP inbound.nopei.com:465 SSL、用户名＝完整邮箱、
  OutgoingPasswordSameAsIncoming=true。
- UUID 为 uuid5 确定性生成（命名空间＋邮箱），同一账户重下即
  替换旧描述文件，不堆叠。
- 签名：`openssl smime -sign -binary -outform DER -nodetach`；
  签名者若为 CA 签发的叶子证书，中间证书经 `-certfile` 一并
  嵌入 CMS（`-signer` 只读文件首张证书，不传则链断、未缓存
  中间证书的设备可能显示「未验证」——第二预审 P2）；现行专用
  自签签名者无中间证书，此项不改变其输出。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| CONFIGSVC_MAIL_HOST | inbound.nopei.com | 载荷内的邮件主机 |
| CONFIGSVC_DOMAIN | nopei.com | 接受生成的邮箱域名（校验用） |
| CONFIGSVC_SIGN_CERT | /etc/suzumail-signing/cert.pem | 专用签名证书（只读挂载） |
| CONFIGSVC_SIGN_KEY | /etc/suzumail-signing/key.pem | 专用签名私钥（只读挂载） |
| CONFIGSVC_SIGN_CHAIN | （空） | 可选：中间证书链文件，经 `-certfile` 嵌入 CMS（第二预审 P2，2026-12-13）；留空时若签名证书文件本身是 fullchain 形态（首张之后还有证书），自动提取其余证书嵌入；专用自签签名者无链、不传。指向 certbot lineage 的 `chain.pem` 时续期零动作（certbot 原地再生、服务逐请求重读） |
| CONFIGSVC_PORT | 8080 | 内网监听 |
| CONFIGSVC_RATE_LIMIT | 20 | 每客户端 IP 每 60 秒上限 |
| CONFIGSVC_RATE_MAX_KEYS | 4096 | 限速计数表键数上限（超出清扫/淘汰最久未活跃键） |
| CONFIGSVC_SOCKET_TIMEOUT | 30 | 每连接套接字超时（秒，防慢连接占线程） |
| CONFIGSVC_SIGN_CONCURRENCY | 2 | 全局并发签名上限（M-01） |
| CONFIGSVC_SIGN_ACQUIRE_TIMEOUT | 2 | 等签名槽位超时（秒，超时回 503）（M-01） |
| CONFIGSVC_MAX_CONNECTIONS | 32 | 接入连接硬顶（超限原始 503 关闭）（M-01） |
| CONFIGSVC_TRUSTED_PROXIES | 127.0.0.0/8,::1/128 | 可采信 X-Real-IP 的对端网段（M-06）；compose 模板设为专用代理网段 10.248.1.0/24 |

## 本地验证（2026-12-07 已实跑；R2 变更 2026-12-08 复跑）

自签证书下：生成→下载 200→`openssl smime -verify -inform DER`
验签成功→提取 plist 可被 plistlib 解析→全树断言无存储密码键。
生产签名的 iOS 显示效果（签名者字样与信任层次）无本线 iPhone
通道实测，列 ONECLICK-01 残余项待主人真机确认（四层次分开
记账，不得合并记 PASS）。
