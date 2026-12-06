#!/usr/bin/env python3
"""Apply SuzuMail's mail DNS records to Cloudflare (zone: nopei.com).

Safety rails:
  - Default mode is DRY-RUN: reads the zone and prints create/update/skip
    decisions. Nothing is written without --apply.
  - --plan prints the intended record set with no network access at all.
  - The API token comes from the CF_API_TOKEN environment variable only.
  - Writing to this zone is gated by the project owner (see SUZUMAIL.md);
    this script existing does not lift that gate.

Records (see deploy pack DNS-RECORDS.md):
  A    mail                  -> <instance IP>          (DNS only, never proxied)
  MX   @                     -> mail.nopei.com (prio 10)
  TXT  @                     -> SPF (variant by --route)
  TXT  <selector>._domainkey -> DKIM (value read from --dkim-file)
  TXT  _dmarc                -> DMARC (starts p=none)

PTR is NOT a Cloudflare record: it is set on the KAGOYA side.
"""
import argparse
import json
import os
import sys
import urllib.request

API = "https://api.cloudflare.com/client/v4"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"}


def build_records(args):
    records = [
        {"type": "A", "name": "mail", "content": args.ip, "proxied": False, "ttl": 3600},
        {"type": "MX", "name": "@", "content": "mail.nopei.com", "priority": 10, "ttl": 3600},
    ]
    if args.route == "direct":
        spf = "v=spf1 mx -all"
    else:
        if not args.brevo_include:
            sys.exit("--route brevo requires --brevo-include (read it from the Brevo panel first)")
        spf = f"v=spf1 mx include:{args.brevo_include} -all"
    records.append({"type": "TXT", "name": "@", "content": spf, "ttl": 3600})
    if args.dkim_file:
        with open(args.dkim_file, encoding="utf-8") as fh:
            dkim = fh.read().strip()
        if "p=" not in dkim:
            sys.exit("dkim file does not look like a DKIM TXT value (no p= found)")
        records.append({"type": "TXT", "name": f"{args.dkim_selector}._domainkey",
                        "content": dkim, "ttl": 3600})
    else:
        print("note: no --dkim-file given, DKIM record skipped (add it right after deploy)")
    records.append({"type": "TXT", "name": "_dmarc",
                    "content": f"v=DMARC1; p=none; rua=mailto:{args.dmarc_rua}", "ttl": 3600})
    return records


def cf(method, path, token, body=None):
    req = urllib.request.Request(API + path, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    for k, v in UA.items():
        req.add_header(k, v)
    data = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(req, data=data, timeout=30) as resp:
        return json.load(resp)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--zone-id", default=os.environ.get("CF_ZONE_ID", ""))
    ap.add_argument("--ip", required=True, help="instance public IP (for the A record)")
    ap.add_argument("--route", choices=["direct", "brevo"], default="direct")
    ap.add_argument("--brevo-include", default="", help="SPF include value from Brevo (route=brevo)")
    ap.add_argument("--dkim-file", default="", help="file containing the DKIM TXT value from Stalwart")
    ap.add_argument("--dkim-selector", default="stalwart", help="DKIM selector (must match Stalwart)")
    ap.add_argument("--dmarc-rua", default="admin@nopei.com")
    ap.add_argument("--plan", action="store_true", help="print records only, no network")
    ap.add_argument("--apply", action="store_true", help="actually write (default: dry-run)")
    args = ap.parse_args()

    records = build_records(args)
    if args.plan:
        for r in records:
            print(json.dumps(r, ensure_ascii=False))
        print("PTR reminder: set <IP> -> mail.nopei.com on the KAGOYA side.")
        return

    token = os.environ.get("CF_API_TOKEN", "")
    if not token or not args.zone_id:
        sys.exit("CF_API_TOKEN env and --zone-id (or CF_ZONE_ID) are required for dry-run/apply")

    # GPT 全审 M5-67：existing 必须按 (type, name) 保存**全部**记录
    # 的列表——旧实现用 dict 单值，同名多条 TXT（如根域的 SPF 与
    # 站点验证 TXT 并存）互相覆盖，随后 PUT 会把幸存的那条无关
    # 记录改写成本脚本的目标值。匹配改为按内容/家族签名定位
    # 本脚本自有的那条，无关记录永不触碰。
    existing = {}
    page = 1
    while True:
        out = cf("GET", f"/zones/{args.zone_id}/dns_records?per_page=100&page={page}", token)
        for rec in out["result"]:
            existing.setdefault((rec["type"], rec["name"]), []).append(rec)
        if page >= out["result_info"]["total_pages"]:
            break
        page += 1

    def family_match(r, candidate):
        """candidate 是否是本脚本管理的同族记录（可被 UPDATE）。

        TXT 按内容签名认领：SPF 只认 v=spf1、DMARC 只认 v=DMARC1、
        DKIM 只认 v=DKIM1——同名的其他 TXT（验证串等）不认领。
        A/MX 等单实例类型按 (type, name) 认领首条。"""
        if r["type"] != "TXT":
            return True
        content = candidate.get("content", "")
        want = r["content"]
        if want.startswith("v=spf1"):
            return content.startswith("v=spf1")
        if want.startswith("v=DMARC1"):
            return content.startswith("v=DMARC1")
        if "._domainkey" in r["name"]:
            return "v=DKIM1" in content
        return content == want

    zone_name = "nopei.com"
    for r in records:
        fqdn = zone_name if r["name"] == "@" else f"{r['name']}.{zone_name}"
        candidates = existing.get((r["type"], fqdn), [])
        cur = next((c for c in candidates if c["content"] == r["content"]), None)
        if cur is None:
            cur = next((c for c in candidates if family_match(r, c)), None)
        body = {"type": r["type"], "name": r["name"], "content": r["content"], "ttl": r["ttl"]}
        if "priority" in r:
            body["priority"] = r["priority"]
        if "proxied" in r:
            body["proxied"] = r["proxied"]
        if cur and cur["content"] == r["content"]:
            print(f"SKIP  {r['type']:4} {fqdn:35} already correct")
        elif cur:
            print(f"{'UPDATE' if args.apply else 'WOULD-UPDATE'}  {r['type']:4} {fqdn:35} {cur['content']!r} -> {r['content']!r}")
            if args.apply:
                cf("PUT", f"/zones/{args.zone_id}/dns_records/{cur['id']}", token, body)
        else:
            print(f"{'CREATE' if args.apply else 'WOULD-CREATE'}  {r['type']:4} {fqdn:35} {r['content']!r}")
            if args.apply:
                cf("POST", f"/zones/{args.zone_id}/dns_records", token, body)
    print("PTR reminder: set <IP> -> mail.nopei.com on the KAGOYA side.")
    if not args.apply:
        print("dry-run only; re-run with --apply to write.")


if __name__ == "__main__":
    main()
