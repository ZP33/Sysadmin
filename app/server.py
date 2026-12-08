"""
Minimal OCPP 1.6J mock server (CSMS) with a live status page.

Endpoints:
  ws://<host>:<port>/OCPP1_6/<id>   OCPP WebSocket (subprotocol ocpp1.6), ids CP-001 ... CP-100 only
  http://<host>:<port>/             status page, refreshes every 2 s
  http://<host>:<port>/api/status   charger states as JSON
  http://<host>:<port>/api/logs     recent OCPP messages as JSON (?since=<seq>)
  http://<host>:<port>/health       200 OK

Config (env vars):
  OCPP_HOST           bind address        (default 0.0.0.0)
  OCPP_PORT           listen port         (default 9000)
  HEARTBEAT_INTERVAL  seconds sent to CPs (default 30)
  LOG_LEVEL           INFO logs every message, WARNING only problems (default INFO)
  LOG_BUFFER          OCPP messages kept in memory for the page (default 1000)
"""

import asyncio
import itertools
import json
import logging
import os
import signal
import time
from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

HOST = os.getenv("OCPP_HOST", "0.0.0.0")
PORT = int(os.getenv("OCPP_PORT", "9000"))
HEARTBEAT_INTERVAL = int(os.getenv("HEARTBEAT_INTERVAL", "30"))
LOG_BUFFER = int(os.getenv("LOG_BUFFER", "1000"))
PATH_PREFIX = "/OCPP1_6/"

# Registered charge points: CP-001 ... CP-100. Any other id is rejected at the handshake.
ALLOWED_IDS = tuple(f"CP-{n:03d}" for n in range(1, 101))

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("csms")

transaction_ids = itertools.count(1)

# Recent OCPP traffic and connection events for the status page (newest last)
events: deque = deque(maxlen=LOG_BUFFER)
event_seq = itertools.count(1)


def record(cp_id: str, kind: str, action: str, detail="") -> None:
    """kind: in (CP -> CSMS), out (CSMS -> CP), error, event (connect/disconnect/rejected)."""
    if not isinstance(detail, str):
        detail = json.dumps(detail, separators=(",", ":"))
    events.append({"seq": next(event_seq), "ts": time.time(), "cp": cp_id[:64],
                   "kind": kind, "action": action, "detail": detail[:500]})


class CPState:
    def __init__(self):
        self.ws = None              # current connection, None when offline
        self.remote = None
        self.connected_at = None    # epoch seconds
        self.last_seen = None       # epoch seconds of last message
        self.status = "Unknown"     # last StatusNotification for connector 1
        self.transaction_id = None


state = {cp_id: CPState() for cp_id in ALLOWED_IDS}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def snapshot() -> dict:
    cps = []
    for cp_id in ALLOWED_IDS:
        s = state[cp_id]
        online = s.ws is not None
        cps.append({
            "id": cp_id,
            "online": online,
            "status": s.status if online else "Offline",
            "remote": s.remote,
            "connected_at": s.connected_at,
            "last_seen": s.last_seen,
            "transaction_id": s.transaction_id if online else None,
        })
    return {"now": time.time(), "total": len(cps), "online": sum(c["online"] for c in cps),
            "charge_points": cps}


def handle(cp_id: str, action: str, payload: dict) -> dict | None:
    """Return the CALLRESULT payload for an action (None = unsupported) and track CP state."""
    s = state[cp_id]
    if action == "BootNotification":
        return {"status": "Accepted", "currentTime": now_iso(), "interval": HEARTBEAT_INTERVAL}
    if action == "Heartbeat":
        return {"currentTime": now_iso()}
    if action == "StatusNotification":
        if payload.get("connectorId", 0) >= 1:
            s.status = str(payload.get("status", "Unknown"))
        return {}
    if action == "MeterValues":
        return {}
    if action == "Authorize":
        return {"idTagInfo": {"status": "Accepted"}}
    if action == "StartTransaction":
        s.transaction_id = next(transaction_ids)
        return {"transactionId": s.transaction_id, "idTagInfo": {"status": "Accepted"}}
    if action == "StopTransaction":
        s.transaction_id = None
        return {"idTagInfo": {"status": "Accepted"}}
    return None


