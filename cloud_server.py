"""
Dummy Cloud — the always-on piece of your assistant.

Deploy this to Render.com (free tier). It runs independently of your laptop:
- Holds reminders & timers
- Checks them in the background and pushes phone alerts via ntfy.sh
- Serves the JSON API + mobile dashboard your phone/KWGT widget reads from

Your laptop's alexa.py talks to this server over the internet whenever you
set a reminder/timer by voice — it doesn't need to stay on for the reminder
to still fire and reach your phone later.
"""

import os
import re
import json
import time
import base64
import logging
import threading
from flask import Flask, jsonify, request, render_template_string, Response

app = Flask(__name__)

# ── Config (set these as environment variables in Render's dashboard) ────────
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip().strip("\"'")   # same topic as your phone's ntfy app
# Shared secret so strangers can't add reminders. If it is not set, the write endpoints stay locked.
API_SECRET = os.environ.get("API_SECRET", "").strip().strip("\"'")

DATA_FILE = "data.json"

reminders = []       # [{"time": "HH:MM", "message": str}]
timers = []          # [{"id": int, "label": str, "end_time": float}]
_next_timer_id = 1
lock = threading.Lock()


# ── Persistence (survives sleep/wake; wiped only on a fresh redeploy) ────────
def load_data():
    global reminders, timers, _next_timer_id
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE) as f:
                d = json.load(f)
            reminders = d.get("reminders", [])
            timers = d.get("timers", [])
            _next_timer_id = d.get("next_timer_id", 1)
        except (json.JSONDecodeError, OSError):
            pass


def save_data():
    with open(DATA_FILE, "w") as f:
        json.dump({"reminders": reminders, "timers": timers, "next_timer_id": _next_timer_id}, f)


# ── Phone push notifications ──────────────────────────────────────────────
def _ascii(text):
    """HTTP headers cannot carry emoji; an emoji title used to crash this thread."""
    return text.encode("ascii", "ignore").decode("ascii").strip() or "Dummy"


def send_phone_alert(title, message, tag="alarm_clock"):
    """Returns 'no-topic', 'ok' or 'failed'. Never raises."""
    if not NTFY_TOPIC:
        print("ntfy alert skipped: NTFY_TOPIC is not set on this server")
        return "no-topic"
    import requests
    try:
        r = requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": _ascii(title), "Priority": "urgent", "Tags": tag},
            timeout=8,
        )
        if r.status_code != 200:
            print(f"ntfy push rejected ({r.status_code}): {r.text[:200]}")
            return "failed"
        return "ok"
    except Exception as e:
        print(f"ntfy push failed: {e}")
        return "failed"


# ── Auth ──────────────────────────────────────────────────────────────────
def check_auth():
    import hmac
    sent = request.headers.get("X-API-Key", "")
    return bool(API_SECRET) and hmac.compare_digest(sent, API_SECRET)


# ── Live mirror of the laptop (face state + conversation) ─────────────────
# The laptop posts a heartbeat every second or two while it runs. The page
# shows it as online while heartbeats keep arriving, offline otherwise.
# The conversation is private: it is only returned to someone who sends the secret.
ONLINE_SECONDS = 25
LIVE = {"state": "idle", "conversation": [], "system": None, "ts": 0.0}
live_lock = threading.Lock()


def _clean_system(raw):
    """Keep only plain numbers/booleans from the laptop's system readings."""
    if not isinstance(raw, dict):
        return None

    def num(v, hi):
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= hi else None

    def flag(v):
        return v if isinstance(v, bool) else None
    return {"battery": num(raw.get("battery"), 100), "charging": flag(raw.get("charging")),
            "cpu": num(raw.get("cpu"), 100), "ram": num(raw.get("ram"), 100),
            "disk": num(raw.get("disk"), 100), "disk_free_gb": num(raw.get("disk_free_gb"), 10_000_000),
            "online": flag(raw.get("online"))}


