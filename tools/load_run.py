"""Load run against a local uvicorn with the RB Payment mock.

Starts its own copy of the service (port 18198, SQLite in the work dir, Telegram off)
and its own webhook receiver (port 18199). Nothing outside this machine is touched.

Each order follows the kiosk server's payment timeline (KIOSK rbst_flow.py, budget
TIMEOUTS.PAYMENT_CARD = 50, EDGE_WAIT = 3): POST ?wait=3, then GET ?wait=3 while more
than 10 s of the budget remain, then one final GET ?wait=0, then the kiosk gives up
with UNKNOWN GATEWAY_DEADLINE. The webhook receiver counts what arrives and when.

Usage, with the interpreter that has requirements.txt installed:

    python tools/load_run.py <work dir> <orders per second> <seconds> <delay> [pending_max]

    <work dir>     new empty directory: the task database and uvicorn.log go there
    <delay>        RB_PAYMENT_DELAY_SECONDS for the run
    [pending_max]  RB_PENDING_MAX for the run; omitted: the service default (45)

Many orders at once need many sockets: run `ulimit -n 20000` first.

Optional environment:

    LOAD_TUNNEL_CONN_PER_MIN=100   the webhook receiver behaves like a tunnel with a limit
                                   on NEW connections per minute (free ngrok: about 100):
                                   a connection above the limit is closed without an answer
    LOAD_WEBHOOK_KEEPALIVE=0       start the service with RB_WEBHOOK_KEEPALIVE=0
                                   (a new connection per webhook attempt, as the real gateway)
"""
import asyncio
import collections
import json
import os
import statistics
import subprocess
import sys
import time

import httpx

if len(sys.argv) < 5:
    raise SystemExit(__doc__)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK = os.path.abspath(sys.argv[1])
RATE, SECONDS, DELAY = int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
PENDING_MAX = sys.argv[5] if len(sys.argv) > 5 else ""
PORT, HOOK = 18198, 18199
APP = f"http://127.0.0.1:{PORT}"
P = "/mocks/RBPayment/api/v1/dcpayment/payment"
BUDGET, WAIT, LOOP_EXIT_REMAINING = 50, 3, 10
TUNNEL_LIMIT = int(os.environ.get("LOAD_TUNNEL_CONN_PER_MIN", "0"))
KEEPALIVE = os.environ.get("LOAD_WEBHOOK_KEEPALIVE", "")
T0 = time.monotonic()

hooks = []                          # (seconds since T0, order_id, state, attempt)
hook_connections = collections.deque()   # accept times of webhook connections, last 60 s
hook_stats = collections.Counter()       # accepted / dropped webhook connections
created_at = {}                     # order_id -> seconds since T0
codes = collections.Counter()       # (verb, http code or exception name)
latency = collections.defaultdict(list)
final = collections.Counter()       # how the order ended from the kiosk's point of view
final_at = []                       # seconds from POST to the terminal answer


async def read_http(reader):
    """One HTTP/1.1 message: (first line, headers, body) or None on EOF."""
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except (asyncio.IncompleteReadError, ConnectionError):
        return None
    lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    length = int(headers.get("content-length", 0))
    body = await reader.readexactly(length) if length else b""
    return lines[0], headers, body


async def hook_conn(reader, writer):
    """Webhook receiver: answers 200 to everything, the signature is not checked."""
    now = time.monotonic()
    while hook_connections and hook_connections[0] < now - 60:
        hook_connections.popleft()
    hook_connections.append(now)        # like the tunnel: refused connections count too
    if TUNNEL_LIMIT and len(hook_connections) > TUNNEL_LIMIT:
        hook_stats["dropped"] += 1
        writer.close()
        return
    hook_stats["accepted"] += 1
    try:
        while True:
            message = await read_http(reader)
            if message is None:
                break
            _, headers, raw = message
            payload = json.loads(raw)
            hooks.append((time.monotonic() - T0, payload.get("order_id"), payload.get("state"),
                          headers.get("x-edge-attempt")))
            body = b'{"received": true}'
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
            await writer.drain()
    finally:
        writer.close()


