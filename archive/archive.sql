CREATE TABLE IF NOT EXISTS day_source(day date, source text, metrics jsonb NOT NULL, PRIMARY KEY(day,source));
CREATE TABLE IF NOT EXISTS workout(id bigserial PRIMARY KEY, garmin_id text UNIQUE, started timestamptz NOT NULL,
    day date NOT NULL, sport text NOT NULL, sport_group text NOT NULL, seconds float8, meters float8, priority smallint NOT NULL);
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
CREATE OR REPLACE VIEW ha_daily AS
WITH dates AS (SELECT day FROM day_source UNION SELECT day FROM workout UNION SELECT day FROM checked_day),
sport_totals AS (
    SELECT day,coalesce(sport_group,'all') AS sport,count(*) AS n,sum(seconds)/60 AS minutes,sum(meters)/1000 AS km
    FROM workout GROUP BY GROUPING SETS ((day,sport_group),(day))
), totals AS (
    SELECT day,jsonb_object_agg(metric,val) FILTER (WHERE val IS NOT NULL) AS metrics FROM sport_totals
    CROSS JOIN LATERAL (VALUES ('workouts_'||sport,n::float8),('workout_minutes_'||sport,minutes),('workout_km_'||sport,km)) AS t(metric,val)
    GROUP BY day
), zero_totals AS (
    SELECT jsonb_object_agg(prefix||sport,0) AS metrics FROM
    unnest(ARRAY['all','running','cycling','walking','swimming','strength','other']) sport,
    unnest(ARRAY['workouts_','workout_minutes_','workout_km_']) prefix
)
SELECT dates.day,coalesce(e.metrics,'{}') || coalesce(c.metrics,'{}') ||
    CASE WHEN checked_day.day IS NOT NULL THEN zero_totals.metrics ELSE '{}' END || coalesce(t.metrics,'{}') AS metrics
FROM dates CROSS JOIN zero_totals LEFT JOIN day_source e ON e.day=dates.day AND e.source='export'
LEFT JOIN day_source c ON c.day=dates.day AND c.source='cloud'
LEFT JOIN checked_day ON checked_day.day=dates.day LEFT JOIN totals t ON t.day=dates.day;