@app.route("/api/heartbeat", methods=["POST"])
def heartbeat():
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(force=True, silent=True) or {}
    state = body.get("state") if body.get("state") in ("idle", "listening", "thinking", "speaking") else "idle"
    convo = []
    for m in (body.get("conversation") or [])[-20:]:
        if isinstance(m, dict):
            convo.append({"speaker": str(m.get("speaker", ""))[:20], "text": str(m.get("text", ""))[:600]})
    with live_lock:
        LIVE.update(state=state, conversation=convo, system=_clean_system(body.get("system")), ts=time.time())
    return jsonify({"ok": True})


@app.route("/api/live")
def live():
    now = time.time()
    with live_lock:
        snap = dict(LIVE)
    online = snap["ts"] > 0 and now - snap["ts"] < ONLINE_SECONDS
    authorized = check_auth()
    out = {
        "online": online,
        "state": snap["state"] if online else "offline",
        "last_seen": int(now - snap["ts"]) if snap["ts"] else None,
        "locked": not authorized,
        "system": snap["system"],
    }
    if authorized:
        out["conversation"] = snap["conversation"]
    resp = jsonify(out)
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ── Background checker thread ──────────────────────────────────────────────
STALE_SECONDS = 900   # an alert more than 15 minutes late is dropped (the server was asleep)


def process_due(now=None):
    """Remove finished reminders/timers, and alert for those whose laptop asked
    the cloud to notify (the laptop normally schedules the alert on ntfy itself)."""
    now = now or time.time()
    now_str = time.strftime("%H:%M", time.gmtime(now))   # reminders from the laptop are in UTC
    with lock:
        due = [r for r in reminders
               if (r["fire_at"] <= now if r.get("fire_at") else r["time"] == now_str)]
        for r in due:
            reminders.remove(r)
        done = [t for t in timers if t["end_time"] <= now]
        for t in done:
            timers.remove(t)
        if due or done:
            save_data()
    for r in due:
        late = now - r["fire_at"] if r.get("fire_at") else 0
        if r.get("notify", True) and late < STALE_SECONDS:
            send_phone_alert("Reminder", r["message"], tag="alarm_clock")
    for t in done:
        if t.get("notify", True) and now - t["end_time"] < STALE_SECONDS:
            send_phone_alert("Timer done", f"{t['label']} is up.", tag="stopwatch")
    return len(due), len(done)


def checker_loop(once=False):
    while True:
        try:
            process_due()
        except Exception as e:      # one bad iteration must never kill the thread
            print(f"checker error (continuing): {e}")
        if once:
            return
        time.sleep(10)


# ── API ─────────────────────────────────────────────────────────────────────
@app.route("/api/reminders", methods=["POST"])
def add_reminder():
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(force=True)
    time_str = body.get("time", "")
    message = body.get("message", "reminder")
    display_time = body.get("display_time", time_str)  # falls back to raw time if not provided
    fire_at = body.get("fire_at")
    if not re.match(r"^\d{2}:\d{2}$", time_str):
        return jsonify({"error": "time must be HH:MM"}), 400
    if fire_at is not None and not isinstance(fire_at, (int, float)):
        return jsonify({"error": "fire_at must be a unix timestamp"}), 400
    rid = body.get("id")
    rid = rid if isinstance(rid, str) and 0 < len(rid) <= 40 else None
    with lock:
        if rid:                                   # the laptop re-sends a repeating reminder: replace, never duplicate
            reminders[:] = [r for r in reminders if r.get("id") != rid]
        reminders.append({"time": time_str, "message": message, "display_time": display_time,
                          "fire_at": fire_at, "notify": body.get("notify", True), "id": rid})
        save_data()
    return jsonify({"ok": True})


