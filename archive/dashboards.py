"""Provision the German dashboards with local route rendering and a common sports calendar."""

import json

from metrics import METRICS

DS = {"type": "grafana-postgresql-datasource", "uid": "garmin_postgres"}
PAGES = {
    "overview": "Heute",
    "sleep": "Schlaf & Erholung",
    "heart": "Herz & Stress",
    "training": "Training",
    "detail": "Aktivitätsdetails",
    "coverage": "Datenabdeckung",
    "metrics": "Messwerte",
    "ecg": "EKG",
}


def panel(title, query, kind="timeseries", unit="short"):
    return {
        "title": title,
        "type": kind,
        "datasource": DS,
        "targets": [
            {
                "refId": "A",
                "rawSql": query,
                "rawQuery": True,
                "editorMode": "code",
                "format": "time_series" if kind == "timeseries" else "table",
                "datasource": DS,
            }
        ],
        "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
    }


def chart(title, keys, unit="short"):
    columns = ", ".join(
        f"""(metrics->>'{key}')::float8 AS "{label}" """ for key, label in keys.items()
    )
    query = f"""SELECT days.d AS time, {columns} FROM generate_series(date_trunc('day',$__timeFrom()::timestamptz),
        date_trunc('day',$__timeTo()::timestamptz),'1 day') days(d) LEFT JOIN ha_daily ON day=days.d::date ORDER BY 1"""
    return panel(title, query, unit=unit)


