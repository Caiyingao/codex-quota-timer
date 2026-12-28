from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
import time
import uuid
import shutil
from pathlib import Path

import sys

CST = timezone(timedelta(hours=8))

home = Path(os.environ.get("CODEX_HOME", "."))
cache = Path("quota-state")
cache.mkdir(exist_ok=True)
state = cache / "state.json"
auth_cache = cache / "auth.json"


def parse_auth(raw):
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or not isinstance(tokens.get("refresh_token"), str) or not tokens["refresh_token"]:
        return None
    ts = None
    last = data.get("last_refresh")
    if isinstance(last, str) and last:
        try:
            ts = datetime.fromisoformat(last.replace("Z", "+00:00")).timestamp()
        except ValueError:
            ts = None
    return raw, data, ts


def select_auth():
    secret_entry = parse_auth(os.environ.pop("AUTH", ""))
    cached_entry = parse_auth(auth_cache.read_text()) if auth_cache.exists() else None
    if cached_entry and secret_entry:
        c_ts, s_ts = cached_entry[2], secret_entry[2]
        if c_ts is not None and (s_ts is None or c_ts >= s_ts):
            chosen, source = cached_entry, "cached auth.json"
        else:
            chosen, source = secret_entry, "secret CODEX_AUTH_JSON"
    elif cached_entry:
        chosen, source = cached_entry, "cached auth.json"
    elif secret_entry:
        chosen, source = secret_entry, "secret CODEX_AUTH_JSON"
    else:
        raise SystemExit("No valid Codex auth.json available")
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    target = home / "auth.json"
    target.write_text(chosen[0])
    os.chmod(target, 0o600)
    print(f"Using {source} (last_refresh={chosen[1].get('last_refresh')})")


def capture_auth():
    src = home / "auth.json"
    if not src.exists():
        return
    entry = parse_auth(src.read_text())
    if not entry:
        return
    cache.mkdir(parents=True, exist_ok=True)
    tmp = auth_cache.with_suffix(".tmp")
    tmp.write_text(entry[0])
    os.chmod(tmp, 0o600)
    tmp.replace(auth_cache)
    print(f"Captured auth.json (last_refresh={entry[1].get('last_refresh')})")


def protect(mode):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    cipher = AESGCM(bytes.fromhex(os.environ.pop("QUOTA_KEY").strip()))
    path = Path("quota.enc")
    context = b"codex-quota-v2"
    if mode == "pack":
        files = [f for f in (state, auth_cache, *cache.glob("sessions/**/*.jsonl")) if f.exists()]
        payload = {str(f.relative_to(cache)): f.read_text() for f in files}
        nonce = os.urandom(12)
        path.write_bytes(nonce + cipher.encrypt(nonce, json.dumps(payload).encode(), context))
        print(f"Encrypted state saved ({len(payload)} files)")
        return
    raw = path.read_bytes()
    payload = json.loads(cipher.decrypt(raw[:12], raw[12:], context))
    for name, body in payload.items():
        dest = cache / name
        if not dest.resolve().is_relative_to(cache.resolve()) or not (
            dest == state or dest == auth_cache or dest.match("*.jsonl")
        ):
            raise ValueError("Unexpected state path")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body)
        if dest == auth_cache:
            os.chmod(dest, 0o600)
    print(f"Authenticated state restored ({len(payload)} files)")

if sys.argv[1:] in (["pack"], ["unpack"]):
    protect(sys.argv[1])
    sys.exit(0)
if sys.argv[1:] == ["select-auth"]:
    select_auth()
    sys.exit(0)
if sys.argv[1:] == ["capture-auth"]:
    capture_auth()
    sys.exit(0)

now = lambda: int(time.time())

def save(data):
    tmp = state.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(state)

def limits():
    init = {"clientInfo": {"name": "quota_timer", "version": "1"}}
    with subprocess.Popen(["codex", "app-server"], stdin=-1, stdout=-1,
                          stderr=-3, text=True) as proc:
        try:
            for i, method in enumerate(["initialize", "account/rateLimits/read"]):
                request = dict(id=i, method=method, params=init if not i else {})
                print(json.dumps(request), file=proc.stdin, flush=True)
                for line in proc.stdout:
                    reply = json.loads(line)
                    if reply.get("id") == i:
                        break
                else:
                    raise RuntimeError("Missing response")
            quota = reply["result"]["rateLimits"]
            short, week = quota["primary"], quota["secondary"]
            if (quota["limitId"] != "codex" or short["windowDurationMins"] != 300
                    or week["windowDurationMins"] != 10080):
                raise ValueError("Unexpected quota")
            return short, week["usedPercent"]
        finally:
            proc.kill()

