"""The lane's front door: a tiny HTTP server the Sprite runtime keeps as a service.

    python3 -m lane.server        # listens on LANE_PORT (default 8080)

The Sprite sleeps between ticks. A request to its URL wakes it; POST /tick
with the shared secret starts one tick in the background and answers at once.
GET /healthz answers without a secret and reveals nothing.
"""

import hmac
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config as config_mod
from . import status as status_mod
from . import tick as tick_mod

_running = threading.Lock()
_last = {"result": None}


def secret_ok(presented: str, path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            expected = fh.read().strip()
    except OSError:
        return False
    return bool(expected) and hmac.compare_digest(presented.strip(), expected)


def start_tick(cfg) -> bool:
    if not _running.acquire(blocking=False):
        return False

    def run():
        try:
            _last["result"] = tick_mod.tick(cfg)
        except Exception as err:  # keep the server up whatever a tick does
            _last["result"] = "crashed: " + type(err).__name__
            print("tick crashed:", repr(err), file=sys.stderr, flush=True)
        finally:
            _running.release()

    threading.Thread(target=run, daemon=True).start()
    return True


def make_handler(cfg):
    class Handler(BaseHTTPRequestHandler):
        server_version = "headless-lane"

        def _send(self, code, payload):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/healthz":
                self._send(200, {"ok": True, "busy": _running.locked()})
            elif self.path == "/status":
                if not secret_ok(self.headers.get("X-Tick-Secret", ""), cfg.tick_secret_path):
                    self._send(401, {"error": "bad secret"})
                    return
                payload = status_mod.load(cfg.workdir)
                if _running.locked():
                    payload["busy"] = True
                self._send(200, payload)
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/tick":
                self._send(404, {"error": "not found"})
                return
            if not secret_ok(self.headers.get("X-Tick-Secret", ""), cfg.tick_secret_path):
                self._send(401, {"error": "bad secret"})
                return
            started = start_tick(cfg)
            self._send(202 if started else 409, {"started": started})

        def log_message(self, fmt, *args):
            print("http:", fmt % args, file=sys.stderr, flush=True)

    return Handler


def main():
    cfg = config_mod.load()
    port = int(os.environ.get("LANE_PORT", "8080"))
    host = os.environ.get("LANE_HOST", "127.0.0.1")  # the Sprite proxy reaches loopback
    ThreadingHTTPServer((host, port), make_handler(cfg)).serve_forever()


if __name__ == "__main__":
    main()
