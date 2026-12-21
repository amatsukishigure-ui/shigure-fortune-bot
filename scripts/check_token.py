import os
import json
import pathlib
import datetime
import requests

crisis = pathlib.Path("crisis_flag.txt")
if crisis.exists():
    print("ERROR: 命に関わる言葉のコメントがあります。自動返信していないので確認してください")
    print(crisis.read_text(encoding="utf-8"))
    raise SystemExit(1)

token = os.environ.get("THREADS_ACCESS_TOKEN", "")
if not token:
    print("WARN: THREADS_ACCESS_TOKEN not set")
    raise SystemExit(0)

resp = requests.get(
    "https://graph.threads.net/v1.0/me",
    params={"fields": "id", "access_token": token},
    timeout=10,
)

err_path = pathlib.Path("data/error_log.json")
log = json.loads(err_path.read_text(encoding="utf-8")) if err_path.exists() else []

if resp.ok:
    print(f"Token OK — user_id={resp.json().get('id')}")
else:
    err = resp.json().get("error", {})
    msg = f"TOKEN_INVALID: {err.get('message', 'unknown')} (code={err.get('code')})"
    print(f"ERROR: {msg}")
    log.append({
        "timestamp": datetime.datetime.now().isoformat()[:16],
        "type": "token_health",
        "message": msg,
    })
    err_path.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    raise SystemExit(1)

# 投稿が長時間止まっていないか
history = json.loads(pathlib.Path("data/post_history.json").read_text(encoding="utf-8"))
last = max(datetime.datetime.fromisoformat(h["posted_at"]) for h in history if h.get("posted_at"))
if last.tzinfo is None:
    last = last.replace(tzinfo=datetime.timezone.utc)
hours = (datetime.datetime.now(datetime.timezone.utc) - last).total_seconds() / 3600
if hours > 14:
    print(f"ERROR: 最後の投稿から{hours:.0f}時間経過しています")
    raise SystemExit(1)
print(f"最後の投稿: {hours:.1f}時間前")