def send(thread_id):
    args = ["codex", "--sandbox", "read-only", "exec", "--skip-git-repo-check",
            "--json", "-c", "model_reasoning_effort='low'"]
    if thread_id:
        args.extend(["resume", thread_id])
    result = subprocess.run(args+["只回复嗨，不使用工具。"], capture_output=True,
                            text=True, timeout=100, check=True)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    thread = next(e["thread_id"] for e in events if e["type"] == "thread.started")
    if not any(e["type"] == "turn.completed" for e in events) or thread != (thread_id or thread):
        raise RuntimeError("Unexpected turn")
    replies = [event["item"]["text"] for event in events if event["type"] == "item.completed"
               and event["item"]["type"] == "agent_message"]
    return thread, replies


def run():
    if os.environ.get("FORCE_SEND") == "true":
        _, replies = send(None)
        if len(replies) != 1 or replies[0].strip().rstrip("。！!") != "嗨":
            raise RuntimeError("Unexpected greeting")
        print("Manual turn completed: 嗨")
        return
    data = json.loads(state.read_text()) if state.exists() else {"after": 0}
    if data.get("pending"):
        raise RuntimeError("Unconfirmed request; automatic sends blocked")
    if data.get("thread"):
        sessions = list(cache.glob("sessions/**/*.jsonl"))
        if len(sessions) != 1 or not sessions[0].name.endswith(data["thread"] + ".jsonl"):
            raise RuntimeError("Missing dedicated session")


        shutil.copytree(cache / "sessions", home / "sessions")
        print("Restored fixed session")
    if os.environ.get("PROBE") == "true":
        limits()
        print("Both windows read")
        return
    if not (6 <= datetime.now(CST).hour < 22):
        print("Outside daily window (06:00-22:00 CST); skipping")
        return
    if os.environ.get("LIVE") == "1" and not data.get("verified"):
        raise RuntimeError("Live state unavailable")
    if now() < data["after"]:
        return
    data["after"] = now() + 3600
    save(data)
    short, used = limits()

    reset = short["resetsAt"] or 0
    if reset > now():
        data["after"] = min(data["after"], reset + 5)
        save(data)
    if not 0 <= used <= 90 or short["usedPercent"] != 0:
        return

    # A moving five-hour horizon can be an idle estimate. A fixed deadline
    # indicates an existing window even when displayed usage rounds to zero.
    if reset > now() and abs(reset - now() - 18000) > 60:
        return
    first = now()
    time.sleep(12)
    before, weekly = limits()
    baseline = before["resetsAt"] or 0
    if before["usedPercent"] != 0 or not 0 <= weekly <= 90:
        return
    if baseline > now():
        if reset <= first or abs(baseline - reset - (now() - first)) > 2:
            return
        if abs(baseline - now() - 18000) > 60:
            return
    # Preserve the fixed thread and block duplicate requests on interruption.
    save({**data, "after": 9999999999, "pending": True})
    start = now()
    thread, _ = send(data.get("thread"))
    finished = now()

    uuid.UUID(thread)
    files = list(home.glob(f"sessions/**/*-{thread}.jsonl"))
    if len(files) != 1:
        raise RuntimeError("Missing rollout")
    session = files[0]
    content = session.read_bytes()
    auth_tokens = json.loads((home / "auth.json").read_text())["tokens"]
    secret_keys = ("id_token", "access_token", "refresh_token", "login_owner_id")
    if any(
        isinstance(auth_tokens.get(k), str)
        and len(auth_tokens[k]) > 20
        and auth_tokens[k].encode() in content
        for k in secret_keys
    ):
        raise RuntimeError("Sensitive session")
    destination = cache / session.relative_to(home)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(content)
    save({**data, "after": 9999999999, "pending": True, "thread": thread})
    observed = None
    for delay in (3, 15, 30):
        time.sleep(delay)
        current, _ = limits()
        deadline = current["resetsAt"] or 0
        if deadline in (reset, baseline) or not start+17995 <= deadline <= finished+18005:
            continue
        # Require a stable deadline across reads, excluding a moving estimate.
        if deadline != observed:
            observed = deadline
            continue
        save(dict(after=start+3600, deadline=deadline, verified=True, thread=thread))
        print("Countdown verified", flush=True)
        return
    raise RuntimeError("Unconfirmed countdown")

run()
