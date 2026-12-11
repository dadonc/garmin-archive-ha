#!/usr/bin/env bash
# Run from the standalone package repository with the local garmin-archive:pilot image.
set -euo pipefail
root=$(pwd)
work=$(mktemp -d)
project="garminpilot${RANDOM}"
cd "$work"
mkdir data source
cat > data/options.json <<'JSON'
{"owner_user_id":"00000000000000000000000000000001","timezone":"Europe/Berlin","export_mode":"pilot","cloud_start":""}
JSON
python3 "$root/tests/pilot_fixture.py" source/garmin.zip
cat > compose.yml <<'YAML'
services:
  archive:
    image: garmin-archive:pilot
    volumes: [./data:/data, ./source:/config:ro]
    environment:
      TEST_INGRESS_PATH: /api/hassio_ingress/synthetic-pilot
    networks:
      pilot:
        ipv4_address: 172.30.32.3
  supervisor:
    image: python:3.12-slim-bookworm
    command: [sleep, "3600"]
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
trap '"${compose[@]}" down' EXIT
"${compose[@]}" up -d
for _ in {1..120}; do
  if "${compose[@]}" exec -T archive python -c 'import socket; socket.create_connection(("127.0.0.1",8099),1)' 2>/dev/null; then break; fi
  if ! "${compose[@]}" ps --status running --services | grep -qx archive; then
    "${compose[@]}" logs --tail=40 archive
    exit 1
  fi
  sleep 1
done
"${compose[@]}" cp "$root/tests/smoke.py" supervisor:/tmp/smoke.py
"${compose[@]}" exec -T supervisor python /tmp/smoke.py
docker run --rm --network "${project}_pilot" --entrypoint python -v "$root/tests:/test:ro" -v "$root/custom_components/garmin_archive:/component:ro" -v "$work/data/summary.key:/test-key:ro" ghcr.io/home-assistant/raspberrypi4-64-homeassistant:2026.11.3 /test/ha_pilot.py /component /test-key
"${compose[@]}" cp "$root/tests/reconcile.py" archive:/opt/archive/test_reconcile.py
"${compose[@]}" exec -T archive python /opt/archive/test_reconcile.py
"${compose[@]}" exec -T -u postgres archive pg_dump -Fc garmin > archive.dump
"${compose[@]}" exec -T -u postgres archive createdb garmin_restore_check
"${compose[@]}" exec -T -u postgres archive pg_restore --exit-on-error -d garmin_restore_check < archive.dump
test "$("${compose[@]}" exec -T -u postgres archive psql -XAt -d garmin_restore_check -c 'select count(*) from workout_point')" = 4
"${compose[@]}" restart archive
for _ in {1..60}; do
  if "${compose[@]}" exec -T -u postgres archive pg_isready -q; then break; fi
  sleep 1
done
test "$("${compose[@]}" exec -T -u postgres archive psql -XAt -d garmin -c 'select count(*) from workout_point')" = 4
