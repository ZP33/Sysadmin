"""
Minimal OCPP 1.6J charge point pool for DevOps exercises.

Runs CP-001 ... CP-<N> in one process. N can be changed at runtime (1-100) through
a control pipe, so you can scale up and down without restarting the container.
Each charge point boots, reports Available, sends heartbeats, now and then runs a
short charging session, and reconnects on its own if the connection drops.

Run:
  python client.py                      # start the pool (CP_COUNT chargers)

Control (from the host):
  echo "scale 50"     | docker exec -i ocpp-client python client.py ctl
  echo "stop CP-007"  | docker exec -i ocpp-client python client.py ctl
  docker exec ocpp-client python client.py ctl status
Results of commands appear in the client's log (docker logs ocpp-client).

Commands:
  scale N        run CP-001 ... CP-N (1-100); extra chargers are stopped
  stop CP-xxx    disconnect one charger (simulates an outage)
  start CP-xxx   connect one charger (any id, e.g. CP-999 to see a rejection)
  status         log which chargers are running

Config (env vars):
  CSMS_URL        base URL, CP id is appended (default ws://localhost:9000/OCPP1_6)
  CP_COUNT        chargers at startup          (default 1)
  CTL_PIPE        control pipe path            (default /tmp/ocpp.ctl)
  SESSION_CHANCE  chance per heartbeat that an idle charger starts a session (default 0.1)
  CA_FILE         CA bundle for wss:// with a private CA (optional)
  VERIFY_SSL      "false" disables TLS verification (default true)
  LOG_LEVEL       INFO logs every message, WARNING only problems (default INFO)
"""

import asyncio
import errno
import json
import logging
import os
import random
import signal
import ssl
import stat
import sys
import uuid
from datetime import datetime, timezone

from websockets.asyncio.client import connect

MAX_CPS = 100
CSMS_URL = os.getenv("CSMS_URL", "ws://localhost:9000/OCPP1_6").rstrip("/")
CP_COUNT = int(os.getenv("CP_COUNT", "1"))
CTL_PIPE = os.getenv("CTL_PIPE", "/tmp/ocpp.ctl")
SESSION_CHANCE = float(os.getenv("SESSION_CHANCE", "0.1"))
CA_FILE = os.getenv("CA_FILE")
VERIFY_SSL = os.getenv("VERIFY_SSL", "true").lower() != "false"

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                    format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
log = logging.getLogger("pool")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def ssl_context():
    if not CSMS_URL.startswith("wss://"):
        return None
    ctx = ssl.create_default_context(cafile=CA_FILE)
    if not VERIFY_SSL:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


# ---------------------------------------------------------------- one charge point

async def call(ws, cp_log, action: str, payload: dict) -> dict:
    """Send a CALL and return the CALLRESULT payload (server never sends CALLs)."""
    await ws.send(json.dumps([2, str(uuid.uuid4()), action, payload]))
    response = json.loads(await ws.recv())
    if response[0] == 4:
        raise RuntimeError(f"{action} failed: {response[2]} {response[3]}")
    cp_log.info("%s -> %s", action, response[2])
    return response[2]


async def status(ws, cp_log, value: str):
    await call(ws, cp_log, "StatusNotification",
               {"connectorId": 1, "errorCode": "NoError", "status": value, "timestamp": now_iso()})


async def charging_session(ws, cp_log):
    await call(ws, cp_log, "Authorize", {"idTag": "TEST_TAG_001"})
    start = await call(ws, cp_log, "StartTransaction",
                       {"connectorId": 1, "idTag": "TEST_TAG_001", "meterStart": 0, "timestamp": now_iso()})
    tx_id = start["transactionId"]
    await status(ws, cp_log, "Charging")
    meter = 0
    for _ in range(random.randint(3, 6)):
        await asyncio.sleep(5)
        meter += random.randint(400, 600)
        await call(ws, cp_log, "MeterValues", {
            "connectorId": 1, "transactionId": tx_id,
            "meterValue": [{"timestamp": now_iso(), "sampledValue": [{"value": str(meter), "unit": "Wh"}]}],
        })
    await call(ws, cp_log, "StopTransaction",
               {"transactionId": tx_id, "meterStop": meter, "timestamp": now_iso()})
    await status(ws, cp_log, "Available")


async def session(cp_id: str, cp_log, on_booted):
    url = f"{CSMS_URL}/{cp_id}"
    cp_log.info("Connecting to %s", url)
    async with connect(url, subprotocols=["ocpp1.6"], ssl=ssl_context(), open_timeout=10) as ws:
        boot = await call(ws, cp_log, "BootNotification",
                          {"chargePointVendor": "DevOpsTest", "chargePointModel": "Sim-1"})
        if boot.get("status") != "Accepted":
            raise RuntimeError(f"Boot not accepted: {boot}")
        on_booted()
        interval = boot.get("interval", 30)
        await status(ws, cp_log, "Available")
        try:
            while True:
                await asyncio.sleep(interval * random.uniform(0.9, 1.1))
                await call(ws, cp_log, "Heartbeat", {})
                if random.random() < SESSION_CHANCE:
                    await charging_session(ws, cp_log)
        except asyncio.CancelledError:
            await ws.close(1000, "charger stopped")  # deliberate stop = normal close, not 1011
            raise