def respond(connection, status, body: str, content_type: str):
    response = connection.respond(status, body)
    del response.headers["Content-Type"]
    response.headers["Content-Type"] = content_type
    response.headers["Cache-Control"] = "no-store"
    return response


def process_request(connection, request):
    """Plain HTTP routes, and id check before the WebSocket handshake."""
    parts = urlsplit(request.path)
    path = parts.path
    if path == "/":
        return respond(connection, HTTPStatus.OK, STATUS_PAGE, "text/html; charset=utf-8")
    if path == "/api/status":
        return respond(connection, HTTPStatus.OK, json.dumps(snapshot()), "application/json")
    if path == "/api/logs":
        try:
            since = int(parse_qs(parts.query).get("since", ["0"])[0])
        except ValueError:
            since = 0
        entries = [e for e in events if e["seq"] > since][-500:]
        last = events[-1]["seq"] if events else 0
        return respond(connection, HTTPStatus.OK, json.dumps({"last": last, "entries": entries}),
                       "application/json")
    if path == "/health":
        return connection.respond(HTTPStatus.OK, "OK\n")
    if not path.startswith(PATH_PREFIX) or path == PATH_PREFIX:
        return connection.respond(HTTPStatus.NOT_FOUND, "Use /OCPP1_6/<charge_point_id>\n")
    cp_id = path[len(PATH_PREFIX):]
    if cp_id not in state:
        log.warning("[%s] rejected: unknown charge point id", cp_id)
        record(cp_id, "event", "Rejected", "unknown charge point id (HTTP 404)")
        return connection.respond(HTTPStatus.NOT_FOUND, f"Unknown charge point id: {cp_id}\n")
    return None  # continue with the WebSocket handshake


async def handler(ws):
    cp_id = ws.request.path.split("?", 1)[0][len(PATH_PREFIX):]
    if ws.subprotocol != "ocpp1.6":
        log.warning("[%s] rejected: missing ocpp1.6 subprotocol", cp_id)
        record(cp_id, "event", "Rejected", "missing ocpp1.6 subprotocol")
        await ws.close(1002, "ocpp1.6 subprotocol required")
        return

    s = state[cp_id]
    remote = f"{ws.remote_address[0]}:{ws.remote_address[1]}"
    if s.ws is not None:
        # Same behaviour as most real CSMS: the newer connection replaces the older one
        log.warning("[%s] DUPLICATE id from %s, closing previous connection from %s",
                    cp_id, remote, s.remote)
        record(cp_id, "event", "Duplicate", f"new connection from {remote}, closing {s.remote}")
        await s.ws.close(1008, "replaced by new connection with same id")

    s.ws, s.remote, s.status, s.transaction_id = ws, remote, "Unknown", None
    s.connected_at = s.last_seen = time.time()
    log.info("[%s] connected from %s (%d online)", cp_id, remote, sum(x.ws is not None for x in state.values()))
    record(cp_id, "event", "Connected", f"from {remote}")
    try:
        async for raw in ws:
            s.last_seen = time.time()
            try:
                msg = json.loads(raw)
                msg_type, unique_id, action = msg[0], msg[1], msg[2]
                payload = msg[3] if len(msg) > 3 else {}
            except (ValueError, IndexError, TypeError):
                log.warning("[%s] malformed message: %r", cp_id, raw)
                record(cp_id, "error", "Malformed", str(raw))
                continue
            if msg_type != 2:  # this server never sends CALLs, so ignore anything else
                continue

            log.info("[%s] %s %s", cp_id, action, payload)
            record(cp_id, "in", action, payload)
            result = handle(cp_id, action, payload)
            if result is None:
                response = [4, unique_id, "NotImplemented", f"{action} not supported", {}]
            else:
                response = [3, unique_id, result]
            await ws.send(json.dumps(response))
            if result is None:
                record(cp_id, "error", action, f"CALLERROR NotImplemented: {action} not supported")
            else:
                record(cp_id, "out", action, result)
    except ConnectionClosed:
        pass
    finally:
        if s.ws is ws:
            s.ws = None
        record(cp_id, "event", "Disconnected", f"close code {ws.close_code}")
        log.info("[%s] disconnected (%d online)", cp_id, sum(x.ws is not None for x in state.values()))


