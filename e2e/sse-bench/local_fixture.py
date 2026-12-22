"""Throwaway local fixture: claims setup on the isolated bench stack, funds a test
user with the admin "add quota" action, writes the key file (mode 600)."""
import json
import os
import secrets
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "local-mvp"))
from lifecycle import Site, need  # noqa: E402

base, out, usd = sys.argv[1], sys.argv[2], float(sys.argv[3])
site = Site(base)
admin_user, admin_pass = "adm" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
r = site.call("POST", "/api/setup", {"username": admin_user, "password": admin_pass, "confirmPassword": admin_pass,
                                     "SelfUseModeEnabled": False, "DemoSiteEnabled": False})
need(r.get("success"), "setup", r.get("message"))
admin = site.call("POST", "/api/user/login", {"username": admin_user, "password": admin_pass})["data"]
user, password = "bench" + secrets.token_hex(3), secrets.token_urlsafe(18) + "Aa1!"
need(site.call("POST", "/api/user/register", {"username": user, "password": password, "password2": password})
     .get("success"), "register")
login = site.call("POST", "/api/user/login", {"username": user, "password": password})["data"]
uid, access = login["user"]["id"], login["access_token"]
hdr_admin = admin["access_token"]
r = site.call("POST", "/api/user/manage", {"id": uid, "action": "add_quota", "mode": "add",
                                           "value": int(usd * 500_000)}, bearer=hdr_admin)
need(r.get("success"), "add_quota", r.get("message"))
need(site.call("POST", "/api/token/", {"name": "bench", "expired_time": -1, "unlimited_quota": True,
                                       "remain_quota": 0}, bearer=access).get("success"), "create key")
items = site.call("GET", "/api/token/?p=1&size=10", bearer=access)["data"]
items = items["items"] if isinstance(items, dict) else items
key = site.call("POST", f"/api/token/{items[0]['id']}/key", bearer=access)["data"]["key"]
fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"key": key if key.startswith("sk-") else "sk-" + key, "username": user, "password": password}, f)
print(json.dumps({"user_id": uid, "funded_usd": usd}))