async def charge_point(cp_id: str, start_delay: float):
    """Run one charger forever, reconnecting with backoff, until cancelled."""
    cp_log = logging.getLogger(cp_id)
    await asyncio.sleep(start_delay)
    backoff = 1

    def booted():
        nonlocal backoff
        backoff = 1

    while True:
        try:
            await session(cp_id, cp_log, booted)
            cp_log.warning("Connection closed")
        except asyncio.CancelledError:
            cp_log.info("Stopped")
            raise
        except Exception as e:
            cp_log.warning("%s: %s", type(e).__name__, e)
        delay = min(backoff, 30) * random.uniform(0.5, 1.5)
        backoff = min(backoff * 2, 30)
        cp_log.info("Reconnecting in %.1fs", delay)
        await asyncio.sleep(delay)


# ---------------------------------------------------------------- pool + control

class Pool:
    def __init__(self):
        self.tasks: dict[str, asyncio.Task] = {}

    def start(self, cp_id: str, delay: float = 0.0):
        if cp_id not in self.tasks:
            self.tasks[cp_id] = asyncio.create_task(charge_point(cp_id, delay), name=cp_id)

    def stop(self, cp_id: str):
        task = self.tasks.pop(cp_id, None)
        if task:
            task.cancel()

    def scale(self, n: int):
        target = [f"CP-{i:03d}" for i in range(1, n + 1)]
        for cp_id in list(self.tasks):
            if cp_id not in target:
                self.stop(cp_id)
        new = [cp_id for cp_id in target if cp_id not in self.tasks]
        for i, cp_id in enumerate(new):
            self.start(cp_id, delay=i * 0.1)  # stagger connects
        log.warning("Scaled to %d chargers (+%d new)", n, len(new))

    def command(self, line: str):
        parts = line.split()
        if not parts:
            return
        cmd, args = parts[0].lower(), parts[1:]
        if cmd == "scale" and len(args) == 1 and args[0].isdigit():
            n = int(args[0])
            if 1 <= n <= MAX_CPS:
                self.scale(n)
            else:
                log.error("scale must be between 1 and %d, got %d", MAX_CPS, n)
        elif cmd == "stop" and len(args) == 1:
            if args[0] in self.tasks:
                self.stop(args[0])
                log.warning("Stopped %s", args[0])
            else:
                log.error("%s is not running", args[0])
        elif cmd == "start" and len(args) == 1:
            self.start(args[0])
            log.warning("Started %s", args[0])
        elif cmd == "status":
            ids = sorted(self.tasks)
            log.warning("%d running: %s", len(ids), " ".join(ids) or "-")
        else:
            log.error("Unknown command %r (use: scale N | stop CP-xxx | start CP-xxx | status)", line)

    async def shutdown(self):
        tasks = list(self.tasks.values())
        self.tasks.clear()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def open_control_pipe(loop, pool: Pool) -> int:
    if os.path.exists(CTL_PIPE) and not stat.S_ISFIFO(os.stat(CTL_PIPE).st_mode):
        os.remove(CTL_PIPE)
    if not os.path.exists(CTL_PIPE):
        os.mkfifo(CTL_PIPE, 0o600)
    # O_RDWR keeps the pipe open between writers, so we never see EOF
    fd = os.open(CTL_PIPE, os.O_RDWR | os.O_NONBLOCK)
    buf = bytearray()

    def on_readable():
        try:
            buf.extend(os.read(fd, 4096))
        except BlockingIOError:
            return
        while b"\n" in buf:
            line, _, rest = bytes(buf).partition(b"\n")
            buf[:] = rest
            pool.command(line.decode(errors="replace").strip())

    loop.add_reader(fd, on_readable)
    return fd


async def main() -> int:
    loop = asyncio.get_running_loop()
    stop = loop.create_future()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: stop.done() or stop.set_result(None))

    pool = Pool()
    fd = open_control_pipe(loop, pool)
    log.warning("Control pipe: %s (commands: scale N | stop CP-xxx | start CP-xxx | status)", CTL_PIPE)
    pool.scale(max(1, min(MAX_CPS, CP_COUNT)))

    await stop
    loop.remove_reader(fd)
    os.close(fd)
    await pool.shutdown()
    log.warning("Stopped")
    return 0


def ctl(argv) -> int:
    """Send commands to a running pool: from arguments, or one per line from stdin."""
    lines = [" ".join(argv)] if argv else sys.stdin.read().splitlines()
    try:
        fd = os.open(CTL_PIPE, os.O_WRONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        print(f"{CTL_PIPE} not found - is the client running?", file=sys.stderr)
        return 1
    except OSError as e:
        if e.errno == errno.ENXIO:
            print(f"Nothing is reading {CTL_PIPE} - is the client running?", file=sys.stderr)
            return 1
        raise
    with os.fdopen(fd, "w") as pipe:
        for line in lines:
            if line.strip():
                pipe.write(line.strip() + "\n")
    print(f"Sent {len([l for l in lines if l.strip()])} command(s); see the client log for the result")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "ctl":
        sys.exit(ctl(sys.argv[2:]))
    sys.exit(asyncio.run(main()))
