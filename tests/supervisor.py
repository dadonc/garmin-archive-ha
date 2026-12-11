"""Supervisor discovery endpoint for the private synthetic network."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.request import Request, urlopen


class Supervisor(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if (
            self.path != "/addons/self/info"
            or self.headers.get("Authorization") != "Bearer synthetic"
        ):
            return self.send_error(403)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(
            json.dumps(
                {
                    "data": {
                        "hostname": "archive",
                        "ingress_url": "/api/hassio_ingress/synthetic-pilot",
                    }
                }
            ).encode()
        )

    def do_POST(self):
        if (
            self.path != "/discovery"
            or self.headers.get("Authorization") != "Bearer synthetic"
        ):
            return self.send_error(403)
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert (
            payload["service"] == "garmin_archive"
            and payload["config"]["host"] == "archive"
        )
        request = Request(
            "http://archive:8098/v1/current",
            headers={"Authorization": "Bearer " + payload["config"]["token"]},
        )
        with urlopen(request, timeout=5) as response:
            assert "metrics" in json.load(response)
        self.send_response(200)
        self.end_headers()
        print("Verified the advertised summary endpoint and credential.", flush=True)


HTTPServer(("0.0.0.0", 80), Supervisor).serve_forever()
