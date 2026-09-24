"""Web-only Ayar entrypoint. No app.py startup, migrations, bots or schedulers.

Production boot checks the existing schema fingerprint before opening a
connection. New schemas must use an explicitly planned maintenance release.
"""
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, unquote


def schema_digest(path):
    c = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = c.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name").fetchall()
        return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()
    finally:
        c.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # URLs can contain sensitive query parameters; log status at gateway.
        pass

    def send_json_nostore(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def end_headers(self):
        self.send_header("X-Ayar-Artifact", os.environ.get("AYAR_ARTIFACT", "isolated"))
        super().end_headers()

    def redirect(self, url):
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        import gold_shop as gold
        parsed = urlsplit(self.path)
        try:
            if parsed.path == "/api/gold/release-health":
                # Real module, schema and SELECT health; no rate refresh/write.
                gold.db().execute("SELECT id FROM gs_user LIMIT 1").fetchone()
                self.send_json_nostore({"ok": True, "artifact": os.environ.get("AYAR_ARTIFACT", "isolated")})
                return
            if gold.route_get(self, parsed.path, parse_qs(parsed.query)):
                return
            # The one shared asset directory Ayar needs. No data or host files.
            # Same content type and lifetime app.py's serve_font gives them:
            # this host's mimetypes knows nothing about .woff2, and a shorter
            # cache here would silently re-download 180KB of faces per visit.
            if parsed.path.startswith("/fonts/"):
                root = Path(__file__).with_name("public").resolve()
                target = (root / unquote(parsed.path).lstrip("/")).resolve()
                if target.is_relative_to(root / "fonts") and target.is_file():
                    ctype = ("font/woff2" if target.suffix == ".woff2" else
                             mimetypes.guess_type(str(target))[0] or "application/octet-stream")
                    gold._send_bytes(self, target.read_bytes(), ctype,
                                     "public, max-age=31536000, immutable")
                    return
            self.send_json_nostore({"ok": False, "error": "not found"}, 404)
        except Exception:
            self.send_json_nostore({"ok": False, "error": "خطای داخلی عیار"}, 500)

    def do_POST(self):
        import gold_shop as gold
        parsed = urlsplit(self.path)
        try:
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                self.send_json_nostore({"ok": False, "error": "bad origin"}, 403)
                return
            if self.headers.get("Transfer-Encoding"):
                self.send_json_nostore({"ok": False, "error": "length required"}, 411)
                return
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 16 * 1024 * 1024:
                self.send_json_nostore({"ok": False, "error": "body too large"}, 413)
                return
            if parsed.path == "/api/gold/import/chunk":
                import gold_import
                me = gold.whoami(self)
                if not me or not gold.csrf_ok(self):
                    self.send_json_nostore({"ok": False, "error": "unauthorized"}, 403)
                    return
                gold.assert_writable(me)
                qs = parse_qs(parsed.query)
                out = gold_import.append_chunk(me["owner"], (qs.get("id") or [""])[0],
                    int((qs.get("offset") or ["0"])[0]), self.rfile.read, length)
                self.send_json_nostore({"ok": True, **out})
                return
            if parsed.path == "/api/gold/billing/receipt":
                gold.billing_receipt_upload(self, parse_qs(parsed.query))
                return
            if parsed.path == "/api/gold/support/upload":
                gold.support_upload(self, parse_qs(parsed.query))
                return
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("invalid body")
            if not gold.route_post(self, parsed.path, body):
                self.send_json_nostore({"ok": False, "error": "not found"}, 404)
        except (ValueError, gold.GoldError):
            self.send_json_nostore({"ok": False, "error": "درخواست نامعتبر است."}, 400)
        except Exception:
            self.send_json_nostore({"ok": False, "error": "خطای داخلی عیار"}, 500)


def main():
    import gold_shop
    if os.environ.get("AYAR_ISOLATED") == "1":
        if os.environ.get("AYAR_SKIP_MIGRATIONS") == "1":
            raise RuntimeError("isolated mode must create its own schema")
        gold_shop.db()
    else:
        expected = os.environ.get("AYAR_SCHEMA_DIGEST")
        if not expected or schema_digest(gold_shop._db_path()) != expected:
            raise RuntimeError("Ayar schema mismatch; maintenance release required")
        os.environ["AYAR_SKIP_MIGRATIONS"] = "1"
        gold_shop.db()
    server = ThreadingHTTPServer((os.environ.get("AYAR_BIND", "127.0.0.1"),
                                  int(os.environ.get("PORT", "3000"))), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
