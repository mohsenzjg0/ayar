"""Minimal Chrome DevTools Protocol driver — stdlib only, no Playwright/Selenium.

Launches headless chromium-browser (snap), talks to it over a raw WebSocket
(hand-rolled RFC6455 client — no `websockets` package available on this host),
and exposes just enough of CDP to drive a real page: navigate, evaluate JS
(including awaiting promises — used for fetch-based login), set viewport size,
screenshot, and collect console messages / exceptions.

One-off test tool for the win-reconciliation UI verification — not part of the
app itself.
"""
import shutil
import base64
import hashlib
import json
import os
import secrets
import socket
import struct
import subprocess
import time
import urllib.request


class _WS:
    """Bare-bones RFC6455 WebSocket client (text frames only, client-masked)."""

    def __init__(self, url, timeout=15):
        assert url.startswith("ws://")
        rest = url[len("ws://"):]
        hostport, _, path = rest.partition("/")
        path = "/" + path
        host, _, port = hostport.partition(":")
        port = int(port or 80)
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            resp += self.sock.recv(4096)
        assert b"101" in resp.split(b"\r\n", 1)[0], f"WS handshake failed: {resp[:200]}"
        self._buf = b""

    def send(self, text):
        payload = text.encode("utf-8")
        mask = secrets.token_bytes(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        n = len(payload)
        if n < 126:
            header = struct.pack("!BB", 0x81, 0x80 | n)
        elif n < 65536:
            header = struct.pack("!BBH", 0x81, 0x80 | 126, n)
        else:
            header = struct.pack("!BBQ", 0x81, 0x80 | 127, n)
        self.sock.sendall(header + mask + masked)

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("WS closed")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def recv(self):
        header = self._read_exact(2)
        b0, b1 = header[0], header[1]
        opcode = b0 & 0x0F
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        payload = self._read_exact(length) if length else b""
        if opcode == 0x8:  # close
            raise ConnectionError("WS closed by peer")
        if opcode == 0x9:  # ping -> pong
            self._pong(payload)
            return self.recv()
        return payload.decode("utf-8", errors="replace")

    def _pong(self, payload):
        mask = secrets.token_bytes(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(struct.pack("!BB", 0x8A, 0x80 | len(payload)) + mask + masked)

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class ChromiumTab:
    """One CDP page session: request/response by id, plus an event queue."""

    def __init__(self, ws_url):
        self.ws = _WS(ws_url)
        self._id = 0
        self._pending = {}
        self.console_messages = []
        self.exceptions = []

    def _next_id(self):
        self._id += 1
        return self._id

    def send(self, method, params=None, timeout=20):
        mid = self._next_id()
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            msg = json.loads(raw)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method} failed: {msg['error']}")
                return msg.get("result", {})
            self._handle_event(msg)
        raise TimeoutError(f"{method} timed out")

    def _handle_event(self, msg):
        m = msg.get("method")
        if m == "Runtime.consoleAPICalled":
            args = msg["params"].get("args", [])
            text = " ".join(str(a.get("value", a.get("description", ""))) for a in args)
            self.console_messages.append((msg["params"].get("type"), text))
        elif m == "Runtime.exceptionThrown":
            ed = msg["params"].get("exceptionDetails", {})
            self.exceptions.append(ed.get("text", "") + " " +
                                   str(ed.get("exception", {}).get("description", "")))

    def drain_events(self, duration=0.3):
        """Pump any buffered events (console/exceptions) without a specific reply id."""
        self.ws.sock.settimeout(duration)
        try:
            while True:
                raw = self.ws.recv()
                msg = json.loads(raw)
                if "id" not in msg:
                    self._handle_event(msg)
        except (socket.timeout, TimeoutError):
            pass
        except ConnectionError:
            pass
        finally:
            self.ws.sock.settimeout(20)

    def enable_all(self):
        self.send("Page.enable")
        self.send("Runtime.enable")
        self.send("Log.enable")
        self.send("Network.enable")

    def navigate(self, url, wait_load=True, timeout=20):
        self.send("Page.navigate", {"url": url})
        if wait_load:
            self._wait_for_load(timeout)

    def _wait_for_load(self, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            msg = json.loads(raw)
            if msg.get("method") == "Page.loadEventFired":
                return
            if "id" not in msg:
                self._handle_event(msg)
        raise TimeoutError("page load timed out")

    def eval_js(self, expression, await_promise=False, timeout=20):
        result = self.send("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
        }, timeout=timeout)
        if result.get("exceptionDetails"):
            raise RuntimeError(f"JS error: {result['exceptionDetails']}")
        return result.get("result", {}).get("value")

    def set_viewport(self, width, height):
        self.send("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 768,
        })

    def dispatch_mouse(self, kind, x, y, button="none", clicks=1):
        """A real pointer event, for the things JS cannot fake.

        `:hover` and `:active` are driven by the browser's own input pipeline —
        an `el.dispatchEvent(new MouseEvent('mouseover'))` does not set either
        of them, so a test that only fires synthetic events measures the idle
        style and reports success no matter what the hover rules say.

        `kind` is a CDP type: mouseMoved / mousePressed / mouseReleased.
        """
        params = {"type": kind, "x": int(x), "y": int(y), "button": button,
                  "clickCount": clicks if kind != "mouseMoved" else 0,
                  "buttons": 1 if (kind == "mousePressed" or button == "left"
                                   and kind != "mouseReleased") else 0}
        self.send("Input.dispatchMouseEvent", params)

    def send_key_char(self, ch):
        """Type one character the way a keyboard does.

        Setting `.value` and firing a synthetic `input` event is not the same
        thing: it skips the browser's own editing pipeline, so it cannot show
        whether the CARET ends up somewhere sane afterwards. Anything that
        rewrites a field while it is being typed into — thousands separators,
        input masks — has to be measured through this.
        """
        # Only the 'char' event carries `text`. A 'keyDown' that also carries it
        # inserts the character too, and you get everything twice.
        self.send("Input.dispatchKeyEvent", {"type": "keyDown"})
        self.send("Input.dispatchKeyEvent", {"type": "char", "text": ch})
        self.send("Input.dispatchKeyEvent", {"type": "keyUp"})

    def screenshot_png_b64(self, clip=None):
        """`clip` = {x, y, width, height} in CSS px, for photographing one strip.

        A whole-viewport shot of a phone is 393px wide; a detail like the dock's
        rim or the gap under it is a handful of pixels in it and simply cannot
        be judged. A clip with a scale is how you actually look at one.
        """
        params = {"format": "png"}
        if clip:
            params["clip"] = dict({"scale": 1}, **clip)
        result = self.send("Page.captureScreenshot", params, timeout=20)
        return result["data"]

    def close(self):
        self.ws.close()


