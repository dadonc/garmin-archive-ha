# 0.8.1

- Shorten German labels, setup instructions and sync alerts. Sort the metric selector by display name.
- Fit the import form to phone screens and keep the storage estimate visible before upload.
- Use shorter Grafana headings and show running pace in min/km.
- Attach the measurement date to daily activity and goal sensors so dashboards can distinguish older readings after midnight.

Update the app and integration, then refresh the native dashboard YAML.

# 0.8.0

- Separate delayed watch uploads, missing measurements, delayed daily summaries and older retries. Explain when the upload time is unavailable.
- Show the latest 12 changes to completed daily statistics in the personal archive view, with previous and corrected readings and detection times.
- Report the last successful statistics check and import. Notify after three consecutive failures and clear the warning on recovery.
- Estimate ZIP space before uploading. Check nested files, the database allowance, the storage reserve and the update buffer before replacing an upload.

Install the app, update the integration and refresh the native dashboard YAML to see the new cards.

# 0.7.1

- App only. Run the initial device timestamp check once after an upgrade and keep the regular 25-minute schedule for today's data. The 0.7.0 Home Assistant integration and dashboard are unchanged.

# 0.7.0

- Show device uploads, Garmin sync timestamps, individual measurement times and successful downloads separately when available.
- Explain missing measurements by date over the last 56 completed days, including the last successful request and outstanding retries.
- Estimate time to the storage reserve and plan for temporary update space using observed free space on the whole data volume.
- Add a German weekly view with personal trends, step-goal consistency, bedroom conditions and coverage.

# 0.6.0

- Track expected FIT and ECG originals independently of stored payloads. Flag missing files and checksum errors separately.
- Separate local app failures, collector delays, Connect issues, missing summaries and watch inactivity. Show free space above the reserve and warn when space runs low.
- Compare recovery after meeting or missing the previous day's personal step goal. Add cumulative daily steps and distance alongside recorded workout milestones.

# 0.5.0

- Notify locally when watch data goes stale. Show personal baselines, sleep by weekday and after training, temperature bands, record days and distance milestones.
- Audit SHA-256 checksums of retained FIT and ECG originals weekly and after imports. Report counts and mismatches without exposing files.

# 0.4.1

- Check selected Recorder history at startup and daily, repair missing points and totals, and guard against partial archive restores. Add a manual statistics rebuild.
- Preserve bedroom aggregates per sensor and distinguish hidden, unseen and missing measurements.
- Show due daily and detail requests, historical checks, source failures and retries separately.

# 0.4.0

- Repair compressed monitoring timestamps once from retained FIT files. Keep originals and higher-priority readings.
- Reconcile withdrawn dates and individual values in Recorder. Transfer changed days independently of live sensor updates.
- Queue original workouts, revisit delayed uploads, report partial failures and track disk headroom.
- Choose which summaries to publish. Explore six dashboard views with dated measurements, personal comparisons and matched sleep windows.

Back up the app and Home Assistant together. Update the app first, then the integration and dashboard. Allow time for the first FIT replay.

# 0.3.6

Calculate awake and asleep stress summaries from signed wellness FIT samples and dated sleep windows. Check daily totals and each field against exported summaries before automatic publication. Datenabdeckung shows the comparison counts and method used each day.

# 0.3.5

Select additional reference dates with complete intensity windows. When a daily input is missing, verify a uniquely recoverable minute count from Garmin’s weekly mean separately.

# 0.3.4

Compare fitness-age totals with complete, dated Connect intensity records and unambiguous weekly averages. Show separately when these totals can be calculated automatically.

# 0.3.3

Read sleep assessments and dated resting heart rate and VO₂ max from Connect wellness FIT files. Correct the two hydration goals, preserve nightly decimal readings and verify Body Battery boundary samples against source timestamps. Repeat dated comparisons after upgrading.

# 0.3.2

Compare eligible readings on dated export or FIT records with paced Garmin Connect reads, including sparse training observations. Datenabdeckung shows the result for each reference date. Read the daily and sleep service response formats and preserve the original source observations.

# 0.3.1

Read dated biometric thresholds and metric profile settings. Correct previously misclassified cross-country skiing power zones using the archived source sport. Preserve genuine default zones and personal-record metadata. Datenabdeckung identifies individual hydration log entries that require an export and tracks original workout routes, laps, running dynamics and swim lengths individually.

# 0.3.0

Collect daily Garmin wellness FITs, ECGs, Health Snapshots, Health Status, zones, personal records, biometric settings, weekly running tolerance and the recorded HRV baseline. Detailed recordings stay private. Datenabdeckung identifies individual fields actually received through the API and shows where an export is still needed.

# 0.2.6

Use the numeric value of each workout timestamp in Grafana data links, independently of the table’s display units.

# 0.2.5

Open Grafana workout details at the recorded start and end times. The activity table now preserves the exact time range in its links.

# 0.2.4

Recover sleep duration when Garmin omits REM and the recorded stages, awake time and unmeasurable time account for the entire sleep window. Existing archives update directly from stored nights and keep their FIT import checkpoints.

# 0.2.3

Read Garmin’s GMT date format in account personal records and retry previously unreadable members when a new importer revisits the export.

# 0.2.2

Enable large request streaming in the HAOS Supervisor manifest. Add private Garmin Connect personal records to the activity archive.

# 0.2.1

Accept streamed ZIP uploads through Home Assistant ingress. The native integration from 0.2.0 is compatible.

# 0.2.0

Adds observed watch summaries, historical field coverage, Garmin FIT profile decoding, private ECG and pool-length views. Existing entity IDs and Garmin sessions are retained.

# 0.1.1

Pass the import settings to the unprivileged collector at startup. HAOS can keep its options file private to root. Verify the internal summary endpoint before advertising it to Home Assistant. The existing PostgreSQL archive, checkpoints and integration entries are compatible.

# 0.1.0

Initial ARM64 pilot with native daily summaries, historical statistics, FIT import, a private Grafana dashboard and an optional external PostgreSQL archive.
