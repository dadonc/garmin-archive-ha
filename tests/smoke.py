"""Run from the synthetic Supervisor container after the archive app starts."""

import json
import re
import time
from html import unescape
from urllib.error import HTTPError
from urllib.request import Request, urlopen

HOST = "http://archive:"
OWNER = {"X-Remote-User-Id": "00000000000000000000000000000001"}


def request(path, headers=None, data=None):
    req = Request(HOST + path, headers=headers or {}, data=data)
    with urlopen(req, timeout=10) as res:
        return res.read()


def denied(path, headers, code, data=None):
    try:
        request(path, headers, data)
    except HTTPError as err:
        assert err.code == code, (path, err.code)
    else:
        raise AssertionError(path + " should have been denied")


def run():
    denied("8098/v1/current", {}, 401)
    for path in ("/", "/setup", "/api/search", "/api/dashboards/uid/garmin-detail"):
        denied("8099" + path, {}, 403)
        denied(
            "8099" + path, {"X-Remote-User-Id": "00000000000000000000000000000002"}, 403
        )
    denied(
        "8099/api/ds/query",
        {
            "X-Remote-User-Id": "00000000000000000000000000000002",
            "Content-Type": "application/json",
        },
        403,
        b"{}",
    )
    setup = request("8099/setup", OWNER).decode()
    assert "setup?size=" in setup and "Update-Puffer" in setup
    denied("8099/setup?size=1024", {}, 403)
    for bad in ("-1", "", "junk", "1073741825"):
        denied("8099/setup?size=" + bad, OWNER, 413)
    plan = json.loads(request("8099/setup?size=8192", OWNER))
    assert plan["ok"] and plan["buffer"] == plan["nested"] == 8192
    assert (
        plan["margin"]
        == plan["free"] - plan["required"] - plan["reserve"] - plan["update"]
    )
    denied("8098/upload", {}, 404, b"private")
    denied(
        "8099/upload",
        {"X-Remote-User-Id": "00000000000000000000000000000002"},
        403,
        b"private",
    )
    denied("8099/upload", OWNER, 403, b"private")
    nonce = re.search(r'name=nonce value="([^"]+)"', setup)[1]
    denied("8099/upload", {**OWNER, "X-Garmin-Nonce": nonce}, 400, b"invalid")
    with open("/fixture.zip", "rb") as source:
        # HA Core and Supervisor forward incoming bodies as streams without Content-Length.
        chunks = iter(lambda: source.read(16384), b"")
        assert json.loads(
            request("8099/upload", {**OWNER, "X-Garmin-Nonce": nonce}, chunks)
        ) == {"stored": True}
    key = unescape(re.search(r"<code>([^<]+)</code>", setup)[1])
    headers = {"Authorization": "Bearer " + key}
    for _ in range(60):
        rows = json.loads(request("8098/v1/history", headers))["days"]
        if rows:
            break
        time.sleep(1)
    assert len(rows) == 3 and rows[0]["metrics"]["steps_today"] == 4100
    now = json.loads(request("8098/v1/current", headers))["metrics"]
    assert (
        now["workout_km_running"] == 1.5
        and now["sleep_hours"] == 7
        and now["resting_heart_rate"] == 55
    )
    current = json.loads(request("8098/v1/current", headers))
    assert (
        current["latest"]["vo2max_running"] == 45
        and current["observed"]["vo2max_running"] < current["day"]
    )
    assert now["training_readiness"] == 75 and now["health_skin_temp"] == -0.4
    for route in ("8098/v1/history", "8098/v1/current"):
        body = request(route, headers)
        assert all(
            secret not in body
            for secret in (
                b"latitude",
                b"rhythmClassification",
                b"SYNTHETIC_ONLY",
                b'"samples"',
            )
        )
    denied(
        "8099/api/dashboards/uid/garmin-ecg",
        {"X-Remote-User-Id": "00000000000000000000000000000002"},
        403,
    )
    for _ in range(60):
        try:
            dashboards = json.loads(request("8099/api/search", OWNER))
            if len([d for d in dashboards if d.get("type") == "dash-db"]) == 8:
                break
        except HTTPError as e:
            if e.code not in (502, 503):
                raise
        time.sleep(1)
    else:
        raise AssertionError("Grafana dashboards missing")
    for d in (
        "overview",
        "sleep",
        "heart",
        "training",
        "detail",
        "coverage",
        "metrics",
        "ecg",
    ):
        board = json.loads(request("8099/api/dashboards/uid/garmin-" + d, OWNER))[
            "dashboard"
        ]
        assert board["panels"]
        for p in board["panels"]:
            target = p["targets"][0]
            target["rawSql"] = (
                target["rawSql"]
                .replace("${activity:sqlstring}", "'1'")
                .replace("${metric:sqlstring}", "'steps_today'")
                .replace("${recording:sqlstring}", "'synthetic'")
            )
            body = {"from": "1577836800000", "to": "1893456000000", "queries": [target]}
            out = json.loads(
                request(
                    "8099/api/ds/query",
                    {**OWNER, "Content-Type": "application/json"},
                    json.dumps(body).encode(),
                )
            )
            result = out["results"]["A"]
            assert "error" not in result, (d, p["title"], result.get("error"))
            if p["title"] == "Schritte und Ziel":
                assert 4103 in result["frames"][0]["data"]["values"][1]
            if p["title"] == "Persönliche Rekorde in Garmin Connect":
                assert "Best 1km Run" in result["frames"][0]["data"]["values"][1]
            if p["title"] == "GPS-Strecke":
                assert len(result["frames"][0]["data"]["values"][0]) == 3
            if p["title"] == "Aktivitäten":
                _, active, starts, _, _, minutes, lower, upper = result["frames"][0][
                    "data"
                ]["values"]
                assert all(active)
                assert lower == starts
                assert upper == [round(t + m * 60000) for t, m in zip(starts, minutes)]
                data_link = p["fieldConfig"]["overrides"][0]["properties"][0]["value"][
                    0
                ]["url"]
                assert (
                    "from=${__data.fields.von.numeric}&to=${__data.fields.bis.numeric}"
                    in data_link
                )
    print(
        "Verified eight Grafana dashboards and all panel SQL, native summary API, historical steps, FIT route, and owner-only ingress."
    )


if __name__ == "__main__":
    run()
