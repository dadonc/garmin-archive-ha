#!/usr/bin/env bash
# Run from the standalone package repository with the local garmin-archive:pilot image.
set -euo pipefail
root=$(pwd)
# Supervisor otherwise buffers POSTs with its default request-size limit.
grep -qx 'ingress_stream: true' archive/config.yaml
work=$(mktemp -d)
project="garminpilot${RANDOM}"
cd "$work"
mkdir data source
cat > data/options.json <<'JSON'
{"owner_user_id":"00000000000000000000000000000001","timezone":"Europe/Berlin","export_mode":"pilot","cloud_start":""}
JSON
cp "$root/tests/supervisor.py" supervisor.py
chmod 600 data/options.json
python3 "$root/tests/pilot_fixture.py" source/garmin.zip
cat > compose.yml <<'YAML'
services:
  archive:
    image: garmin-archive:pilot
    volumes: [./data:/data, ./source:/config:ro]
    environment:
      SUPERVISOR_TOKEN: synthetic
    depends_on:
      supervisor:
        condition: service_healthy
    networks:
      pilot:
        ipv4_address: 172.30.32.3
  supervisor:
    image: python:3.12-slim-bookworm
    command: [python, /test-supervisor.py]
    volumes: [./supervisor.py:/test-supervisor.py:ro, ./source/garmin.zip:/fixture.zip:ro]
    healthcheck:
      test: ["CMD", "python", "-c", "import socket; socket.create_connection(('127.0.0.1',80),1).close()"]
      interval: 1s
      timeout: 2s
      retries: 20
    networks:
      pilot:
        ipv4_address: 172.30.32.2
networks:
  pilot:
    internal: true
    ipam:
      config:
        - subnet: 172.30.32.0/28
YAML
compose=(docker compose -p "$project" -f "$work/compose.yml")
cleanup() {
  result=$?
  if ((result != 0)); then "${compose[@]}" logs --tail=80 archive; fi
  "${compose[@]}" down
  exit "$result"
}
trap cleanup EXIT
"${compose[@]}" up -d
for _ in {1..120}; do
  if "${compose[@]}" exec -T archive python -c 'import socket; [socket.create_connection(("127.0.0.1",port),1).close() for port in (8097,8098,8099)]' 2>/dev/null; then break; fi
  if ! "${compose[@]}" ps --status running --services | grep -qx archive; then
    "${compose[@]}" logs --tail=40 archive
    exit 1
  fi
  sleep 1
done
"${compose[@]}" cp "$root/tests/smoke.py" supervisor:/tmp/smoke.py
"${compose[@]}" exec -T supervisor python /tmp/smoke.py
"${compose[@]}" logs supervisor | grep -q "Verified the advertised summary endpoint"
minimum=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["homeassistant"])' "$root/hacs.json")
for version in "$minimum" 2026.11.3 2026.12.2; do
  echo "Testing Home Assistant Core $version"
  docker run --rm --network "${project}_pilot" --entrypoint python \
    -v "$root/dashboards:/dashboards:ro" -v "$root/tests:/test:ro" -v "$root/custom_components/garmin_archive:/component:ro" \
    -v "$work/data/summary.key:/test-key:ro" \
    "ghcr.io/home-assistant/raspberrypi4-64-homeassistant:$version" /test/ha_pilot.py /component /test-key
done
"${compose[@]}" cp "$root/tests/pilot_fixture.py" archive:/opt/archive/pilot_fixture.py
"${compose[@]}" cp "$root/tests/reconcile.py" archive:/opt/archive/test_reconcile.py
"${compose[@]}" exec -T archive python /opt/archive/test_reconcile.py
"${compose[@]}" exec -T -u postgres archive pg_dump -Fc garmin > archive.dump
"${compose[@]}" exec -T -u postgres archive createdb garmin_restore_check
"${compose[@]}" exec -T -u postgres archive pg_restore --exit-on-error -d garmin_restore_check < archive.dump
# Verify summaries, precise points, samples and import checkpoints in the independent restore.
content="select jsonb_agg(to_jsonb(snapshot) order by source, val::text) from (
  select 'daily' source, to_jsonb(d) val from ha_daily d
  union all select 'workout', to_jsonb(w) from workout w
  union all select 'point', to_jsonb(p) from workout_point p
  union all select 'sample', to_jsonb(s) from sample s
  union all select 'event', to_jsonb(e) from summary_event e
  union all select 'value', to_jsonb(v) from summary_value v
  union all select 'history', to_jsonb(h) from history_day h
  union all select 'queue', to_jsonb(q) from workout_download q
  union all select 'window', to_jsonb(w) from sleep_window w
  union all select 'stress', to_jsonb(s) from stress_day s
  union all select 'ecg', to_jsonb(r) from ecg_record r
  union all select 'checkpoint', to_jsonb(i) from imported_file i
  union all select 'expected', to_jsonb(i) from original_inventory i
) snapshot"
expected=$("${compose[@]}" exec -T -u postgres archive psql -XAt -d garmin -c "$content")
test -n "$expected"
test "$("${compose[@]}" exec -T -u postgres archive psql -XAt -d garmin_restore_check -c "$content")" = "$expected"
test "$("${compose[@]}" exec -T -u postgres archive psql -XAt -d garmin -c "select has_table_privilege('garmin_reader','workout','SELECT'), has_table_privilege('garmin_reader','workout','UPDATE')")" = 't|f'
"${compose[@]}" restart archive
for _ in {1..60}; do
  if "${compose[@]}" exec -T -u postgres archive pg_isready -q; then break; fi
  sleep 1
done
test "$("${compose[@]}" exec -T -u postgres archive psql -XAt -d garmin -c 'select count(*) from workout_point')" = 4
