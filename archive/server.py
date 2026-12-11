"""Two listeners: household summaries and a loopback-only owner commissioning form."""

import hmac
import html
import json
import os
import queue
import secrets
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from garminconnect import Garmin

from archive import ZONE, connect, projection

NONCE = secrets.token_urlsafe(32)
MFA = queue.Queue(maxsize=1)
login_lock = threading.Lock()
login_status = "Bereit"


def authenticate(email, password):
    global login_status

    def code(*_prompt):
        global login_status
        login_status = "MFA-Code eingeben"
        return MFA.get(timeout=240)

    try:
        login_status = "Anmeldung läuft"
        client = Garmin(email=email, password=password, prompt_mfa=code)
        client.login(os.environ["TOKEN_DIR"])
        login_status = "Angemeldet"
    except Exception as err:  # noqa: BLE001 - keep provider details out of the setup page
        login_status = "Anmeldung fehlgeschlagen: " + type(err).__name__
    finally:
        login_lock.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, data, content_type="application/json", status=200):
        body = data.encode() if isinstance(data, str) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path)
        if self.server.server_port == 8097:
            if path.path != "/setup":
                return self.send_error(404)
            return self.send(
                f"""<!doctype html><meta charset=utf-8><title>Garmin einrichten</title>
            <h1>Garmin einrichten</h1><p>{html.escape(login_status)}</p>
            <form method=post><input type=hidden name=nonce value="{NONCE}">
            <label>E-Mail <input type=email name=email></label> <label>Passwort <input name=password type=password></label>
            <button>Anmelden</button></form><form method=post><input type=hidden name=nonce value="{NONCE}">
            <label>MFA-Code <input name=code autocomplete=one-time-code></label><button>Bestätigen</button></form>
            <p><a href="setup">Status aktualisieren</a></p><details><summary>Schlüssel für die HA-Integration</summary>
            <code>{html.escape(os.environ["SUMMARY_KEY"])}</code></details><p><a href="./">Grafana öffnen</a></p>""",
                "text/html; charset=utf-8",
            )
        if not hmac.compare_digest(
            self.headers.get("Authorization", ""), "Bearer " + os.environ["SUMMARY_KEY"]
        ):
            return self.send_error(401)
        with connect() as db:
            today = datetime.now(ZONE).date()
            if path.path == "/v1/history":
                return self.send(
                    {
                        "days": projection(
                            db, until=today.fromordinal(today.toordinal() - 1)
                        )
                    }
                )
            if path.path == "/v1/current":
                rows = projection(db, since=today, until=today)
                status = dict(
                    db.execute(
                        "SELECT key,value FROM archive_status WHERE key IN ('last_sync','import_status')"
                    )
                )
                return self.send(
                    {
                        "day": str(today),
                        "metrics": rows[0]["metrics"] if rows else {},
                        "status": status,
                    }
                )
        self.send_error(404)

    def do_POST(self):
        if self.server.server_port != 8097 or self.path != "/setup":
            return self.send_error(404)
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 8192:
            return self.send_error(400)
        form = parse_qs(self.rfile.read(size).decode())
        if not hmac.compare_digest(form.get("nonce", [""])[0], NONCE):
            return self.send_error(403)
        if "code" in form and login_status == "MFA-Code eingeben":
            try:
                MFA.put_nowait(form["code"][0])
            except queue.Full:
                return self.send_error(409)
        elif (
            "email" in form
            and "password" in form
            and login_lock.acquire(blocking=False)
        ):
            threading.Thread(
                target=authenticate,
                args=(form["email"][0], form["password"][0]),
                daemon=True,
            ).start()
        else:
            return self.send_error(409)
        self.send_response(303)
        self.send_header("Location", "setup")
        self.end_headers()


if __name__ == "__main__":
    private = ThreadingHTTPServer(("127.0.0.1", 8097), Handler)
    threading.Thread(target=private.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8098), Handler).serve_forever()
