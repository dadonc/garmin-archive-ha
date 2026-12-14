"""Two listeners: household summaries and a loopback-only owner commissioning form."""

import hashlib
import hmac
import html
import json
import os
import queue
import secrets
import tempfile
import threading
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from capacity import (
    IMPORTS,
    SCRATCH,
    SpaceShortage,
    estimate,
    import_slot,
    inspect_export,
    limits,
)
from garminconnect import Garmin
from metrics import METRICS, OCCASIONAL
from publication import diagnostics, history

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
            size = parse_qs(path.query, keep_blank_values=True).get("size")
            if size:
                raw = size[0]
                if (
                    not raw.isascii()
                    or not raw.isdigit()
                    or len(raw) > 10
                    or not 0 < int(raw) <= 1024**3
                ):
                    return self.send_error(413)
                return self.send(estimate(int(raw), *limits()))
            return self.send(
                f"""<!doctype html><html lang="de"><meta charset=utf-8>
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <title>Garmin einrichten</title>
            <style>
            code {{ overflow-wrap: anywhere }}
            @media (max-width: 480px) {{
                form, label {{ display: grid; gap: 6px; min-width: 0 }}
                form {{ margin-block: 12px }}
                input, button {{ min-width: 0; max-width: 100%; min-height: 44px; font-size: 16px }}
            }}
            </style>
            <h1>Garmin einrichten</h1><p>{html.escape(login_status)}</p>
            <form method=post><input type=hidden name=nonce value="{NONCE}">
            <label>E-Mail <input type=email name=email></label> <label>Passwort <input name=password type=password></label>
            <button>Anmelden</button></form><form method=post><input type=hidden name=nonce value="{NONCE}">
            <label>MFA-Code <input name=code autocomplete=one-time-code></label><button>Bestätigen</button></form>
            <p><a href="setup">Status aktualisieren</a></p>
            <h2>Historischer Import</h2><form id=upload><label>Garmin-Export <input required id=archive type=file accept=".zip"></label>
            <button id=submit-archive disabled>Import starten</button></form>
            <p id=plan role=status>ZIP wählen · Platz wird vor dem Upload geprüft.</p>
            <p id=result role=status></p>
            <script>
            const picker=document.getElementById("archive"), start=document.getElementById("submit-archive");
            const plan=document.getElementById("plan"), result=document.getElementById("result");
            const mb=n=>Math.ceil(n/1048576)+" MiB";
            async function check(f) {{
                start.disabled=true;
                if(!f || !f.size || f.size>1073741824) {{plan.textContent="Bitte eine ZIP-Datei bis 1 GiB auswählen.";return false;}}
                plan.textContent="Speicher wird geprüft …";
                const r=await fetch("setup?size="+f.size,{{cache:"no-store"}});
                if(!r.ok) throw Error();
                const p=await r.json();
                if(f!==picker.files[0]) return false;
                plan.textContent="Geschätzt "+mb(p.required)+" zusätzlich (ZIP "+mb(p.size)+", Übertragung "+mb(p.buffer)+
                    ", innere ZIPs "+mb(p.nested)+", Datenbank "+mb(p.database)+", temporär "+mb(p.scratch)+"). "+
                    "Frei "+mb(p.free)+", Reserve "+mb(p.reserve)+", Update-Puffer "+mb(p.update)+". "+
                    (p.ok?"Platz voraussichtlich ausreichend. Der Inhalt wird vor der Übernahme geprüft.":"Es fehlen "+mb(-p.margin)+". Kein Upload.");
                return p.ok;
            }}
            picker.onchange=async()=>{{
                result.textContent="";
                const f=picker.files[0];
                try {{if(await check(f)) start.disabled=false;}}
                catch {{plan.textContent="Speicherprüfung fehlgeschlagen. Datei erneut auswählen.";}}
            }};
            document.getElementById("upload").onsubmit=async e=>{{
                e.preventDefault(); const f=picker.files[0];
                if(start.disabled)return;
                picker.disabled=true;
                try {{
                    if(!await check(f))return;
                    result.textContent="Übertragung und Inhaltsprüfung laufen …";
                    const r=await fetch("upload",{{method:"POST",headers:{{"X-Garmin-Nonce":"{NONCE}"}},body:f}});
                    result.textContent=r.ok?"Export gespeichert. Fortschritt unter Datenabdeckung.":
                        r.status===507?"Zu wenig Speicher für den ZIP-Inhalt. Vorheriger Export bleibt erhalten.":
                        r.status===409?"Ein Import läuft bereits. Später erneut versuchen.":"Übertragung fehlgeschlagen ("+r.status+").";
                }}
                catch {{result.textContent="Verbindung unterbrochen. Bitte erneut versuchen.";}}
                finally {{picker.disabled=false;picker.value="";}}
            }};</script><details><summary>HA-Integrationsschlüssel</summary>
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
                params = parse_qs(path.query, keep_blank_values=True)
                if "cursor" in params:
                    result = history(db, params["cursor"][0])
                    return self.send(result) if result else self.send_error(503)
                return self.send(
                    {
                        "days": projection(
                            db, until=today.fromordinal(today.toordinal() - 1)
                        )
                    }
                )
            if path.path == "/v1/current":
                rows = projection(db, since=today, until=today)
                latest = {}
                observed = {}
                for key, day, value in db.execute(
                    """SELECT DISTINCT ON(metric) metric,day,value FROM summary_value
                    WHERE day<=%s ORDER BY metric,day DESC,(source='cloud') DESC,(source='api_samples'),measured DESC""",
                    (today,),
                ):
                    if key in METRICS:
                        observed[key] = str(day)
                        if key in OCCASIONAL:
                            latest[key] = value
                for key, value in db.execute(
                    "SELECT metric,value FROM summary_snapshot"
                ):
                    if key in OCCASIONAL and key not in observed:
                        observed[key] = None
                        latest[key] = value
                status = diagnostics(db, today)
                night = db.execute(
                    """SELECT day, metrics->'sleep_hours',metrics->'sleep_score', extract(epoch FROM started)::float8,extract(epoch FROM ended)::float8
                        FROM ha_daily LEFT JOIN sleep_window USING(day) WHERE day<=%s AND metrics?'sleep_hours' ORDER BY day DESC LIMIT 1""",
                    (today,),
                ).fetchone()
                return self.send(
                    {
                        "day": str(today),
                        "metrics": rows[0]["metrics"] if rows else {},
                        "status": status,
                        "night": dict(
                            zip(
                                ("day", "hours", "score", "start", "end"),
                                (str(night[0]), *night[1:]),
                                strict=True,
                            )
                        )
                        if night
                        else {},
                        "observed": observed,
                        "latest": latest,
                    }
                )
        self.send_error(404)

    def receive_export(self):
        if not hmac.compare_digest(self.headers.get("X-Garmin-Nonce", ""), NONCE):
            return self.send_error(403)
        directory = Path(IMPORTS)
        length = self.headers.get("Content-Length", "")
        if (
            not length.isascii()
            or not length.isdigit()
            or len(length) > 10
            or not 0 < int(length) <= 1024**3
        ):
            return self.send_error(413)
        size = int(length)
        try:
            with import_slot(), tempfile.NamedTemporaryFile(dir=directory) as tmp:
                free, reserve, update = limits()
                # The reverse proxy has already buffered this request on disk.
                if not estimate(size, free + size, reserve, update)["ok"]:
                    return self.send_error(507)
                digest = hashlib.sha256()
                remaining = size
                while remaining:
                    part = self.rfile.read(min(remaining, 1024**2))
                    if not part:
                        return self.send_error(400)
                    tmp.write(part)
                    digest.update(part)
                    remaining -= len(part)
                tmp.flush()
                if not zipfile.is_zipfile(tmp.name):
                    return self.send_error(400)
                inspect_export(tmp.name, reserve + update + SCRATCH)
                name = digest.hexdigest() + ".zip"
                if not (directory / name).exists():
                    os.link(tmp.name, directory / name)
                pointer = directory / "current.next"
                pointer.unlink(missing_ok=True)
                pointer.symlink_to(name)
                pointer.replace(directory / "current")
            return self.send({"stored": True})
        except BlockingIOError:
            return self.send_error(409)
        except SpaceShortage:
            return self.send_error(507)
        except (ValueError, RuntimeError, zipfile.BadZipFile):
            return self.send_error(400)

    def do_POST(self):
        if self.server.server_port == 8097 and self.path == "/upload":
            return self.receive_export()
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