class HeadlessChromium:
    """Context manager: launches chromium-browser headless, gives you a fresh tab."""

    BIN = (
        shutil.which("google-chrome-stable")
        or shutil.which("google-chrome")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )

    def __init__(self, profile_dir=None, port=None):
        # A None default used to be interpolated straight into
        # --user-data-dir=None, so every browser test dropped a literal `None/`
        # Chromium profile in the repo root (untracked, ~30MB, and one careless
        # `git add -A` away from being committed). Own a temp dir instead.
        self.profile_dir = profile_dir
        self._own_profile_dir = profile_dir is None
        self.port = (
            int(port)
            if port
            else None
        )
        self.proc = None
        self._startup_log_path = None
        self._startup_log_file = None

    def __enter__(self):
        import os
        import socket
        import tempfile

        if not self.port:
            # A fixed 9222 port makes parallel or interrupted browser
            # tests collide. Reserve a currently free local port instead.
            with socket.socket(
                    socket.AF_INET,
                    socket.SOCK_STREAM) as sock:
                sock.bind(
                    (
                        "127.0.0.1",
                        0,
                    )
                )
                self.port = int(
                    sock.getsockname()[1]
                )

        if self._own_profile_dir:
            self.profile_dir = tempfile.mkdtemp(
                prefix="mohsen-chromium-profile-",
            )

        startup_log = tempfile.NamedTemporaryFile(
            prefix="mohsen-chromium-startup-",
            suffix=".log",
            delete=False,
        )

        self._startup_log_path = (
            startup_log.name
        )

        self._startup_log_file = (
            startup_log
        )

        args = [
            self.BIN,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-software-rasterizer",
            "--hide-scrollbars",
            "--mute-audio",
            # Headless Chromium otherwise refuses to start playback without a
            # trusted user gesture, so an audio test could only ever prove
            # that the browser blocked it. The audio is muted anyway.
            "--autoplay-policy=no-user-gesture-required",
            (
                "--remote-debugging-port=%d"
                % self.port
            ),
            (
                "--user-data-dir=%s"
                % self.profile_dir
            ),
            "--window-size=1280,900",
            "about:blank",
        ]

        try:
            self.proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=startup_log,
            )
        except Exception:
            startup_log.close()

            try:
                os.unlink(
                    self._startup_log_path
                )
            except OSError:
                pass

            self._startup_log_file = None
            self._startup_log_path = None
            raise

        deadline = time.time() + 30
        last_error = None
        ready = False

        while time.time() < deadline:
            return_code = self.proc.poll()

            if return_code is not None:
                last_error = RuntimeError(
                    "chromium exited with code %s"
                    % return_code
                )
                break

            try:
                with urllib.request.urlopen(
                    (
                        "http://127.0.0.1:%d/json/version"
                        % self.port
                    ),
                    timeout=1,
                ) as response:
                    payload = json.loads(
                        response.read()
                    )

                if isinstance(payload, dict):
                    ready = True
                    break

            except Exception as exc:
                last_error = exc
                time.sleep(0.2)

        if not ready:
            return_code = self.proc.poll()

            try:
                if return_code is None:
                    self.proc.terminate()

                    try:
                        self.proc.wait(
                            timeout=3
                        )
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(
                            timeout=3
                        )
            except Exception:
                pass

            try:
                startup_log.flush()
            except Exception:
                pass

            try:
                startup_log.close()
            except Exception:
                pass

            diagnostic = ""

            try:
                diagnostic = Path(
                    self._startup_log_path
                ).read_text(
                    encoding="utf-8",
                    errors="replace",
                )
            except Exception:
                diagnostic = ""

            try:
                os.unlink(
                    self._startup_log_path
                )
            except OSError:
                pass

            self._startup_log_file = None
            self._startup_log_path = None

            diagnostic = diagnostic.strip()

            if len(diagnostic) > 4000:
                diagnostic = diagnostic[-4000:]

            raise RuntimeError(
                "chromium startup failed on dynamic CDP port "
                "%d; return_code=%s; last_error=%r; stderr=%s"
                % (
                    self.port,
                    self.proc.poll(),
                    last_error,
                    diagnostic or "<empty>",
                )
            )

        # The child process owns its inherited stderr descriptor. The
        # parent no longer needs the startup log after CDP is available.
        try:
            startup_log.close()
        except Exception:
            pass

        try:
            os.unlink(
                self._startup_log_path
            )
        except OSError:
            pass

        self._startup_log_file = None
        self._startup_log_path = None

        return self

    def new_tab(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=3) as r:
            targets = json.loads(r.read())
        page = next(t for t in targets if t.get("type") == "page")
        tab = ChromiumTab(page["webSocketDebuggerUrl"])
        tab.enable_all()
        return tab

    def __exit__(self, exc_type, exc, tb):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=8)
        if self._own_profile_dir and self.profile_dir:
            shutil.rmtree(self.profile_dir, ignore_errors=True)
        return False
