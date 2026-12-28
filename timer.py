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
def protect(mode):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    cipher = AESGCM(bytes.fromhex(os.environ.pop("QUOTA_KEY").strip()))
    path = Path("quota.enc")
    context = b"codex-quota-v2"
    if mode == "pack":
        files = [state, *cache.glob("sessions/**/*.jsonl")]
        payload = {str(f.relative_to(cache)): f.read_text() for f in files}
        nonce = os.urandom(12)
        path.write_bytes(nonce + cipher.encrypt(nonce, json.dumps(payload).encode(), context))
        return
    raw = path.read_bytes()
    payload = json.loads(cipher.decrypt(raw[:12], raw[12:], context))
    for name, body in payload.items():
        dest = cache / name
        if not dest.resolve().is_relative_to(cache.resolve()) or not (dest == state or dest.match("*.jsonl")):
            raise ValueError("Unexpected state path")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body)
    print("Authenticated state restored")

if sys.argv[1:] in (["pack"], ["unpack"]):
    protect(sys.argv[1])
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
    if not (6 <= datetime.now(CST).hour <= 23):
        print("Outside daily window (06:00-23:59 CST); skipping")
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
    if any(token.encode() in content for token in json.loads((home/"auth.json").read_text())["tokens"].values() if isinstance(token,str) and len(token)>20):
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
