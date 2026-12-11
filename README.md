# Garmin Archiv for Home Assistant

One Garmin Connect collector feeds a PostgreSQL archive, a private Grafana sidebar app and native Home Assistant sensors. The HA integration imports completed daily summaries into Recorder. The German dashboard covers steps, sleep, heart rate, stress and training by sport. Grafana also offers individual workouts, offline route tracks, laps, and timestamped wellness samples where available.

## Install

1. On ARM64 HAOS, add this [app repository](https://github.com/dadonc/garmin-archive-ha) under **Settings → Apps → Install app → Repositories**. Install **Garmin Archiv**, enter your HA user ID in its configuration, and start it. Open the app and enable its sidebar entry. The app allows only this HA identity through Supervisor ingress. The HA host and administrators with operating-system access are trusted.
2. In **Settings → Marketplace → Add from link**, enter the same repository URL and install the Garmin Archiv integration. Restart HA Core during a suitable maintenance window. Under **Devices & services**, confirm the discovered archive. For manual setup, use the app hostname shown on its Info page and the read-only summary key under **Einrichtung** in Grafana. The integration uses that hostname on internal port 8098.
3. Create a dashboard in HA's dashboard editor. Paste [the native dashboard](https://github.com/dadonc/garmin-archive-ha/blob/main/dashboards/garmin.yaml) into its raw editor and reopen it. The entities also work on other dashboards and in automations. HA users who can read ordinary states or statistics can read the published health and workout summaries.
4. Sign in to Garmin on the owner's **Einrichtung** page. Refresh its status for MFA if prompted. For old data, request an export at [Garmin Account Data Management](https://www.garmin.com/account/datamanagement/). Keep the original ZIP privately. Put a copy called `garmin.zip` in the app configuration directory under `/addon_configs/<app-slug>/`. The app sees this directory at `/config`. No Garmin credentials or exports belong in the repository.

## Pilot and import

Start with `export_mode: pilot`. The pilot covers dates in the earliest and most recent months of summaries plus the longest workout day. A FIT-only export without dated summaries needs full-mode import on a suitably sized disk. **Datenabdeckung** shows coverage and progress. Compare a recent day, an older day, an overnight sleep and a workout with Garmin Connect. Body Battery reflects the latest available synced sample. Recent live readings can change after the watch uploads.

Before selecting `full`, measure the change in app disk use, HA history, peak temporary space for nested archives and automatic backup size. Budget for local retention, one year of growth and a 25% free-space reserve. The full import writes per-file checkpoints, then fills cloud dates at a paced rate. `cloud_start` overrides the starting date. Historical detail varies by Garmin device, export format, and the cloud's archive availability. Unknown fields and intervals stay empty. A missing detailed stream can coexist with a complete daily total. Unplugging a data disk while the database is running can cause corruption.

## Backup and recovery

The local PostgreSQL 15 cluster, Grafana state, credentials and Garmin session are in app data. HAOS takes a cold app backup. Include the app in HA backups. Anyone with access to an unencrypted backup can recover these data. Keep the original ZIP separately. Restore the matching app backup on an isolated HA installation before relying on recovery.

For an external PostgreSQL archive, configure `postgres_host`, `postgres_database`, `postgres_password` and `reader_password`. Use a dedicated TLS-enabled database owned by the login role `garmin_writer`, plus a login role named `garmin_reader` with its own password. Restore the local archive into it before switching hosts. From a database administration session, use `pg_dump -Fc --dbname=garmin --file=garmin.dump` and test `pg_restore --exit-on-error --dbname=garmin_restore_check garmin.dump` against a newly created database. External database contents require their own backup independent of the HA app. Verify date ranges and workout and sample counts before retiring the old copy.

## Updates

The HAOS app uses a versioned ARM64 image. The Marketplace integration has its own version. Releases pin [Garmin Grafana](https://github.com/arpanghosh8453/garmin-grafana) source and dependencies. Keep their notices with distributed images. Update the manifest, app configuration, image label and changelog together. Push a release tag after verification. The release workflow checks the synthetic ZIP, FIT route, all six Grafana dashboards, owner-only access, actual HA sensors and Recorder totals, replay, and database restore before publishing the tested image. Publish the matching GitHub release for Marketplace. Until the first successful image publication the app cannot be installed. If an update fails after a database change, restore the matching app and database backup.

The German Grafana dashboards are provisioned with stable UIDs. Save an editable personal copy with its own UID to keep custom edits across releases. To run the pilot tests locally, build `docker build -t garmin-archive:pilot archive` and run `bash tests/verify.sh` from the standalone package root.