@app.route("/api/reminders/cancel", methods=["POST"])
def cancel_reminder():
    """The laptop cancelled a reminder: take it off the phone dashboard too. Reminders without an id are never touched."""
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    rid = (request.get_json(force=True, silent=True) or {}).get("id")
    with lock:
        before = len(reminders)
        if isinstance(rid, str) and rid:
            reminders[:] = [r for r in reminders if r.get("id") != rid]
        removed = before - len(reminders)
        if removed:
            save_data()
    return jsonify({"ok": True, "removed": removed})


@app.route("/api/test-alert", methods=["POST"])
def test_alert():
    """Lets the laptop check that this server can really reach your phone."""
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    result = send_phone_alert("Dummy test", "Test alert from the cloud server")
    return jsonify({"topic_configured": bool(NTFY_TOPIC), "sent": result == "ok"})


@app.route("/api/timers", methods=["POST"])
def add_timer():
    global _next_timer_id
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    body = request.get_json(force=True)
    seconds = body.get("seconds")
    label = body.get("label", "Timer")
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return jsonify({"error": "seconds must be a positive number"}), 400
    with lock:
        timer_id = _next_timer_id
        _next_timer_id += 1
        lid = body.get("lid")
        timers.append({"id": timer_id, "label": label, "end_time": time.time() + seconds,
                       "notify": body.get("notify", True), "lid": lid if isinstance(lid, int) and not isinstance(lid, bool) else None})
        save_data()
    return jsonify({"ok": True, "id": timer_id})


@app.route("/api/timers/cancel", methods=["POST"])
def cancel_timer():
    """The laptop cancelled a timer: take it off the phone dashboard. Timers without a laptop id are never touched."""
    if not check_auth():
        return jsonify({"error": "unauthorized"}), 401
    lid = (request.get_json(force=True, silent=True) or {}).get("lid")
    with lock:
        before = len(timers)
        if isinstance(lid, int) and not isinstance(lid, bool):
            timers[:] = [t for t in timers if t.get("lid") != lid]
        removed = before - len(timers)
        if removed:
            save_data()
    return jsonify({"ok": True, "removed": removed})


def _format_remaining(seconds_left):
    seconds_left = max(0, int(seconds_left))
    mins, secs = divmod(seconds_left, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins}m"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


@app.route("/api/status")
def api_status():
    """Public read-only status — no auth, so your phone/KWGT can poll it freely."""
    with lock:
        now = time.time()
        rem = [{"time": r.get("display_time", r["time"]), "message": r["message"]} for r in reminders]
        tim = [{"label": t["label"], "remaining": _format_remaining(t["end_time"] - now)} for t in timers]
    return jsonify({"reminders": rem, "timers": tim})


@app.route("/healthz")
def healthz():
    """Hit this from a free keep-alive pinger (e.g. cron-job.org) every ~10 min
    so Render's free tier doesn't spin the service down to sleep."""
    return "ok"