STATUS_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OCPP mock CSMS</title>
<style>
  :root { --bg:#f6f7f9; --fg:#1d2330; --muted:#6b7385; --tile:#ffffff; --border:#dde1e8;
          --ok:#1f9d55; --charging:#2b6cb0; --warn:#c27c0e; --off:#a0a7b4; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#12151b; --fg:#e6e9ef; --muted:#8a93a6; --tile:#1b2029; --border:#2a313d;
            --ok:#38c172; --charging:#4f9ef0; --warn:#f0a63a; --off:#4a5262; }
  }
  * { box-sizing: border-box; }
  body { margin:0; padding:24px; background:var(--bg); color:var(--fg);
         font: 14px/1.4 system-ui, -apple-system, "Segoe UI", sans-serif; }
  header { display:flex; flex-wrap:wrap; align-items:baseline; gap:16px; margin-bottom:16px; }
  h1 { font-size:18px; margin:0; }
  #summary { font-size:28px; font-weight:600; }
  #err { color:var(--warn); }
  .legend { display:flex; gap:14px; color:var(--muted); margin-bottom:16px; flex-wrap:wrap; }
  .legend span::before { content:""; display:inline-block; width:10px; height:10px; border-radius:2px;
                         margin-right:6px; background:var(--c); }
  #grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(112px, 1fr)); gap:8px; }
  .tile { background:var(--tile); border:1px solid var(--border); border-left:5px solid var(--c);
          border-radius:6px; padding:8px 10px; cursor:pointer; }
  .tile.off { opacity:.6; }
  .tile.sel { outline:2px solid var(--charging); outline-offset:1px; opacity:1; }
  .id { font-weight:600; font-variant-numeric:tabular-nums; }
  .st { color:var(--c); font-weight:500; }
  .t { color:var(--muted); font-size:12px; }
  .ok { --c:var(--ok); } .charging { --c:var(--charging); } .warn { --c:var(--warn); } .off { --c:var(--off); }

  section.log { margin-top:28px; }
  .logbar { display:flex; flex-wrap:wrap; align-items:center; gap:10px; margin-bottom:8px; }
  .logbar h2 { font-size:16px; margin:0 6px 0 0; }
  .logbar input[type=search], .logbar button {
    padding:6px 10px; border:1px solid var(--border); border-radius:6px;
    background:var(--tile); color:var(--fg); font:inherit; }
  .logbar input[type=search] { flex:1 1 220px; max-width:340px; }
  .logbar button { cursor:pointer; }
  .logbar label { color:var(--muted); display:flex; gap:6px; align-items:center; }
  #log { background:var(--tile); border:1px solid var(--border); border-radius:6px;
         max-height:50vh; overflow:auto;
         font:12px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  .row { display:grid; grid-template-columns:96px 64px 84px 150px 1fr; gap:8px;
         padding:3px 10px; border-bottom:1px solid var(--border); }
  .row:last-child { border-bottom:none; }
  .row .t { font-size:12px; }
  .row .d { color:var(--muted); white-space:pre-wrap; word-break:break-all; }
  .row.in .k { color:var(--muted); }
  .row.out .k { color:var(--ok); }
  .row.error .k, .row.error .a { color:var(--warn); }
  .row.event .k, .row.event .a { color:var(--charging); font-weight:600; }
  .empty { padding:10px; color:var(--muted); }
  @media (max-width: 640px) {
    body { padding:14px; }
    .row { grid-template-columns:auto auto auto 1fr; }
    .row .d { grid-column:1 / -1; }
  }
</style>
</head>
<body>
<header><h1>OCPP mock CSMS</h1><div id="summary">-</div><div id="err"></div></header>
<div class="legend">
  <span class="ok">Available</span><span class="charging">Charging</span>
  <span class="warn">Other status</span><span class="off">Offline</span>
</div>
<div id="grid"></div>

<section class="log">
  <div class="logbar">
    <h2>OCPP log</h2>
    <input id="filter" type="search" placeholder="Filter: charger, action or text (click a tile)">
    <button id="clear" type="button">Show all</button>
    <label><input id="pause" type="checkbox"> Pause</label>
    <span id="count" class="t"></span>
  </div>
  <div id="log"></div>
</section>

