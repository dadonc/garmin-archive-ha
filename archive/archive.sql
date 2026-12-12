CREATE TABLE IF NOT EXISTS day_source(day date, source text, metrics jsonb NOT NULL, PRIMARY KEY(day,source));
CREATE TABLE IF NOT EXISTS workout(id bigserial PRIMARY KEY, garmin_id text UNIQUE, started timestamptz NOT NULL,
    day date NOT NULL, sport text NOT NULL, sport_group text NOT NULL, seconds float8, meters float8, priority smallint NOT NULL);
ALTER TABLE workout ADD COLUMN IF NOT EXISTS active boolean NOT NULL DEFAULT true;
ALTER TABLE workout ADD COLUMN IF NOT EXISTS missing_since timestamptz;
CREATE TABLE IF NOT EXISTS workout_download(
    workout_id bigint PRIMARY KEY REFERENCES workout, attempts int NOT NULL DEFAULT 0,
    retry_at timestamptz NOT NULL DEFAULT now(), problem text);
CREATE TABLE IF NOT EXISTS cloud_original(workout_id bigint PRIMARY KEY REFERENCES workout);
CREATE INDEX IF NOT EXISTS workout_started ON workout(started);
CREATE TABLE IF NOT EXISTS workout_point(workout_id bigint REFERENCES workout, kind text, stamp timestamptz, seq int,
    fields jsonb NOT NULL, PRIMARY KEY(workout_id,kind,stamp,seq));
CREATE TABLE IF NOT EXISTS sample(metric text, stamp timestamptz, value float8 NOT NULL, priority smallint NOT NULL,
    PRIMARY KEY(metric,stamp));