DASHBOARD_HTML = """
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
    <meta name="theme-color" content="#060810">
    <title>Dummy</title>
    <link rel="manifest" href="/manifest.json">
    <link rel="apple-touch-icon" href="/icon-192.png">
    <link rel="icon" href="/icon-192.png">
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700;900&family=Share+Tech+Mono&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg: #060810;
            --cyan: #3cfff5;
            --magenta: #ff3cdc;
            --card: #0d111c;
            --dim: #5a6a7a;
        }
        * { box-sizing: border-box; }
        body {
            margin: 0;
            min-height: 100vh;
            background:
                linear-gradient(rgba(60,255,245,0.05) 1px, transparent 1px) 0 0 / 100% 36px,
                linear-gradient(90deg, rgba(60,255,245,0.05) 1px, transparent 1px) 0 0 / 36px 100%,
                var(--bg);
            color: #e8fbfa;
            font-family: 'Share Tech Mono', monospace;
            padding: 24px 18px 60px;
            padding-top: calc(24px + env(safe-area-inset-top, 0px));
            padding-bottom: calc(60px + env(safe-area-inset-bottom, 0px));
        }
        h1 {
            font-family: 'Orbitron', sans-serif;
            font-weight: 900;
            font-size: 1.7em;
            letter-spacing: 3px;
            margin: 0 0 4px;
            color: #eafffe;
            text-shadow: 0 0 6px var(--cyan), 0 0 22px rgba(60,255,245,0.55);
        }
        .status-line {
            color: var(--dim);
            font-size: 0.8em;
            letter-spacing: 1px;
            margin-bottom: 26px;
        }
        .dot {
            display: inline-block;
            width: 8px; height: 8px;
            border-radius: 50%;
            background: var(--cyan);
            box-shadow: 0 0 8px var(--cyan);
            margin-right: 6px;
            animation: pulse 1.6s infinite ease-in-out;
        }
        @keyframes pulse {
            0%, 100% { opacity: 1; }
            50% { opacity: 0.35; }
        }
        h2 {
            font-family: 'Orbitron', sans-serif;
            font-size: 0.78em;
            letter-spacing: 3px;
            text-transform: uppercase;
            color: var(--magenta);
            text-shadow: 0 0 10px rgba(255,60,220,0.5);
            margin: 28px 0 10px;
            border-bottom: 1px solid rgba(255,60,220,0.25);
            padding-bottom: 6px;
        }
        .card {
            position: relative;
            background: var(--card);
            border: 1px solid rgba(60,255,245,0.25);
            border-radius: 10px;
            padding: 14px 16px;
            margin-bottom: 10px;
            box-shadow: 0 0 0 1px rgba(60,255,245,0.03), 0 0 18px rgba(60,255,245,0.08) inset;
            overflow: hidden;
        }
        .card::before {
            content: "";
            position: absolute;
            left: 0; top: 0; bottom: 0;
            width: 3px;
            background: linear-gradient(var(--cyan), var(--magenta));
            box-shadow: 0 0 8px var(--cyan);
        }
        .time {
            color: var(--cyan);
            font-weight: bold;
            text-shadow: 0 0 6px rgba(60,255,245,0.6);
        }
        .empty {
            color: var(--dim);
            font-style: italic;
            font-size: 0.9em;
        }
        ::-webkit-scrollbar { width: 0; }

        /* ── Jarvis-style face ── */
        .face-wrap {
            position: relative;
            width: 170px; height: 170px;
            margin: 10px auto 6px;
        }
        .ring {
            position: absolute;
            inset: 0;
            border-radius: 50%;
            border: 2px solid var(--magenta);
            box-shadow: 0 0 10px rgba(255,60,220,0.45);
            animation: spin 7s linear infinite;
            transition: border-color 0.4s, box-shadow 0.4s, animation-duration 0.4s;
        }
        .ring-inner {
            inset: 26px;
            border-color: var(--cyan);
            box-shadow: 0 0 10px rgba(60,255,245,0.45);
            animation: spin-rev 5s linear infinite;
        }
        @keyframes spin { to { transform: rotate(360deg); } }
        @keyframes spin-rev { to { transform: rotate(-360deg); } }
        .core {
            position: absolute;
            inset: 58px;
            border-radius: 50%;
            background: radial-gradient(circle, rgba(60,255,245,0.85), rgba(60,255,245,0.05) 70%);
            filter: blur(1px);
            animation: breathe 3.2s ease-in-out infinite;
            transition: background 0.4s;
        }
        @keyframes breathe {
            0%, 100% { transform: scale(0.82); opacity: 0.65; }
            50%      { transform: scale(1.05); opacity: 1; }
        }
        .bars {
            position: absolute;
            bottom: -22px; left: 50%;
            transform: translateX(-50%);
            display: flex;
            align-items: flex-end;
            gap: 4px;
            height: 24px;
            opacity: 0;
            transition: opacity 0.25s;
        }
        .bars span {
            width: 4px;
            background: var(--cyan);
            box-shadow: 0 0 6px var(--cyan);
            border-radius: 2px;
            animation: bar 0.55s ease-in-out infinite;
        }
        .bars span:nth-child(1){ animation-delay: 0s; }
        .bars span:nth-child(2){ animation-delay: 0.1s; }
        .bars span:nth-child(3){ animation-delay: 0.2s; }
        .bars span:nth-child(4){ animation-delay: 0.1s; }
        .bars span:nth-child(5){ animation-delay: 0s; }
        @keyframes bar { 0%, 100% { height: 5px; } 50% { height: 22px; } }

        .state-label {
            text-align: center;
            font-family: 'Orbitron', sans-serif;
            font-size: 0.7em;
            letter-spacing: 3px;
            color: var(--dim);
            margin-bottom: 18px;
            transition: color 0.3s;
        }

        /* listening — brighter, faster cyan rings */
        body[data-state="listening"] .ring {
            border-color: var(--cyan);
            box-shadow: 0 0 16px var(--cyan);
            animation-duration: 2.2s;
        }
        body[data-state="listening"] .ring-inner { animation-duration: 1.6s; }
        body[data-state="listening"] .state-label { color: var(--cyan); text-shadow: 0 0 6px var(--cyan); }

        /* thinking — fast magenta dashed spin */
        body[data-state="thinking"] .ring {
            border-style: dashed;
            animation-duration: 0.9s;
        }
        body[data-state="thinking"] .ring-inner {
            border-style: dashed;
            animation-duration: 0.7s;
        }
        body[data-state="thinking"] .core {
            background: radial-gradient(circle, rgba(255,60,220,0.85), rgba(255,60,220,0.05) 70%);
            animation-duration: 0.8s;
        }
        body[data-state="thinking"] .state-label { color: var(--magenta); text-shadow: 0 0 6px var(--magenta); }

        /* speaking — pulsing core + waveform bars */
        body[data-state="speaking"] .core { animation: speak 0.4s ease-in-out infinite; }
        @keyframes speak {
            0%, 100% { transform: scale(0.88); }
            50%      { transform: scale(1.22); }
        }
        body[data-state="speaking"] .bars { opacity: 1; }
        body[data-state="speaking"] .state-label { color: var(--cyan); text-shadow: 0 0 6px var(--cyan); }

        .chat-log {
            max-height: 240px;
            overflow-y: auto;
            display: flex;
            flex-direction: column;
            gap: 8px;
        }
        .chat-line {
            padding: 8px 12px;
            border-radius: 8px;
            font-size: 0.85em;
            line-height: 1.4;
            max-width: 88%;
        }
        .chat-line.you {
            align-self: flex-end;
            background: rgba(255,60,220,0.08);
            border: 1px solid rgba(255,60,220,0.3);
            color: #ffe3f8;
        }
        .chat-line.dummy {
            align-self: flex-start;
            background: rgba(60,255,245,0.07);
            border: 1px solid rgba(60,255,245,0.28);
            color: #dafffd;
        }
        .chat-line .who {
            display: block;
            font-size: 0.7em;
            letter-spacing: 1px;
            opacity: 0.6;
            margin-bottom: 2px;
        }
    
        /* ── cloud-only: offline look and the unlock box ── */
        body[data-state="offline"] .ring, body[data-state="offline"] .ring-inner {
            border-color: #3a4655; box-shadow: none; animation-play-state: paused;
        }
        body[data-state="offline"] .core {
            background: radial-gradient(circle, rgba(90,106,122,0.55), rgba(90,106,122,0.05) 70%);
            animation-duration: 6s;
        }
        body[data-state="offline"] .state-label { color: var(--dim); }
        body[data-state="offline"] .dot { background: #566; box-shadow: none; animation: none; }
        .hint { color: var(--dim); font-size: 0.8em; margin-bottom: 8px; }
        .hint.bad { color: var(--magenta); }
        .unlock { display: flex; gap: 8px; }
        .unlock input {
            flex: 1; min-width: 0; padding: 10px 12px; border-radius: 8px;
            background: var(--card); color: #e8fbfa; font-family: inherit; font-size: 1em;
            border: 1px solid rgba(60,255,245,0.3);
        }
        .unlock button {
            padding: 10px 16px; border-radius: 8px; cursor: pointer;
            background: transparent; color: var(--cyan); font-family: inherit; font-size: 1em;
            border: 1px solid var(--cyan);
        }

        /* ── system gauges ── */
        .gauge { margin-bottom: 10px; }
        .gauge .row { display: flex; justify-content: space-between; font-size: 0.78em; letter-spacing: 1px; color: #bfeeed; margin-bottom: 4px; }
        .gauge .track { height: 6px; background: #10202b; border-radius: 3px; overflow: hidden; }
        .gauge .fill { height: 100%; background: linear-gradient(90deg, var(--cyan), var(--magenta)); box-shadow: 0 0 8px var(--cyan); transition: width 0.6s; }
        .gauge.warn .fill { background: var(--magenta); box-shadow: 0 0 8px var(--magenta); }
        .gauge.warn .row { color: var(--magenta); }
    </style>
</head>
<body>
    <h1>DUMMY // SYS</h1>
    <div class="status-line"><span class="dot"></span><span id="statusText">CONNECTING...</span></div>

    <div class="face-wrap">
        <div class="ring"></div>
        <div class="ring ring-inner"></div>
        <div class="core"></div>
        <div class="bars"><span></span><span></span><span></span><span></span><span></span></div>
    </div>
    <div class="state-label" id="stateLabel">CONNECTING</div>

    <h2>Reminders</h2>
    <div id="reminders"><p class="empty">loading...</p></div>

    <h2>Timers</h2>
    <div id="timers"><p class="empty">loading...</p></div>

    <h2>System</h2>
    <div id="system"><p class="empty">loading...</p></div>

    <h2>Conversation</h2>
    <div id="chatArea"><p class="empty">loading...</p></div>

    <script>
    const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const KEY_NAME = 'dummyKey';
    const getKey = () => { try { return localStorage.getItem(KEY_NAME) || ''; } catch (e) { return ''; } };
    const setKey = v => { try { localStorage.setItem(KEY_NAME, v); } catch (e) { /* private mode */ } };
    const ago = sec => sec < 60 ? sec + 's' : sec < 3600 ? Math.floor(sec / 60) + ' min' : Math.floor(sec / 3600) + ' h';

    async function refresh() {
        try {
            const res = await fetch('/api/status', { cache: 'no-store' });
            const data = await res.json();
            document.getElementById('reminders').innerHTML = data.reminders.length
                ? data.reminders.map(r => `<div class="card"><span class="time">${esc(r.time)}</span> — ${esc(r.message)}</div>`).join('')
                : '<p class="empty">no reminders set</p>';
            document.getElementById('timers').innerHTML = data.timers.length
                ? data.timers.map(t => `<div class="card">${esc(t.label)} — <span class="time">${esc(t.remaining)}</span> left</div>`).join('')
                : '<p class="empty">no active timers</p>';
        } catch (e) { /* keep what is on screen if a poll fails */ }
    }


    function gauge(label, pct, extra, warn) {
        if (pct === null || pct === undefined) return '';
        const n = Math.max(0, Math.min(100, Number(pct) || 0));
        return `<div class="gauge${warn ? ' warn' : ''}"><div class="row"><span>${label}</span><span>${n}%${extra ? ' · ' + extra : ''}</span></div><div class="track"><div class="fill" style="width:${n}%"></div></div></div>`;
    }
    function renderSystem(sys, offline) {
        const box = document.getElementById('system');
        if (!sys) { box.innerHTML = `<p class="empty">${offline ? 'laptop offline' : 'no data yet'}</p>`; return; }
        const net = sys.online === null || sys.online === undefined ? 'UNKNOWN' : (sys.online ? 'ONLINE' : 'OFFLINE');
        box.innerHTML =
            gauge('BATTERY', sys.battery, sys.charging ? 'CHARGING' : '', sys.battery != null && sys.battery <= 20 && !sys.charging) +
            gauge('CPU', sys.cpu, '', sys.cpu >= 90) +
            gauge('MEMORY', sys.ram, '', sys.ram >= 90) +
            gauge('DISK', sys.disk, sys.disk_free_gb != null ? sys.disk_free_gb + ' GB FREE' : '', sys.disk >= 90) +
            `<div class="hint">NETWORK: ${net}</div>`;
    }

    let lastSig = '';
    function renderChat(d, key) {
        const sig = JSON.stringify([d.locked, !!key, d.conversation || null]);
        if (sig === lastSig) return;          // unchanged: do not redraw (it would wipe what you are typing)
        lastSig = sig;
        const area = document.getElementById('chatArea');
        if (d.locked) {
            area.innerHTML =
                `<div class="hint${key ? ' bad' : ''}">${key ? 'That secret was not accepted.' : 'The conversation is private. Enter your Dummy secret to view it.'}</div>` +
                `<div class="unlock"><input id="keyInput" type="password" placeholder="secret" autocomplete="off"><button id="keyBtn">Unlock</button></div>`;
            const go = () => { setKey(document.getElementById('keyInput').value.trim()); lastSig = ''; pollLive(); };
            document.getElementById('keyBtn').addEventListener('click', go);
            document.getElementById('keyInput').addEventListener('keydown', e => { if (e.key === 'Enter') go(); });
            return;
        }
        const log = d.conversation || [];
        area.innerHTML = '<div class="chat-log" id="chatLog">' + (log.length
            ? log.map(m => `<div class="chat-line ${m.speaker === 'You' ? 'you' : 'dummy'}"><span class="who">${esc(m.speaker)}</span>${esc(m.text)}</div>`).join('')
            : '<p class="empty">nothing yet. Talk to Dummy on the laptop.</p>') + '</div>';
        const box = document.getElementById('chatLog');
        box.scrollTop = box.scrollHeight;
    }

    async function pollLive() {
        try {
            const key = getKey();
            const res = await fetch('/api/live', { headers: key ? { 'X-API-Key': key } : {}, cache: 'no-store' });
            const d = await res.json();
            document.body.setAttribute('data-state', d.state);
            document.getElementById('stateLabel').textContent = d.online ? d.state.toUpperCase() : 'LAPTOP OFFLINE';
            document.getElementById('statusText').textContent = d.online ? 'LAPTOP ONLINE'
                : d.last_seen === null ? 'LAPTOP OFFLINE — NOT SEEN YET'
                : 'LAPTOP OFFLINE — LAST SEEN ' + ago(d.last_seen).toUpperCase() + ' AGO';
            renderChat(d, key);
            renderSystem(d.online ? d.system : null, !d.online);
        } catch (e) { /* keep the last known state if a poll fails */ }
    }

    refresh();  setInterval(refresh, 5000);
    pollLive(); setInterval(pollLive, 1000);
    </script>
</body>
</html>
"""
ICON_192_B64 = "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"
ICON_512_B64 = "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"

MANIFEST_JSON = {
    "name": "Dummy",
    "short_name": "Dummy",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#060810",
    "theme_color": "#060810",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
    ],
}



@app.route("/")
def dashboard():
    return render_template_string(DASHBOARD_HTML)


@app.route("/manifest.json")
def manifest():
    return jsonify(MANIFEST_JSON)


@app.route("/icon-192.png")
def icon_192():
    return Response(base64.b64decode(ICON_192_B64), mimetype="image/png")


@app.route("/icon-512.png")
def icon_512():
    return Response(base64.b64decode(ICON_512_B64), mimetype="image/png")


load_data()
threading.Thread(target=checker_loop, daemon=True).start()

if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
