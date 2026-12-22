"""Apply or restore the cosmocai site branding on a local MVP instance.

Uses New API's own site options only (SystemName, Logo, HomePageContent),
written to the instance's options table. Nothing else is touched: no users,
keys, balances, channels or prices.

  python3 branding.py status
  python3 branding.py apply     # refuses if any of the three options holds content it did not write
  python3 branding.py restore   # puts back the values saved before the first apply

MVP_INSTANCE selects the instance (default local-mvp). New API reloads options
from the database every 60 s, so `apply` takes effect within about a minute
without a restart. `restore` restarts the new-api container once (a few
seconds) because removing an option row does not reset the value cached in
memory. Before the first apply the original values are saved to
.branding-backup.<instance>.json (git-ignored).
"""

import base64
import json
import os
import secrets
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
INSTANCE = os.environ.get("MVP_INSTANCE", "local-mvp")
COMPOSE = ["docker", "compose", "-p", f"newapi-{INSTANCE}", "--env-file", f"{HERE}/.env.{INSTANCE}",
           "-f", f"{HERE}/docker-compose.yml"]
BACKUP = os.path.join(HERE, f".branding-backup.{INSTANCE}.json")
KEYS = ("SystemName", "Logo", "HomePageContent")


def psql(sql):
    result = subprocess.run(COMPOSE + ["exec", "-T", "postgres", "psql", "-U", "newapi", "-d", "newapi", "-At",
                                       "-v", "ON_ERROR_STOP=1", "-f", "-"],
                            input=sql, capture_output=True, text=True)
    if result.returncode:
        sys.exit("psql failed: " + result.stderr.strip())
    return result.stdout


def quote(value):
    tag = "$cc" + secrets.token_hex(4) + "$"
    return tag + value + tag


def current_values():
    names = ", ".join(f"'{key}'" for key in KEYS)
    out = psql("SELECT key, translate(encode(convert_to(value, 'UTF8'), 'base64'), E'\\n', '') "
               f"FROM options WHERE key IN ({names});")
    values = {key: None for key in KEYS}
    for line in out.splitlines():
        key, encoded = line.split("|", 1)
        values[key] = base64.b64decode(encoded).decode()
    return values


def desired_values():
    with open(os.path.join(HERE, "branding", "logo.svg"), "rb") as handle:
        logo = "data:image/svg+xml;base64," + base64.b64encode(handle.read()).decode()
    with open(os.path.join(HERE, "branding", "home.html"), encoding="utf-8") as handle:
        home = handle.read()
    return {"SystemName": "cosmocai", "Logo": logo, "HomePageContent": home}


def load_backup():
    if not os.path.exists(BACKUP):
        return None
    with open(BACKUP, encoding="utf-8") as handle:
        return json.load(handle)


def save_backup(backup):
    with open(BACKUP, "w", encoding="utf-8") as handle:
        json.dump(backup, handle, ensure_ascii=False, indent=1)
    os.chmod(BACKUP, 0o600)


def describe(value, ours, applied):
    if value is None:
        return "未设置（默认）"
    if value == ours:
        return "cosmocai（当前版本）"
    if applied is not None and value == applied:
        return "cosmocai（旧版本）"
    return f"其他内容（{len(value)} 字符）"


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    current, ours, backup = current_values(), desired_values(), load_backup()
    applied = (backup or {}).get("applied", {})

    if action == "status":
        for key in KEYS:
            print(f"{key}: {describe(current[key], ours[key], applied.get(key))}")
        print("备份：" + (os.path.basename(BACKUP) if backup else "无"))
        return

    if action == "apply":
        conflicts = [key for key in KEYS
                     if current[key] not in (None, ours[key], applied.get(key))]
        if conflicts:
            sys.exit("未修改：这些选项已有别的内容，为避免覆盖你的设置已停止：" + ", ".join(conflicts))
        if backup is None:
            backup = {"before": current}
        backup["applied"] = ours
        save_backup(backup)
        psql("BEGIN;\n" + "".join(
            f"INSERT INTO options (key, value) VALUES ('{key}', {quote(ours[key])}) "
            f"ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;\n" for key in KEYS) + "COMMIT;\n")
        print("已写入 SystemName、Logo、HomePageContent；New API 约 60 秒内自动加载，之后刷新首页即可。")
        return

    if action == "restore":
        if backup is None:
            sys.exit("没有备份文件，无需恢复。")
        statements, skipped = [], []
        for key in KEYS:
            if current[key] != applied.get(key):
                if current[key] != backup["before"][key]:
                    skipped.append(key)
                continue
            before = backup["before"][key]
            if before is None:
                statements.append(f"DELETE FROM options WHERE key = '{key}';\n")
            else:
                statements.append(f"UPDATE options SET value = {quote(before)} WHERE key = '{key}';\n")
        if statements:
            psql("BEGIN;\n" + "".join(statements) + "COMMIT;\n")
            subprocess.run(COMPOSE + ["restart", "new-api"], check=True)
        if skipped:
            print("这些选项在应用后被改过，保留现状未恢复：" + ", ".join(skipped))
            return
        os.remove(BACKUP)
        print("已恢复为应用前的站点设置。")
        return

    sys.exit("用法：branding.py status | apply | restore")


if __name__ == "__main__":
    main()
