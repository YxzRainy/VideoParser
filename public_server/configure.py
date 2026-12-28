"""Initialize the production configuration without exposing secrets in shell history."""
import getpass
import os
import re
import secrets
from pathlib import Path

if __name__ == "__main__":
    dest = Path(__file__).resolve().with_name(".env")
    if dest.exists():
        raise SystemExit("已有 .env，请直接编辑，不会覆盖已有配置。")
    domain = input("网站域名（不带 https://）：").strip().lower()
    site = input("Turnstile 站点密钥：").strip()
    secret = getpass.getpass("Turnstile 私密密钥（输入时不显示）：").strip()
    if (not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}",domain)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{16,}",site)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{20,}",secret)
            or any(v.startswith(("1x000","2x000","3x000")) for v in [site,secret])):
        raise SystemExit("请检查域名和正式 Turnstile 密钥。")
    settings = dict(DOMAIN=domain,TURNSTILE_SITE=site,TURNSTILE_SECRET=secret,
                    EDGE_TOKEN=secrets.token_hex(32),MAX_MIB=512,DAILY_LIMIT=30,
                    REGISTRATION="closed", MEDIA_HOSTS="")
    with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),"w") as f:
        for key,value in settings.items():
            print(f"{key}={value}", file=f)
    print("已生成 .env。先创建管理员并验收，再将 REGISTRATION 改为 open。")