<script>
const MAX_LOG = 500;
const grid = document.getElementById("grid");
const summary = document.getElementById("summary");
const err = document.getElementById("err");
const logEl = document.getElementById("log");
const filterEl = document.getElementById("filter");
const pauseEl = document.getElementById("pause");
const countEl = document.getElementById("count");
const DIR = { in: "CP → CSMS", out: "CSMS → CP", error: "ERROR", event: "EVENT" };

let lastStatus = null;
let entries = [];
let lastSeq = 0;

function ago(s) {
  s = Math.max(0, Math.floor(s));
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "m";
  return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m";
}
function clock(ts) {
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString([], { hour12: false }) + "." + String(d.getMilliseconds()).padStart(3, "0");
}
function cls(cp) {
  if (!cp.online) return "off";
  if (cp.status === "Charging") return "charging";
  if (cp.status === "Available") return "ok";
  return "warn";
}
function div(className, text) {
  const el = document.createElement("div");
  el.className = className;
  el.textContent = text;
  return el;
}

function tile(cp, now) {
  const selected = filterEl.value.trim() === cp.id;
  const el = div("tile " + cls(cp) + (selected ? " sel" : ""), "");
  const when = cp.online ? "up " + ago(now - cp.connected_at)
             : cp.last_seen ? "seen " + ago(now - cp.last_seen) + " ago" : "never connected";
  el.append(div("id", cp.id), div("st", cp.status), div("t", when));
  el.title = [cp.remote && "from " + cp.remote, cp.transaction_id && "transaction " + cp.transaction_id,
              "click to filter the log"].filter(Boolean).join("\n");
  el.onclick = () => { filterEl.value = selected ? "" : cp.id; renderAll(); };
  return el;
}
function renderGrid() {
  if (!lastStatus) return;
  summary.textContent = lastStatus.online + " / " + lastStatus.total + " online";
  grid.replaceChildren(...lastStatus.charge_points.map(cp => tile(cp, lastStatus.now)));
}
function renderLog() {
  const f = filterEl.value.trim().toLowerCase();
  const shown = f ? entries.filter(e => (e.cp + " " + e.action + " " + e.detail).toLowerCase().includes(f))
                  : entries;
  const rows = shown.slice().reverse().map(e => {
    const row = div("row " + e.kind, "");
    row.append(div("t", clock(e.ts)), div("c", e.cp), div("k", DIR[e.kind] || e.kind),
               div("a", e.action), div("d", e.detail));
    return row;
  });
  logEl.replaceChildren(...(rows.length ? rows
    : [div("empty", f ? "No log entries match the filter." : "No messages yet.")]));
  countEl.textContent = shown.length + " of " + entries.length + " entries (newest first)"
                        + (pauseEl.checked ? ", paused" : "");
}
function renderAll() { renderGrid(); renderLog(); }

async function refreshStatus() {
  const r = await fetch("api/status", { cache: "no-store" });
  lastStatus = await r.json();
  renderGrid();
}
async function refreshLog() {
  const r = await fetch("api/logs?since=" + lastSeq, { cache: "no-store" });
  const d = await r.json();
  if (d.last < lastSeq) { entries = []; lastSeq = 0; return refreshLog(); }  // server restarted
  if (d.entries.length) {
    entries.push(...d.entries);
    if (entries.length > MAX_LOG) entries = entries.slice(-MAX_LOG);
  }
  lastSeq = d.last;
  if (!pauseEl.checked) renderLog();
}
async function refresh() {
  try {
    await Promise.all([refreshStatus(), refreshLog()]);
    err.textContent = "";
  } catch (e) {
    err.textContent = "Server unreachable, retrying...";
  }
}

filterEl.addEventListener("input", renderAll);
document.getElementById("clear").onclick = () => { filterEl.value = ""; renderAll(); };
pauseEl.onchange = renderLog;
refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


async def main():
    loop = asyncio.get_running_loop()
    stop = loop.create_future()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: stop.done() or stop.set_result(None))

    async with serve(handler, HOST, PORT, subprotocols=["ocpp1.6"], process_request=process_request,
                     compression=None):
        log.warning("Listening on %s:%s, status page at http://%s:%s/", HOST, PORT, HOST, PORT)
        await stop
    log.warning("Shut down cleanly")


if __name__ == "__main__":
    asyncio.run(main())
