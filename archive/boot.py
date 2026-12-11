"""Start the archive on HAOS. Persistent application state lives under /data."""

import json
import os
import pwd
import re
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import psycopg
from dashboards import generate
from psycopg import sql

DATA = Path("/data")
RUN = Path("/run/archive")
children = []


def private_dir(path, user):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = pwd.getpwnam(user)
    os.chown(path, identity.pw_uid, identity.pw_gid)


def secret(name):
    file = DATA / name
    if not file.exists():
        with file.open("x") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(secrets.token_hex(32))
    return file.read_text().strip()


def process(args, env, user):
    identity = pwd.getpwnam(user)
    child = subprocess.Popen(
        args, env=env, user=identity.pw_uid, group=identity.pw_gid, extra_groups=[]
    )
    children.append(child)
    return child


def main():
    options = json.loads((DATA / "options.json").read_text())
    owner = options["owner_user_id"]
    if not re.fullmatch("[0-9a-f]{32}", owner):
        raise SystemExit(
            "Set owner_user_id to the intended HA user's 32-character ID in app configuration."
        )
    ZoneInfo(options["timezone"])
    supervisor = os.environ.pop("SUPERVISOR_TOKEN", None)
    if supervisor:
        req = Request(
            "http://supervisor/addons/self/info",
            headers={"Authorization": "Bearer " + supervisor},
        )
        with urlopen(req, timeout=10) as response:
            info = json.load(response)["data"]
            prefix = info["ingress_url"]
    else:
        prefix = os.environ.get("TEST_INGRESS_PATH", "")
    if prefix and not re.fullmatch(r"/api/hassio_ingress/[A-Za-z0-9_-]+/?", prefix):
        raise ValueError("Unexpected ingress prefix")
    prefix = prefix.rstrip("/")
    RUN.mkdir(mode=0o755, exist_ok=True)
    private_dir(DATA / "tokens", "garmin")
    private_dir(DATA / "imports", "garmin")
    private_dir(DATA / "grafana", "grafana")
    # All daemon-specific credentials are supplied only to the process which needs them.
    base = dict(
        os.environ,
        TZ=options["timezone"],
        TOKEN_DIR=str(DATA / "tokens"),
        DATABASE_BACKEND="postgres",
        POSTGRES_DATABASE=options.get("postgres_database") or "garmin",
        POSTGRES_PORT="5432",
        POSTGRES_HOST=options.get("postgres_host") or "127.0.0.1",
        POSTGRES_SSLMODE="require" if options.get("postgres_host") else "disable",
    )
    external = bool(options.get("postgres_host"))
    writer = options["postgres_password"] if external else secret("writer.key")
    reader = options["reader_password"] if external else secret("reader.key")
    if not external:
        pg = DATA / "pg15"
        private_dir(pg, "postgres")
        user = pwd.getpwnam("postgres")

        def admin(args):
            return subprocess.run(
                args, user=user.pw_uid, group=user.pw_gid, extra_groups=[], check=True
            )

        if not (pg / "PG_VERSION").exists():
            admin(
                [
                    "initdb",
                    "-D",
                    str(pg),
                    "--auth-local=peer",
                    "--auth-host=scram-sha-256",
                    "--encoding=UTF8",
                    "--locale=C",
                ]
            )
        process(
            [
                "postgres",
                "-D",
                str(pg),
                "-c",
                "listen_addresses=127.0.0.1",
                "-c",
                "shared_buffers=64MB",
            ],
            base,
            "postgres",
        )
        for _ in range(120):
            if (
                subprocess.run(
                    ["pg_isready", "-q", "-U", "postgres"], check=False
                ).returncode
                == 0
            ):
                break
            time.sleep(0.25)
        roles = ""
        for role, password in (("garmin_writer", writer), ("garmin_reader", reader)):
            roles += f"DO $$ BEGIN IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='{role}') THEN CREATE ROLE {role} LOGIN; END IF; END $$;\n"
            roles += (
                sql.SQL("ALTER ROLE {} PASSWORD {};\n")
                .format(sql.Identifier(role), sql.Literal(password))
                .as_string()
            )
        subprocess.run(
            ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", "postgres"],
            input=roles,
            text=True,
            user=user.pw_uid,
            group=user.pw_gid,
            check=True,
        )
        exists = subprocess.check_output(
            [
                "psql",
                "-XAt",
                "-d",
                "postgres",
                "-c",
                "SELECT 1 FROM pg_database WHERE datname='garmin'",
            ],
            user=user.pw_uid,
            group=user.pw_gid,
        )
        if not exists.strip():
            admin(["createdb", "-O", "garmin_writer", "garmin"])
    write_env = dict(base, POSTGRES_USER="garmin_writer", POSTGRES_PASSWORD=writer)
    read_env = dict(
        base,
        POSTGRES_USER="garmin_reader",
        POSTGRES_PASSWORD=reader,
        SUMMARY_KEY=secret("summary.key"),
    )
    subprocess.run(
        [sys.executable, "-c", "from archive import initialize; initialize()"],
        env=write_env,
        check=True,
    )
    with psycopg.connect(
        host=base["POSTGRES_HOST"],
        dbname=base["POSTGRES_DATABASE"],
        user="garmin_writer",
        password=writer,
        sslmode=base["POSTGRES_SSLMODE"],
    ) as db:
        db.execute("GRANT USAGE ON SCHEMA public TO garmin_reader")
        db.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO garmin_reader")
        db.execute(
            "ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO garmin_reader"
        )
    generate(RUN / "dashboards", prefix)
    provision = RUN / "provision"
    for folder in (
        "datasources",
        "dashboards",
        "alerting",
        "plugins",
        "access-control",
    ):
        (provision / folder).mkdir(parents=True, exist_ok=True)
    conf = provision / "datasources/archive.yaml"
    conf.write_text(
        json.dumps(
            {
                "apiVersion": 1,
                "datasources": [
                    {
                        "name": "Garmin",
                        "uid": "garmin_postgres",
                        "type": "grafana-postgresql-datasource",
                        "url": base["POSTGRES_HOST"] + ":5432",
                        "access": "proxy",
                        "user": "garmin_reader",
                        "secureJsonData": {"password": reader.replace("$", "$$")},
                        "jsonData": {
                            "database": base["POSTGRES_DATABASE"],
                            "sslmode": base["POSTGRES_SSLMODE"],
                        },
                        "editable": False,
                    }
                ],
            }
        )
    )
    os.chown(conf, pwd.getpwnam("grafana").pw_uid, -1)
    conf.chmod(0o600)
    (provision / "dashboards/archive.yaml").write_text(
        json.dumps(
            {
                "apiVersion": 1,
                "providers": [
                    {
                        "name": "Garmin",
                        "folder": "Garmin",
                        "options": {"path": "/run/archive/dashboards"},
                    }
                ],
            }
        )
    )
    ge = dict(
        base,
        HOME=str(DATA / "grafana"),
        GF_LOG_LEVEL="warn",
        GF_PATHS_DATA=str(DATA / "grafana"),
        GF_PATHS_LOGS=str(DATA / "grafana"),
        GF_PATHS_PLUGINS=str(DATA / "grafana" / "plugins"),
        GF_PATHS_PROVISIONING=str(provision),
        GF_SERVER_HTTP_ADDR="127.0.0.1",
        GF_SERVER_HTTP_PORT="3000",
        GF_SERVER_ROOT_URL=f"http://localhost{prefix}/",
        GF_SECURITY_ALLOW_EMBEDDING="true",
        GF_AUTH_PROXY_ENABLED="true",
        GF_AUTH_PROXY_HEADER_NAME="X-WEBAUTH-USER",
        GF_AUTH_PROXY_WHITELIST="127.0.0.1",
        GF_AUTH_ANONYMOUS_ENABLED="false",
        GF_AUTH_BASIC_ENABLED="false",
        GF_AUTH_DISABLE_LOGIN_FORM="true",
        GF_USERS_AUTO_ASSIGN_ORG_ROLE="Viewer",
        GF_SECURITY_ADMIN_PASSWORD=secret("grafana.key"),
        GF_ANALYTICS_REPORTING_ENABLED="false",
        GF_ANALYTICS_CHECK_FOR_UPDATES="false",
        GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES="false",
        GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH="/run/archive/dashboards/overview.json",
    )
    process(
        ["/opt/grafana/bin/grafana", "server", "--homepath=/opt/grafana"], ge, "grafana"
    )
    process([sys.executable, "server.py"], read_env, "garmin")
    collector_env = dict(
        write_env,
        EXPORT_MODE=options["export_mode"],
        CLOUD_START=options.get("cloud_start") or "",
    )
    process([sys.executable, "collector.py"], collector_env, "garmin")
    # Supervisor replaces the user identity header. Only its internal address may supply it.
    nginx = (
        (Path(__file__).with_name("ingress.conf"))
        .read_text()
        .replace("OWNER_ID", owner)
    )
    (RUN / "nginx.conf").write_text(nginx)
    process(["nginx", "-c", str(RUN / "nginx.conf"), "-g", "daemon off;"], base, "root")
    if supervisor:
        discovery = {
            "service": "garmin_archive",
            "config": {
                "host": info.get("hostname") or info["slug"].replace("_", "-"),
                "token": read_env["SUMMARY_KEY"],
            },
        }
        request = Request(
            "http://supervisor/discovery",
            data=json.dumps(discovery).encode(),
            headers={
                "Authorization": "Bearer " + supervisor,
                "Content-Type": "application/json",
            },
        )
        try:
            # Verify exactly the address and credential supplied to HA discovery before advertising them.
            summary_host = discovery["config"]["host"]
            if not re.fullmatch(r"[a-z0-9-]+", summary_host):
                raise ValueError("Invalid internal app hostname")
            probe = Request(
                f"http://{summary_host}:8098/v1/current",
                headers={"Authorization": "Bearer " + read_env["SUMMARY_KEY"]},
            )
            for attempt in range(15):
                try:
                    with urlopen(probe, timeout=3) as response:
                        if "metrics" not in json.load(response):
                            raise ValueError("Unexpected summary response")
                    break
                except OSError:
                    if attempt == 14:
                        raise
                    time.sleep(1)
            print(
                f"Verified read-only summary connection to {summary_host}:8098.",
                flush=True,
            )
            with urlopen(request, timeout=10):
                pass
        except (OSError, ValueError):
            print(
                "Automatic summary discovery unavailable; use the setup page.",
                flush=True,
            )
    while all(p.poll() is None for p in children):
        time.sleep(1)
    exited = next(p for p in children if p.poll() is not None)
    service = Path(
        exited.args[1] if exited.args[0] == sys.executable else exited.args[0]
    ).name
    raise RuntimeError(f"{service} exited with status {exited.returncode}")


def stop(*_):
    raise SystemExit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    try:
        main()
    finally:
        for p in reversed(children):
            if p.poll() is None:
                p.send_signal(
                    signal.SIGINT
                    if Path(p.args[0]).name == "postgres"
                    else signal.SIGTERM
                )
                try:
                    p.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    p.kill()
