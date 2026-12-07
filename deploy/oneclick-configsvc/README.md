# oneclick-configsvc — SuzuMail 一键配置描述文件服务（ONECLICK-01）

为 SuzuMail 邮箱生成 **按账户专属** 的 Apple 配置描述文件
（.mobileconfig），并用 login.nopei.com 的 Let's Encrypt 证书做
CMS 签名，iPhone/Mac 点下载、装描述文件、输一次密码即完成配置。

## 安全定性

- 描述文件**不含任何密码字段**（载荷里根本没有密码键）；安装时
  Apple Mail 向用户本人索要一次邮箱密码。
- 文件内容只有公开服务器参数（inbound.nopei.com 993/465，均在
  公开 autoconfig 文档里）＋请求方填写的邮箱地址。任意 @nopei.com
  地址可生成不构成越权：装上后仍须账户密码才能用。
- 服务只在 compose 内网监听，**不发布主机端口**；公网可达路径
  只有 Caddy 的两条路由（见下）。进程内按 IP 限速 20 次/60 秒。
- 签名证书文件每次请求由 openssl 实时读取（只读挂载
  /etc/letsencrypt/live/login.nopei.com），certbot 续期自动跟随，
  服务不用重启。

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
- 签名：`openssl smime -sign -binary -outform DER -nodetach`。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| CONFIGSVC_MAIL_HOST | inbound.nopei.com | 载荷内的邮件主机 |
| CONFIGSVC_DOMAIN | nopei.com | 接受生成的邮箱域名（校验用） |
| CONFIGSVC_SIGN_CERT | /certs/fullchain.pem | 签名全链 |
| CONFIGSVC_SIGN_KEY | /certs/privkey.pem | 签名私钥（只读挂载） |
| CONFIGSVC_PORT | 8080 | 内网监听 |
| CONFIGSVC_RATE_LIMIT | 20 | 每 IP 每 60 秒上限 |

## 本地验证（2026-12-07 已实跑）

自签证书下：生成→下载 200→`openssl smime -verify -inform DER`
验签成功→提取 plist 可被 plistlib 解析→全树断言无存储密码键。
生产签名的 iOS 显示效果（签名者字样）无本线 iPhone 通道实测，
列 ONECLICK-01 残余项待主人真机一眼确认。