def start_app(log):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TELEGRAM_", "RB_", "QR_"))}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1",
               RB_WEBHOOK_URLS=f"http://127.0.0.1:{HOOK}/api/v1/edge/webhook",
               RB_PAYMENT_DELAY_SECONDS=DELAY)
    if PENDING_MAX:
        env["RB_PENDING_MAX"] = PENDING_MAX
    if KEEPALIVE:
        env["RB_WEBHOOK_KEEPALIVE"] = KEEPALIVE
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--app-dir", REPO,
                             "--host", "127.0.0.1", "--port", str(PORT), "--no-access-log"],
                            cwd=WORK, env=env, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(100):
        try:
            if httpx.get(f"{APP}/health", timeout=1).status_code == 200:
                return proc
        except Exception:  # noqa: BLE001  not up yet
            time.sleep(0.2)
    proc.terminate()
    raise SystemExit(f"app did not start, see {os.path.join(WORK, 'uvicorn.log')}")


class Conn:
    """One keep-alive connection, like one kiosk order talking to the gateway.
    Raw sockets: at hundreds of parallel requests an httpx pool becomes the bottleneck."""

    def __init__(self):
        self.reader = self.writer = None

    async def request(self, verb, url, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        head = (f"{verb} {url} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(raw)}\r\n\r\n").encode()
        for _ in (1, 2):   # a keep-alive connection closed by the server is reopened once
            if self.writer is None:
                self.reader, self.writer = await asyncio.open_connection("127.0.0.1", PORT)
            try:
                self.writer.write(head + raw)
                await self.writer.drain()
                message = await asyncio.wait_for(read_http(self.reader), timeout=40)
            except ConnectionError:
                message = None
            if message is not None:
                status = int(message[0].split()[1])
                return status, json.loads(message[2]) if message[2] else {}
            self.close()
        raise ConnectionError("no response")

    def close(self):
        if self.writer is not None:
            self.writer.close()
        self.reader = self.writer = None


async def call(conn, verb, url, body=None):
    started = time.monotonic()
    try:
        status, payload = await conn.request(verb, url, body)
        codes[(verb, status)] += 1
        latency[verb].append(time.monotonic() - started)
        return status, payload
    except Exception as exc:  # noqa: BLE001
        codes[(verb, type(exc).__name__)] += 1
        conn.close()
        return None


async def order(order_id):
    conn = Conn()
    started = time.monotonic()
    created_at[order_id] = started - T0

    def remaining():
        return BUDGET - (time.monotonic() - started)

    def done(reply):
        if reply is not None and reply[0] == 200:
            final[reply[1].get("state")] += 1
            final_at.append(time.monotonic() - started)
            return True
        if reply is not None and reply[0] != 202:
            final[f"HTTP {reply[0]}"] += 1
            return True
        return False

    try:
        body = {"kiosk_id": "kiosk_load", "order_id": order_id, "sum": 25000}
        if done(await call(conn, "POST", f"{P}?wait={WAIT}", body)):
            return
        while remaining() > LOOP_EXIT_REMAINING:
            wait = int(min(WAIT, remaining() - LOOP_EXIT_REMAINING))
            asked = time.monotonic()
            if done(await call(conn, "GET", f"{P}/kiosk_load/{order_id}?wait={wait}")):
                return
            if time.monotonic() - asked < 1:
                await asyncio.sleep(1)   # the kiosk pauses after a reply quicker than 1 s
        if done(await call(conn, "GET", f"{P}/kiosk_load/{order_id}?wait=0")):
            return
        final[f"kiosk stopped at {time.monotonic() - started:.0f} s: UNKNOWN GATEWAY_DEADLINE"] += 1
    finally:
        conn.close()


def rss_mb(pid):
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return int(out) / 1024 if out else 0


async def main(proc):
    server = await asyncio.start_server(hook_conn, "127.0.0.1", HOOK, backlog=4096)
    peak = [rss_mb(proc.pid)]
    lag = []

    async def loop_lag():
        while True:
            t = time.monotonic()
            await asyncio.sleep(0.1)
            lag.append(time.monotonic() - t - 0.1)

    watcher = asyncio.create_task(loop_lag())
    tasks, order_id = [], 100000
    start = time.monotonic()
    for n in range(RATE * SECONDS):
        order_id += 1
        tasks.append(asyncio.create_task(order(order_id)))
        pause = start + (n + 1) / RATE - time.monotonic()
        if pause > 0:
            await asyncio.sleep(pause)
        if n % RATE == 0:
            peak.append(rss_mb(proc.pid))
    print(f"sent {len(tasks)} orders in {time.monotonic() - start:.1f} s")
    while not all(t.done() for t in tasks):
        await asyncio.sleep(2)
        peak.append(rss_mb(proc.pid))
    # Late webhooks: the last order's result is due at SECONDS + DELAY. Webhooks that
    # lag further than 8 s behind that are not counted.
    tail = float(DELAY) + SECONDS + 8 - (time.monotonic() - start)
    if tail > 0:
        await asyncio.sleep(tail)
    peak.append(rss_mb(proc.pid))
    probe = await call(Conn(), "GET", f"{P}/kiosk_load/{order_id}")
    if probe is not None:
        print("after the run, last order:", probe[0],
              {k: probe[1].get(k) for k in ("state", "status", "error_code")})
    watcher.cancel()
    print(f"load generator loop lag, s: max {max(lag):.3f}")
    server.close()
    return peak


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * q))] if values else 0