CREATE TABLE IF NOT EXISTS checked_day(day date PRIMARY KEY, fetched timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS archive_status(key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS imported_file(digest text, member text, selection text, PRIMARY KEY(digest,member,selection));
ALTER TABLE imported_file ADD COLUMN IF NOT EXISTS outcome text NOT NULL DEFAULT 'ok';
CREATE TABLE IF NOT EXISTS summary_event (
    day date NOT NULL, family text NOT NULL, source text NOT NULL, measured timestamptz NOT NULL,
    metrics jsonb NOT NULL, PRIMARY KEY(day,family,source,measured)
);
CREATE TABLE IF NOT EXISTS summary_value (
    day date NOT NULL, metric text NOT NULL, source text NOT NULL, measured timestamptz NOT NULL,
    value jsonb NOT NULL, PRIMARY KEY(day,metric,source)
);
CREATE INDEX IF NOT EXISTS summary_value_latest ON summary_value(metric, day DESC, measured DESC);
CREATE TABLE IF NOT EXISTS metric_catalog(metric text PRIMARY KEY, label text NOT NULL, unit text, family text NOT NULL, updating text NOT NULL);
CREATE TABLE IF NOT EXISTS source_field(family text, path text, disposition text NOT NULL, metric text, PRIMARY KEY(family,path));
CREATE TABLE IF NOT EXISTS family_check(day date, family text, checked timestamptz DEFAULT now(), result text NOT NULL, PRIMARY KEY(day,family));
CREATE TABLE IF NOT EXISTS ecg_record(id text PRIMARY KEY, recorded timestamptz NOT NULL, document jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS ecg_original(digest text PRIMARY KEY, content bytea NOT NULL);
CREATE TABLE IF NOT EXISTS stress_day(
    day date PRIMARY KEY, checked timestamptz, result text, readings jsonb, expires timestamptz);
CREATE OR REPLACE VIEW stress_comparison AS
 SELECT s.day,v.metric,s.result,s.readings->v.metric=v.value AS matched
 FROM stress_day s JOIN summary_value v ON v.day=s.day AND v.source='export'
 WHERE s.readings ? v.metric AND s.expires IS NULL;
CREATE OR REPLACE VIEW stress_evidence AS
 SELECT metric, count(*) AS tested, count(*) FILTER (WHERE matched) AS matches,
        count(*)>=3 AND bool_and(matched) AS verified
 FROM stress_comparison GROUP BY metric;
CREATE OR REPLACE VIEW metric_days AS
 SELECT DISTINCT ON (day,metric) day,metric,value,source,measured FROM (
    SELECT day,metric,value,source,measured FROM summary_value
    UNION ALL
    SELECT s.day,r.key,r.value,'api_samples',s.checked
    FROM stress_day s CROSS JOIN LATERAL jsonb_each(s.readings) r
    JOIN stress_evidence e ON e.metric=r.key AND e.verified
    WHERE (s.expires IS NULL OR s.expires>now())
      AND NOT EXISTS(SELECT FROM day_source d WHERE d.day=s.day AND d.source='export')
 ) candidates
 ORDER BY day,metric,(source='cloud') DESC,(source='api_samples'),measured DESC,source;

CREATE TABLE IF NOT EXISTS export_activity_day(day date PRIMARY KEY);
CREATE OR REPLACE VIEW ha_daily AS
WITH dates AS (SELECT day FROM day_source UNION SELECT day FROM workout UNION SELECT day FROM checked_day UNION SELECT day FROM summary_value),
sport_totals AS (
    SELECT day,coalesce(sport_group,'all') AS sport,count(*) AS n,
    CASE WHEN count(seconds)=count(*) THEN sum(seconds)/60 END AS minutes,
    CASE WHEN count(meters)=count(*) THEN sum(meters)/1000 END AS km
    FROM workout WHERE active GROUP BY GROUPING SETS ((day,sport_group),(day))
), totals AS (
    SELECT day,jsonb_object_agg(metric,val) AS metrics FROM sport_totals
    CROSS JOIN LATERAL (VALUES ('workouts_'||sport,n::float8),('workout_minutes_'||sport,minutes),('workout_km_'||sport,km)) AS t(metric,val)
    GROUP BY day
), zero_totals AS (
    SELECT jsonb_object_agg(prefix||sport,0) AS metrics FROM
    unnest(ARRAY['all','running','cycling','walking','swimming','strength','other']) sport,
    unnest(ARRAY['workouts_','workout_minutes_','workout_km_']) prefix
)
SELECT dates.day,jsonb_strip_nulls(coalesce(e.metrics,'{}') || coalesce(x.metrics,'{}') || coalesce(c.metrics,'{}') ||
    CASE WHEN checked_day.day IS NOT NULL OR export_activity_day.day IS NOT NULL THEN zero_totals.metrics ELSE '{}' END || coalesce(t.metrics,'{}')) AS metrics
FROM dates CROSS JOIN zero_totals LEFT JOIN day_source e ON e.day=dates.day AND e.source='export'
LEFT JOIN day_source c ON c.day=dates.day AND c.source='cloud'
LEFT JOIN (SELECT day,jsonb_object_agg(metric,value) AS metrics FROM metric_days GROUP BY day) x ON x.day=dates.day
LEFT JOIN export_activity_day ON export_activity_day.day=dates.day LEFT JOIN checked_day ON checked_day.day=dates.day LEFT JOIN totals t ON t.day=dates.day;
CREATE TABLE IF NOT EXISTS summary_snapshot(metric text PRIMARY KEY, value jsonb NOT NULL, received timestamptz NOT NULL DEFAULT now());


CREATE TABLE IF NOT EXISTS original_fit(digest text PRIMARY KEY, content bytea NOT NULL);

-- The expected set must survive removal or replacement of a binary row.
CREATE TABLE IF NOT EXISTS original_inventory(
    kind text NOT NULL CHECK (kind IN ('fit','ecg')), digest text NOT NULL,
    PRIMARY KEY(kind,digest));
CREATE OR REPLACE FUNCTION remember_original() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO original_inventory(kind,digest) VALUES(TG_ARGV[0],NEW.digest) ON CONFLICT DO NOTHING;
    RETURN NEW;
END;
$$;
CREATE OR REPLACE TRIGGER remember_fit AFTER INSERT OR UPDATE OF digest ON original_fit
    FOR EACH ROW EXECUTE FUNCTION remember_original('fit');
CREATE OR REPLACE TRIGGER remember_ecg AFTER INSERT OR UPDATE OF digest ON ecg_original
    FOR EACH ROW EXECUTE FUNCTION remember_original('ecg');
INSERT INTO original_inventory SELECT 'fit',digest FROM original_fit ON CONFLICT DO NOTHING;
INSERT INTO original_inventory SELECT 'ecg',digest FROM ecg_original ON CONFLICT DO NOTHING;
-- Retain pre-migration counts as a lower bound even if a loss predates the inventory.
INSERT INTO archive_status(key,value)
    SELECT 'original_floor',coalesce((SELECT value FROM archive_status WHERE key='integrity'),'{}')
    ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS source_record(digest text PRIMARY KEY, family text NOT NULL, day date, document jsonb NOT NULL);
CREATE INDEX IF NOT EXISTS source_record_day ON source_record(family,day);

CREATE TABLE IF NOT EXISTS api_seen(metric text PRIMARY KEY);
CREATE TABLE IF NOT EXISTS api_file(digest text PRIMARY KEY REFERENCES original_fit);
CREATE TABLE IF NOT EXISTS api_workout_check(id text PRIMARY KEY);
CREATE TABLE IF NOT EXISTS api_personal_record(id text PRIMARY KEY, day date NOT NULL, document jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS api_ecg(id text PRIMARY KEY REFERENCES ecg_record);
CREATE TABLE IF NOT EXISTS api_snapshot(id text PRIMARY KEY, day date NOT NULL, document jsonb NOT NULL, epochs jsonb, fit_digest text REFERENCES original_fit);
-- Existing cloud observations are evidence even when a later request returns an empty body.
INSERT INTO api_seen SELECT DISTINCT metric FROM summary_value WHERE source='cloud' ON CONFLICT DO NOTHING;
INSERT INTO api_seen SELECT DISTINCT k FROM day_source CROSS JOIN LATERAL jsonb_object_keys(metrics) k WHERE source='cloud' ON CONFLICT DO NOTHING;
INSERT INTO api_seen SELECT 'private:workout_fit' WHERE EXISTS (SELECT 1 FROM cloud_original) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS api_field_check(metric text, day date, family text NOT NULL,
    reference jsonb NOT NULL, result text, requests text, candidates text, PRIMARY KEY(metric,day));

ALTER TABLE api_file ADD COLUMN IF NOT EXISTS summary_version integer NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS api_boundary_proof(metric text,day date,PRIMARY KEY(metric,day));

CREATE TABLE IF NOT EXISTS hydration_recheck(day date PRIMARY KEY);
CREATE TABLE IF NOT EXISTS api_total_check(metric text,day date,matched boolean NOT NULL,PRIMARY KEY(metric,day));

-- Only the collector publishes revisions. NULL records retract previously published days.
CREATE TABLE IF NOT EXISTS history_day(day date PRIMARY KEY, metrics jsonb, revision bigint NOT NULL);
CREATE INDEX IF NOT EXISTS history_revision ON history_day(revision);
CREATE TABLE IF NOT EXISTS history_head(singleton boolean PRIMARY KEY CHECK(singleton),
    generation uuid NOT NULL DEFAULT gen_random_uuid(), revision bigint NOT NULL DEFAULT 0);
INSERT INTO history_head(singleton) VALUES(true) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS sleep_window(day date PRIMARY KEY, started timestamptz NOT NULL, ended timestamptz NOT NULL, priority smallint NOT NULL);
CREATE TABLE IF NOT EXISTS completed_upload(digest text PRIMARY KEY);
CREATE TABLE IF NOT EXISTS volume_day(day date PRIMARY KEY, available bigint NOT NULL, lowest bigint NOT NULL, highest bigint NOT NULL);
CREATE TABLE IF NOT EXISTS storage_day(day date PRIMARY KEY, bytes bigint NOT NULL);
CREATE TABLE IF NOT EXISTS sync_issue(day date, family text, problem text NOT NULL,
    checked timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(day,family));
CREATE INDEX IF NOT EXISTS sample_recent ON sample(stamp DESC);
