# Garmin Archiv

Open your Home Assistant profile or user settings and copy your user ID into the app's `owner_user_id` option. Start the app and open its web interface. Under **Einrichtung**, sign in to Garmin. Refresh the status to enter a requested MFA code. The app persists the Garmin session in its private data directory.

To import an account export, upload it under **Einrichtung → Historischer Import** or place the ZIP named `garmin.zip` in this app's configuration directory under `/app_configs/<app-slug>/`. The app reads it in place. Start with `export_mode: pilot`; the pilot selects the earliest and latest dated months and the longest FIT workout day with GPS. Review the coverage and disk usage before changing the option to `full`. A full import checks cloud dates back to the earliest export date, or the `cloud_start` date if specified. Only summaries are exposed through the native integration. Users with access to Home Assistant states or its backups can read them.

Selecting a ZIP checks space before transfer. Large or nested exports can take more space than the initial estimate. The app checks the contents before replacing the selected export and keeps space for updates.

See the [installation and recovery guide](https://github.com/dadonc/garmin-archive-ha#readme).