os.makedirs(WORK, exist_ok=True)
if os.path.exists(os.path.join(WORK, "data", "rbst_mocks.db")):
    raise SystemExit(f"{WORK} already holds a task database from an earlier run: order numbers repeat, "
                     "so the run would read finished tasks. Give a new empty directory.")
log_path = os.path.join(WORK, "uvicorn.log")
log = open(log_path, "w")
proc = start_app(log)
try:
    peak = asyncio.run(main(proc))
finally:
    proc.terminate()
    proc.wait(10)
    log.close()

print(f"\n=== {RATE} orders/s for {SECONDS} s, delay {DELAY} s, pending_max {PENDING_MAX or 'default 45'} ===")
print("HTTP answers:", dict(sorted(codes.items(), key=str)))
for verb, values in latency.items():
    print(f"{verb} latency s: median {statistics.median(values):.3f}  p95 {pct(values, .95):.3f}"
          f"  max {max(values):.3f}  (the wait itself is included)")
print("how orders ended for the kiosk:", dict(final))
if final_at:
    print(f"terminal answer after POST, s: min {min(final_at):.1f}  median {statistics.median(final_at):.1f}"
          f"  max {max(final_at):.1f}")
states = collections.Counter(h[2] for h in hooks)
age = [h[0] - created_at[h[1]] for h in hooks if h[1] in created_at]
print("webhooks received:", len(hooks), dict(states), "attempts:", dict(collections.Counter(h[3] for h in hooks)))
print(f"webhook connections: accepted {hook_stats['accepted']}, dropped by the tunnel limit {hook_stats['dropped']}"
      f"  (limit: {TUNNEL_LIMIT or 'none'} new per minute, keep-alive: {'off' if KEEPALIVE == '0' else 'on'})")
if age:
    print(f"webhook age since POST, s: min {min(age):.1f}  median {statistics.median(age):.1f}  max {max(age):.1f}")
print(f"server RSS MB: start {peak[0]:.0f}  peak {max(peak):.0f}  end {peak[-1]:.0f}")
with open(log_path) as handle:
    lines = handle.read().splitlines()
errors = [line for line in lines if "Traceback" in line or "❌" in line or "Error" in line or "error" in line]
print(f"uvicorn log: {len(lines)} lines, error-like lines: {len(errors)}")
for line, count in collections.Counter(e[:160] for e in errors).most_common(8):
    print(f"    {count} × {line}")