def generate(folder, prefix):
    folder.mkdir(parents=True, exist_ok=True)
    daily = {
        "overview": [
            chart(
                "Schritte und Ziel", {"steps_today": "Schritte", "step_goal": "Ziel"}
            ),
            chart("Distanz", {"distance_today": "Kilometer"}, "km"),
            chart("Aktive Minuten", {"active_minutes": "Aktiv"}, "m"),
            chart("Letzte Nacht", {"sleep_hours": "Schlaf"}, "h"),
            chart("Body Battery", {"body_battery": "Body Battery"}),
            panel(
                "Letztes Training",
                "SELECT day AS Datum,sport AS Sport,round((meters/1000)::numeric,2) AS km FROM workout WHERE active ORDER BY started DESC LIMIT 1",
                "table",
            ),
            panel(
                "Synchronisierung",
                "SELECT CASE key WHEN 'last_sync' THEN 'Letzter Abgleich' WHEN 'import_status' THEN 'Importstatus' END AS Merkmal,value AS Stand FROM archive_status WHERE key IN ('last_sync','import_status')",
                "table",
            ),
        ],
        "sleep": [
            chart("Schlafdauer", {"sleep_hours": "Stunden"}, "h"),
            chart("Schlafscore", {"sleep_score": "Score"}),
            chart("Nächtliche HRV", {"overnight_hrv": "HRV"}, "ms"),
            chart(
                "Nachtruhe und Erholung",
                {"body_battery_charged": "Body Battery geladen"},
            ),
            chart("Ruhepuls", {"resting_heart_rate": "Ruhepuls"}, "bpm"),
        ],
        "heart": [
            chart("Ruhepuls", {"resting_heart_rate": "Ruhepuls"}, "bpm"),
            chart("Stress", {"average_stress": "Tagesmittel"}),
            chart(
                "Body Battery",
                {"body_battery_high": "Hoch", "body_battery_low": "Tief"},
            ),
        ],
    }
    for page, key, title, unit in (
        ("sleep", "sleep_stage", "Schlafstadien", "short"),
        ("heart", "heart_rate", "Herzfrequenz", "bpm"),
        ("heart", "stress", "Stressverlauf", "short"),
        ("heart", "body_battery", "Body Battery im Verlauf", "short"),
    ):
        daily[page].append(
            panel(
                title,
                f"SELECT stamp AS time,value FROM sample WHERE metric='{key}' AND $__timeFilter(stamp) ORDER BY 1",
                unit=unit,
            )
        )
    for board, title, unit, keys in [
        (
            "overview",
            "Energieumsatz",
            "kcal",
            ["calories", "active_calories", "basal_calories"],
        ),
        (
            "sleep",
            "Schlafphasen · Dauer",
            "m",
            ["sleep_deep", "sleep_light", "sleep_rem", "sleep_awake"],
        ),
        (
            "sleep",
            "Nächtlicher Sauerstoffgehalt",
            "percent",
            ["sleep_spo2", "sleep_spo2_min"],
        ),
        (
            "sleep",
            "Nächtliche Hauttemperatur · Abweichung",
            "celsius",
            ["skin_temp_delta", "skin_temp_delta_week"],
        ),
        (
            "heart",
            "Atemfrequenz",
            "short",
            ["respiration_avg", "respiration_min", "respiration_max"],
        ),
    ]:
        daily[board].append(chart(title, {k: METRICS[k][0] for k in keys}, unit))
    daily["metrics"] = [
        panel(
            "Messwert im Verlauf",
            """SELECT day::timestamptz AS time,(metrics->>${metric:sqlstring})::float8 AS Wert
            FROM ha_daily WHERE $__timeFilter(day::timestamptz) AND jsonb_typeof(metrics->${metric:sqlstring})='number' ORDER BY 1""",
        ),
        panel(
            "Beobachtungen",
            """SELECT measured AS Zeitpunkt,source AS Quelle,metrics->>${metric:sqlstring} AS Wert
            FROM summary_event WHERE $__timeFilter(measured) AND metrics ? ${metric:sqlstring} ORDER BY measured DESC""",
            "table",
        ),
    ]
    daily["ecg"] = [
        panel(
            "Aufzeichnungen",
            """SELECT recorded AS Aufnahme,document->'summary'->>'rhythmClassification' AS Garmin_Einstufung,
          document->'reading'->>'durationInSeconds' AS Sekunden, document->'reading'->>'sampleRate' AS Hz FROM ecg_record ORDER BY recorded DESC""",
            "table",
        ),
        panel(
            "EKG-Aufzeichnung",
            """SELECT recorded+((n-1)::double precision/nullif((document->'reading'->>'sampleRate')::float8,0))*interval '1 second' AS time,
          value::float8 AS Signal FROM ecg_record CROSS JOIN LATERAL jsonb_array_elements_text(document->'reading'->'samples') WITH ORDINALITY p(value,n)
          WHERE id=${recording:sqlstring} ORDER BY n""",
        ),
    ]
    daily["training"] = [
        panel(
            "Rekorde · Garmin Connect",
            """SELECT coalesce(a.day,r.day) AS Datum,coalesce(r.document->>'personalRecordType',a.document->>'personalRecordType') AS Rekord,
            coalesce(a.document->>'value',r.document->>'value') AS Garmin_Quellwert,
            coalesce(a.document->>'current',r.document->>'current') AS Aktuell,
            coalesce(a.document->>'confirmed',r.document->>'confirmed') AS Bestätigt,a.document->>'status' AS API_Status
            FROM (SELECT * FROM source_record WHERE family='personal_records') r
            FULL JOIN api_personal_record a ON a.id=r.document->>'personalRecordId' ORDER BY Datum DESC""",
            "table",
        )
    ]
    for period, label in (("week", "Woche"), ("month", "Monat"), ("year", "Jahr")):
        daily["training"].append(
            panel(
                f"Training je Sport und {label}",
                f"""SELECT date_trunc('{period}',day::timestamp) AS Zeitraum,sport_group AS Sport,
            count(*) AS Einheiten,CASE WHEN count(meters)=count(*) THEN round((sum(meters)/1000)::numeric,2) END AS km,CASE WHEN count(seconds)=count(*) THEN round((sum(seconds)/60)::numeric,1) END AS Minuten
            FROM workout WHERE active AND $__timeFilter(day::timestamp) GROUP BY 1,2 ORDER BY 1 DESC,2""",
                "table",
            )
        )
    daily["training"].append(
        panel(
            "Laufen · Tempo & Ø Puls",
            """SELECT w.started AS Start, round((w.meters/1000)::numeric,2) AS km,
        round((w.seconds*1000/(60*w.meters))::numeric,2) AS "min/km",
        round(avg((p.fields->>'hr')::numeric),1) AS Puls,count(p.fields->>'hr') AS Messwerte
        FROM workout w LEFT JOIN workout_point p ON p.workout_id=w.id AND p.kind='record'
        WHERE w.active AND w.sport_group='running' AND w.meters>0 AND w.seconds>0 AND $__timeFilter(w.started)
        GROUP BY w.id ORDER BY w.started DESC""",
            "table",
        )
    )
    activity = panel(
        "Aktivitäten",
        """SELECT id,active AS Aktiv,started AS Start,sport AS Sport,meters/1000 AS km,seconds/60 AS Minuten,
        (extract(epoch from started)*1000)::bigint AS von,
        (extract(epoch from started+coalesce(seconds,86400)*interval '1 second')*1000)::bigint AS bis
        FROM workout WHERE $__timeFilter(started) ORDER BY started DESC""",
        "table",
    )
    activity["fieldConfig"]["overrides"] = [
        {
            "matcher": {"id": "byName", "options": "id"},
            "properties": [
                {
                    "id": "links",
                    "value": [
                        {
                            "title": "Aktivität öffnen",
                            "url": prefix
                            + "/d/garmin-detail/detail?var-activity=${__value.raw}&from=${__data.fields.von.numeric}&to=${__data.fields.bis.numeric}",
                        }
                    ],
                }
            ],
        }
    ]
    for field in ("von", "bis"):
        activity["fieldConfig"]["overrides"].append(
            {
                "matcher": {"id": "byName", "options": field},
                "properties": [{"id": "custom.hidden", "value": True}],
            }
        )
    daily["training"].append(activity)
    for title, keys in [
        ("Trainingsbereitschaft", ["training_readiness"]),
        ("Trainingsbelastung", ["training_load_acute", "training_load_chronic"]),
        ("Lauftoleranz", ["run_tolerance", "run_acute_distance"]),
        ("Leistungswerte", ["hill_score", "endurance_score"]),
    ]:
        daily["training"].append(chart(title, {k: METRICS[k][0] for k in keys}))
    selected = "workout_id=NULLIF(${activity:sqlstring},'')::bigint"
    daily["detail"] = [
        panel(
            "Runden",
            f"""SELECT seq+1 AS Runde,stamp AS Start,(fields->>'distance')::float8 AS Meter,
        (fields->>'seconds')::float8 AS Sekunden,(fields->>'hr')::float8 AS Puls FROM workout_point WHERE {selected} AND kind='lap' ORDER BY seq""",
            "table",
        )
    ]
    for field, title, unit in (
        ("hr", "Puls", "bpm"),
        ("altitude", "Höhe", "lengthm"),
        ("cadence", "Kadenz", "rpm"),
        ("power", "Leistung", "watt"),
        ("speed", "Geschwindigkeit", "velocityms"),
        ("pace", "Tempo (min/km)", "m"),
        ("stance_time", "Bodenkontaktzeit", "ms"),
        ("step_length", "Schrittlänge", "lengthmm"),
        ("vertical_oscillation", "Vertikale Bewegung", "lengthmm"),
        ("vertical_ratio", "Vertikales Verhältnis", "percent"),
    ):
        expr = (
            "1000/nullif((fields->>'speed')::float8,0)/60"
            if field == "pace"
            else f"(fields->>'{field}')::float8"
        )
        daily["detail"].append(
            panel(
                title,
                f"SELECT stamp AS time,{expr} AS Wert FROM workout_point WHERE {selected} AND kind='record' ORDER BY 1",
                unit=unit,
            )
        )
    daily["detail"].append(
        panel(
            "Schwimmbahnen",
            f"""SELECT seq+1 AS Bahn,stamp AS Zeitpunkt,fields->>'length_type' AS Art,
        fields->>'swim_stroke' AS Schwimmstil, (fields->>'total_strokes')::float8 AS Züge,(fields->>'seconds')::float8 AS Sekunden
        FROM workout_point WHERE {selected} AND kind='length' ORDER BY seq""",
            "table",
        )
    )
    route = panel(
        "GPS-Strecke",
        f"""SELECT stamp AS time,(fields->>'latitude')::float8 AS latitude,
        (fields->>'longitude')::float8 AS longitude FROM workout_point WHERE {selected} AND kind='record'
        AND fields ?& ARRAY['latitude','longitude'] ORDER BY stamp""",
        "geomap",
    )
    route["options"] = {
        "basemap": {
            "type": "xyz",
            "name": "Lokal",
            "config": {"url": prefix + "/tiles/blank.svg"},
        },
        "view": {"id": "fit", "allLayers": True, "zoom": 12},
        "layers": [
            {
                "type": "route",
                "name": "Strecke",
                "location": {
                    "mode": "coords",
                    "latitude": "latitude",
                    "longitude": "longitude",
                },
                "config": {"style": {"lineWidth": 3}},
            }
        ],
    }
    daily["detail"].insert(0, route)
    daily["coverage"] = [
        panel(
            "Tageswerte je Messwert",
            "SELECT key AS Messwert,min(day) AS Beginn,max(day) AS Ende,count(*) AS Tage, max(day)-min(day)+1-count(*) AS Fehlende_Tage FROM ha_daily CROSS JOIN LATERAL jsonb_object_keys(metrics) key GROUP BY key ORDER BY 1",
            "table",
        ),
        panel(
            "Detailmessungen",
            "SELECT metric AS Messwert,min(stamp) AS Beginn,max(stamp) AS Ende,count(*) AS Messpunkte FROM sample GROUP BY metric ORDER BY 1",
            "table",
        ),
        panel(
            "Detailabdeckung je Tag",
            """SELECT (stamp AT TIME ZONE current_setting('TIMEZONE'))::date AS Datum,metric AS Messwert,
            count(*) AS Messpunkte FROM sample WHERE $__timeFilter(stamp) GROUP BY 1,2 ORDER BY 1 DESC,2""",
            "table",
        ),
        panel(
            "Importstand",
            "SELECT key AS Merkmal,value AS Stand FROM archive_status WHERE key IN ('import_status','last_sync','export_inventory','export_result','skipped') ORDER BY 1",
            "table",
        ),
    ]
    daily["coverage"].extend(
        [
            panel(
                "Quellen und Verfügbarkeit",
                """WITH vals AS (SELECT day,key FROM ha_daily CROSS JOIN LATERAL jsonb_object_keys(metrics) key)
            SELECT c.label AS Messwert,'sensor.garmin_'||c.metric AS Entität,c.family AS Familie,
            CASE WHEN proof.metric IS NOT NULL THEN 'Automatisch · API bestätigt'
                 WHEN EXISTS(SELECT FROM stress_evidence e WHERE e.metric=c.metric AND e.verified) THEN 'Automatisch · aus Stressminuten und Schlafzeiten'
                 WHEN EXISTS(SELECT FROM stress_evidence e WHERE e.metric=c.metric AND e.matches<e.tested) THEN 'Export · Stressberechnung weicht ab'
                 WHEN EXISTS(SELECT FROM stress_evidence e WHERE e.metric=c.metric) THEN 'Stressberechnung · weitere Vergleiche nötig'
                 WHEN EXISTS(SELECT 1 FROM api_boundary_proof p WHERE p.metric=c.metric GROUP BY p.metric HAVING count(*)>=2) THEN 'Automatisch · aus API-Messpunkten'
                 WHEN EXISTS(SELECT 1 FROM api_total_check p WHERE p.metric=c.metric OR (c.metric='fitness_age_vigorous_minutes' AND p.metric='fitness_age_minutes_from_weekly_mean') GROUP BY p.metric HAVING count(*)>=2 AND bool_and(p.matched)) THEN 'Automatisch · aus API-Trainingsdaten berechnet'
                 WHEN c.metric LIKE 'workout%' THEN 'Automatisch · aus Aktivitäten berechnet'
                 WHEN EXISTS (SELECT 1 FROM api_field_check t WHERE t.metric=c.metric AND t.result='API-Code vorhanden · Zuordnung offen') THEN 'API-Code vorhanden · Zuordnung offen'
                 WHEN EXISTS (SELECT 1 FROM api_field_check t WHERE t.metric=c.metric AND (t.result LIKE 'Abruf%fehlgeschlagen' OR t.result IS NULL)) THEN 'API-Prüfung unvollständig'
                 WHEN EXISTS (SELECT 1 FROM api_field_check t WHERE t.metric=c.metric AND t.result='Kein Feldwert') THEN 'Export belegt · API an Referenztagen ohne Feldwert'
                 ELSE c.updating END AS Aktualisierung,
            min(v.day) AS Beginn,max(v.day) AS Ende,count(v.day) AS Tage,max(v.day)-min(v.day)+1-count(v.day) AS Tage_ohne_Wert
            FROM metric_catalog c LEFT JOIN api_seen proof USING(metric) LEFT JOIN vals v ON c.metric=v.key WHERE v.key IS NOT NULL OR EXISTS (SELECT 1 FROM summary_snapshot u WHERE u.metric=c.metric) GROUP BY c.metric,proof.metric ORDER BY c.label""",
                "table",
            ),
            panel(
                "Private Datenquellen",
                """SELECT s.label AS Quelle,
                CASE WHEN a.metric IS NOT NULL THEN 'Automatisch · API bestätigt'
                     WHEN s.automatic THEN 'API eingerichtet · noch kein Nachweis'
                     ELSE 'Export erforderlich' END AS Aktualisierung
                FROM (VALUES
                 ('private:ecg','EKG · Signal',true),
                 ('private:ecg_summary','EKG · Garmin-Einstufung',true),
                 ('private:ecg_original','EKG · ursprüngliche Geräte-FIT-Datei',false),
                 ('private:wellness_fit','Tägliche Wellness-FIT-Dateien',true),
                 ('private:device_backup','Gerätesicherungen und Trainingszustandsdateien außerhalb der täglichen FIT-Pakete',false),
                 ('private:snapshot','Health Snapshot · Sitzung',true),
                 ('private:snapshot_epochs','Health Snapshot · Zeitreihe',true),
                 ('private:snapshot_fit','Health Snapshot · FIT-Datei',true),
                 ('private:personal_records','Persönliche Rekorde',true),
                 ('private:workout_fit','Aktivitäten · Original-FIT',true),
                 ('private:workout_gps','Aktivitäten · GPS-Strecke',true),
                 ('private:workout_laps','Aktivitäten · Runden und Splits',true),
                 ('private:running_dynamics','Laufen · Laufdynamik im Zeitverlauf',true),
                 ('private:swim_lengths','Schwimmen · einzelne Bahnen',true),
                 ('detail:steps_interval','Schritte je Garmin-Zeitintervall',true),
                 ('detail:monitoring_steps','Schritte aus der FIT-Aufzeichnung',true),
                 ('detail:spo2','Pulse Ox · Einzelmessungen',true),
                 ('detail:skin_temp_night','Hauttemperatur · Nachtmessungen',true)
                ) s(metric,label,automatic) LEFT JOIN api_seen a USING(metric) ORDER BY 1""",
                "table",
            ),
            panel(
                "API-Vergleich mit dem Export",
                """SELECT c.label AS Messwert,t.metric AS Schlüssel,t.day AS Referenztag,coalesce(t.result,'Ausstehend') AS Ergebnis,t.requests AS Abrufe
                FROM api_field_check t JOIN metric_catalog c USING(metric) ORDER BY 1,3""",
                "table",
            ),
            panel(
                "Stress wach und im Schlaf · Vergleich mit dem Export",
                """SELECT c.label AS Messwert, e.matches AS Identisch, e.tested AS Verglichen,
                CASE WHEN e.verified THEN 'Automatisch' WHEN e.matches<e.tested THEN 'Abweichung' ELSE 'Prüfung läuft' END AS Berechnung
                FROM metric_catalog c LEFT JOIN stress_evidence e USING(metric)
                WHERE c.metric LIKE '%stress%_awake' OR c.metric LIKE '%stress%_asleep' ORDER BY 1""",
                "table",
            ),
            panel(
                "Stress · Berechnung je Tag",
                """SELECT s.day AS Datum,coalesce(s.result,'Ausstehend') AS Verfahren,
                (SELECT count(*) FROM jsonb_object_keys(s.readings)) AS Berechnet,
                count(c.metric) AS Verglichen, count(c.metric) FILTER(WHERE c.matched) AS Identisch,
                s.checked AS Geprüft FROM stress_day s LEFT JOIN stress_comparison c USING(day)
                GROUP BY s.day ORDER BY s.day DESC""",
                "table",
            ),
            panel(
                "Quellfelder",
                "SELECT family AS Quelle,path AS Feld,disposition AS Zuordnung,metric AS Messwert FROM source_field ORDER BY 1,2",
                "table",
            ),
            panel(
                "Originalquellen",
                """SELECT family AS Quelle,min(day) AS Beginn,max(day) AS Ende,count(*) AS Datensätze
                FROM source_record GROUP BY family UNION ALL SELECT 'FIT',NULL,NULL,count(*) FROM original_fit ORDER BY 1""",
                "table",
            ),
            panel(
                "Garmin-Abfragen",
                "SELECT family AS Familie,result AS Ergebnis,count(*) AS Tage,max(checked) AS Letzte_Prüfung FROM family_check GROUP BY 1,2 ORDER BY 1,2",
                "table",
            ),
        ]
    )
    for page, panels in daily.items():
        variables = []
        if page == "detail":
            select = "SELECT sport||' · '||started::text AS __text,id::text AS __value FROM workout ORDER BY started DESC"
            variables = [
                {
                    "name": "activity",
                    "label": "Aktivität",
                    "type": "query",
                    "datasource": DS,
                    "query": select,
                    "definition": select,
                    "refresh": 1,
                }
            ]
        if page in ("metrics", "ecg"):
            name, label, query = (
                (
                    "metric",
                    "Messwert",
                    "SELECT label||coalesce(' ('||unit||')','') AS __text,metric AS __value FROM metric_catalog WHERE metric IN (SELECT DISTINCT metric FROM summary_value) ORDER BY 1",
                )
                if page == "metrics"
                else (
                    "recording",
                    "Aufzeichnung",
                    "SELECT recorded::text AS __text,id AS __value FROM ecg_record ORDER BY recorded DESC",
                )
            )
            variables = [
                {
                    "name": name,
                    "label": label,
                    "type": "query",
                    "datasource": DS,
                    "query": query,
                    "definition": query,
                    "refresh": 1,
                }
            ]
        for i, p in enumerate(panels):
            p.update(
                id=i + 1,
                gridPos={"x": (i % 2) * 12, "y": (i // 2) * 8, "w": 12, "h": 8},
            )
        dashboard = {
            "uid": "garmin-" + page,
            "title": PAGES[page],
            "schemaVersion": 39,
            "timezone": "browser",
            "editable": False,
            "time": {"from": "now/d" if page == "overview" else "now-30d", "to": "now"},
            "templating": {"list": variables},
            "panels": panels,
            "links": [
                {
                    "type": "link",
                    "title": name,
                    "url": prefix + "/d/garmin-" + key + "/" + key,
                    "keepTime": True,
                }
                for key, name in PAGES.items()
                if key != page
            ]
            + [
                {
                    "type": "link",
                    "title": "Einrichtung",
                    "url": prefix + "/setup",
                    "targetBlank": True,
                }
            ],
        }
        (folder / f"{page}.json").write_text(json.dumps(dashboard, ensure_ascii=False))
