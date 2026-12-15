# garmin-sync-hub

Garmin Connect automations in one self-hosted app, with one Garmin login:

- **Liftosaur → Garmin**: turns your Liftosaur workouts into Garmin strength activities, with exercises, sets, reps and weights mapped to Garmin's exercise catalog; when your watch recorded the session, the sets are written into that activity, which keeps its heart rate.
- **Zwift maps**: adds the Zwift map to the activity your watch recorded during a Zwift session, so you keep the watch's full data (heart rate, footpod, running dynamics, Training Effect) *and* get the map.
- **Dogs**: adds your dog to every activity whose name matches a rule (for example "Dog Walk"), for your whole history and for new activities.
- **Garmin backup**: a copy of your whole Garmin Connect account (every activity as its original FIT file, gear, account data, daily health data), updated automatically, downloadable as a zip and copied to Google Drive or elsewhere with rclone.

It runs as one Docker container with a web UI:

- **Overview**: one card per source (Garmin, Liftosaur, Zwift, Dogs, Backup) with its state, what is pending and a **Sync now** button, plus the latest activity. The Garmin card checks the connection every 30 minutes (or on **Check now**) and warns a week before the Garmin sign-in expires.
- **Activity**: everything sent to Garmin, from every source (dogs added and backup runs included), with tabs to filter by source or show only what needs your attention (failures, pairs waiting to be merged).
- **Liftosaur** and **Zwift**: one section per source, with its own pages.
- **Dogs**: your dogs and the rules that add them to activities.
- **Backup**: the Garmin account backup.
- **Settings**: one tab per source, plus Backup.

## Install (Docker compose)

```sh
mkdir -p garmin-sync-hub/data garmin-sync-hub/garmin-backup && cd garmin-sync-hub
curl -O https://raw.githubusercontent.com/Jeffs24/garmin-sync-hub/main/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/Jeffs24/garmin-sync-hub/main/.env.example
docker compose up -d
```

Open `http://SERVER:8127`. The setup page asks for:

1. **Garmin Connect** (required): email and password, plus the verification code if your account uses MFA. Only the tokens are stored, in `data/garminconnect/`.
2. **Liftosaur API key** (optional): only needed for the Liftosaur module. In Liftosaur: Settings → API Keys.
3. Your profile (weight, birth year, sex), used for calorie estimation in Liftosaur FIT files.

To update: `docker compose pull && docker compose up -d`. The image `:1` follows every 1.x release; pin an exact version (`:1.0.0`) to update only when you choose.

Set `HUB_PASSWORD` in `.env` to protect the web UI with a password if it can be reached from outside your network.

## How every source works

Each source page (Liftosaur, Zwift, Dogs, Backup) has the same layout: a top card with **Check now**, **Sync all (N)** and the **Auto-scan** and **Auto-sync** switches, then the history as cards with tabs (All, Not synced, Synced, Failed…). Options and **How it works** are in **Settings**, one tab per source. Backup has nothing to choose, so it has one button, **Back up now**, and lists its runs.

- **Auto-scan** (with its interval) finds what is new and adds it to the app: a new workout, pair or activity missing its dog shows up as a **Not synced** card. Nothing changes on Garmin. An automatic scan looks back to the last scan that worked, with 3 days of margin (a watch synced late, a Zwift copy that reaches Garmin after the session); the first one, and **Check now**, look through your whole history.
- **Auto-sync** sends what a scan finds (automatic or **Check now**) to Garmin, without a click. Off, it waits in **Not synced** for **Sync** on its card, or **Sync all**.
- Scan on and sync off: you see what is new and sync it yourself. Both on: everything happens on its own. Scan off: nothing runs in the background, **Check now** when you want. Both switches are on the source page and in Settings.

Every card has the same four buttons, greyed out with the reason when they do not apply: **Garmin** (open the activity), **Re-sync**, **Restore** and **FIT** (download the file).

## Liftosaur → Garmin

**Liftosaur → Workouts** lists your Liftosaur workouts. A scan reads Liftosaur again, and the page also reads it again after a few minutes, so a new workout shows up as not synced even with auto-sync off. **Settings → Liftosaur** has a **How it works** card that shows what is sent to Garmin, with your current settings. For a workout:

- **Garmin**: the Garmin activity of a synced workout.
- **Re-sync** (after an edit in Liftosaur): uploads the workout again. An uploaded activity is replaced; an updated watch activity gets its sets written again. On a workout not synced yet, the button is **Sync**.
- **Restore**: puts Garmin back as it was before the sync, and makes the workout not synced again. An activity uploaded by this app is deleted. A watch activity gets back the sets, name and description it had before its first sync (saved in `data/liftosaur_originals/`, for syncs made since 1.6). A watch activity is never deleted.
- **FIT**: the file this app makes from the workout.
- **Unsync**: forgets the sync without touching Garmin.

- **Mappings**: Liftosaur exercises are mapped to Garmin's exercise categories. Unmapped exercises show as "Unknown" on Garmin; map them from **Settings → Liftosaur → Edit mappings**, where each mapping shows the exact Garmin exercise (there is no generic one: sub-id 0 is the first exercise of the category).
- **Heart rate**: Liftosaur records none, so an uploaded workout has no heart rate and its calories are estimated at 90 bpm from your profile. With **Update existing activities**, the strength activity your watch recorded keeps its heart rate and gets your sets. **Heart Rate Data** in Settings draws the watch's all-day heart rate on each workout in Workouts; it is not added to the file sent to Garmin.
- **Update existing activities**: if your watch already recorded the strength session, the workout's exercises and sets are written into that activity instead of creating a new one.

Command line (inside the container: `docker compose exec garmin-sync-hub garmin-sync-hub <command>`): `sync`, `status`, `list`, `unmapped`, `map`, `unsync`, `init` (interactive setup), `serve` (web UI), `export-garmin-token`.

## Zwift maps

During a Zwift session, a footpod or sensors paired with the watch give the watch activity all the data but no map. Zwift sends its own activity to Garmin with the map but poor data.

For each pair of *watch activity without a map* + *Zwift activity with a map* that overlap in time:

1. Both original FIT files are downloaded and backed up in `data/zwift_backups/<id>/`.
2. The Zwift GPS position (and, optionally, altitude) is added to the watch FIT, point by point, by timestamp. Everything else in the watch file is kept byte for byte. The only other change is the file creation time, one second later, because Garmin refuses a file it has already seen, even after the activity was deleted. The device identity is untouched, so the activity still counts as a watch activity.
3. The merged file is read back and validated.
4. **Only when you ask** (Merge, Sync all, or with **Auto-sync** on), the merged file is imported first; the original watch activity and the Zwift copy are deleted only once the merged activity is on Garmin. The merged activity takes the Zwift activity's name (e.g. "Zwift Run: Seafoam Scamper in Watopia" instead of the watch's "Virtual Running"; turn off **Use the Zwift activity name** in **Settings → Zwift** to keep the watch name). Description, type and gear of the watch activity are restored. Activities merged before 1.6.2 kept the watch name: **Settings → Zwift → Rename merged activities** gives them their Zwift name, leaving alone any name you changed on Garmin.

Every Garmin step is checked against the activity list, since Garmin sometimes answers with an error (such as a 504) for a request that went through. If an earlier attempt left the watch activity deleted without a replacement, clicking **Merge** again imports it from the backups.

**Zwift** lists the pairs found, with a filter by status. Auto-scan looks for pairs (and fetches the Zwift files) at its interval; with **Auto-sync** on, what it finds is merged too. Actions update the card in place, and a pair being merged refreshes itself until it is done. On a pair, **Re-sync** is **Merge** and **FIT** downloads the merged file. **Simulate** builds the merged file without touching Garmin; **Map and charts**, in the pair's card, shows it as Garmin will get it: map, stats and charts. **Restore** undoes a merge from the backups: the original watch activity is re-imported first (name, description, type and gear restored), then the merged activity is deleted, and a Zwift copy removed by the merge is brought back. The restored pair stays out of automatic merges. A **How it works** card in **Settings → Zwift** shows what the merge takes from each activity, with your current settings.

### Zwift account and files

Connect your Zwift account in **Settings → Zwift**: the app then lists your Zwift activities through Zwift's unofficial Companion API at each scan, and downloads the FIT file of each one that overlaps a watch activity without a map (**Check now** goes through your whole history). Only the Zwift tokens are stored, in `data/zwift_tokens.json`.

Without a Zwift account, upload Zwift FIT files in **Settings → Zwift**: from zwift.com (activity → Download .fit) or from your Strava data export (`activities/` folder, `.fit.gz` accepted).

Offline merge of two files: `garmin-sync-hub zwift-merge-files watch.fit zwift.fit -o merged.fit`.

## Dogs

Garmin Connect lets you add your dogs to an activity. **Dogs** does it for you, by activity name:

1. On the **Dogs** page, click **Find my dogs**: it reads the dogs of your Garmin profile, with their names (add your dog in the Garmin Connect app first). If Garmin does not answer, it looks for their ids on your latest activities and in your backup instead; name those dogs in **Settings → Dogs**.
2. In **Settings → Dogs**, add a rule: activity name *is* (or *contains*, *starts with*) "Dog Walk" → your dog. Case is ignored.
3. Auto-scan checks your new activities at its interval, and **Check now** your whole history: an activity the rules give a dog to, without that dog, shows up as **Not synced**. The check says how many activities it looked at and lists similar names that match no rule ("Dog walk with Milo").
4. **Sync** on a card, or **Sync all**, adds the dogs; with **Auto-sync** on, it happens after each scan. Dogs already on an activity are kept, and nothing else in the activity changes. Each dog added, or failure, shows in **Activity**.
5. **Restore** removes the dogs the app added (dogs that were already there stay), and automatic runs then leave that activity alone; **Re-sync** adds them back. **FIT** downloads the activity's original file, from the backup when it has it.

This uses the same unofficial Garmin Connect API as the rest of the app: the profile's dogs (`gcx.garmin.com/family-api/profile-service/profile/pets`) and the activity's `hasDog` and `dogProfileIds`. Garmin's activity details only say `hasDog`, without the ids, which is why the dogs are read from the profile.

## Garmin backup

**Backup** saves your whole Garmin Connect account into the `garmin-backup/` folder (`/backup` in the container). Each run only adds what is new; the first one is long, because Garmin limits how fast data can be read, and an interrupted run resumes where it stopped. Turn on **Automatic backup** on the same page (once a day by default).

```
activities/<category>/<year>/<date>_<name>_<id>.fit   the original file, re-importable in Garmin Connect (Import Data)
activities/<category>/<year>/<date>_<name>_<id>.json  name, description, weather, time in HR zones, strength sets
activities/index.csv                                  one line per activity
gear/                     all gear, active and retired: details, totals, default activity types, activities used in
account/                  profile, statistics, devices and their settings, personal records, goals, zones,
                          FTP, lactate threshold, race predictions, fitness age, one-rep max, badges, plans…
workouts/  courses/       as FIT files (and GPX for courses)
health/<metric>/<year>/<date>.json   one file per metric and day: sleep, HRV, heart rate, stress, Body Battery,
                          steps, SpO2, respiration, training readiness, VO2 max, weight… (+ daily_summary.csv)
history/<name>/<year>.json           calendar, body composition, weigh-ins, blood pressure, scores, predictions
```

Health data covers the days since your first activity (or the date set in **Settings → Backup**, where it can also be turned off). The **Build zip** button makes one zip of everything to download.

The **Backup** page shows what the backup holds, per category (activities by category and year, health days per metric, history years, account files, gear, workouts and courses), and each run as a card with what it added: the new activities (each with **Garmin** and **FIT**), health days, history files, gear, workouts and courses.

**Google Drive, OneDrive, Dropbox, a NAS…**: after each backup, new files can be copied with [rclone](https://rclone.org) (included in the image). Set up the connection once:

```sh
docker compose exec garmin-sync-hub rclone config --config /data/rclone.conf
```

For Google Drive, choose `drive`, then the full access scope (`drive`, not `drive.file`, which only sees folders rclone created and would make a second folder next to yours), answer `n` to "auto config" and follow the link it gives. Then enter the destination (for example `gdrive:Garmin`) in **Settings → Backup** and click **Test**. Nothing is ever deleted at the destination. To keep the backup on another disk instead, change `./garmin-backup` in `docker-compose.yml`.

## Configuration (`.env`)

Garmin, Liftosaur and Zwift are set up in the web UI (**Settings**), sign-ins included: only tokens are stored, never a password. The `.env` file holds what the UI cannot:

| Variable | Default | Purpose |
|---|---|---|
| `HUB_PASSWORD` | *(empty)* | password for the web UI |
| `LIFTOSAUR_API_KEY` | *(empty)* | Liftosaur API key, if you prefer it here than in Settings → Liftosaur |
| `TZ` | `UTC` | time zone of the container (log times) |

**Upgrading from 1.1 or older**: the `ZWIFT_*` settings (merge mode, scan, thresholds) are imported once into `data/zwift_settings.json` if you never saved the Zwift settings, then ignored. `GARMIN_EMAIL` / `GARMIN_PASSWORD` and `ZWIFT_EMAIL` / `ZWIFT_PASSWORD` are ignored: connect in Settings if you are not connected yet. A Garmin password saved by older versions in `data/liftosaur.json` is removed. The startup log lists every variable you can delete from `.env`.

## Data

Everything lives in the `data/` volume (`DATA_DIR`):

| Path | Content |
|---|---|
| `garminconnect/garmin_tokens.json` | Garmin tokens |
| `liftosaur.json` | Liftosaur settings (API key, profile, timing, auto-sync) |
| `zwift_settings.json` | Zwift settings saved from the web UI |
| `liftosaur.db` | synced workouts, sync log, custom mappings |
| `zwift.db` | Zwift pairs and their status |
| `zwift_tokens.json` | Zwift tokens |
| `zwift_backups/` | original and merged FIT files |
| `backup_settings.json`, `backup_state.json` | Garmin backup settings and last run |
| `rclone.conf` | rclone connections (Google Drive…) |
| `backup_exports/` | the latest backup zip |
| `dogs.json` | your dogs, rules and the activities they were added to |

The Garmin backup itself is in its own volume, `garmin-backup/` (`BACKUP_DIR`).

## Good to know

- **Automatic retries**: with auto-sync on, a failed workout (Liftosaur), merge (Zwift, with auto-merge), dog (Dogs) or backup is tried again after 30 minutes, then 2 hours, then 8 hours. After that it waits for a click; **Sync now** always tries at once. The Activity page shows when the next try is due.
- **Health check**: `GET /healthz` answers without sign-in (`{"status": "ok", "version": ..., "garmin": ...}`) and is used by the Docker `HEALTHCHECK`. A Garmin problem is reported there but does not mark the container unhealthy.

- The tool uses the unofficial Garmin Connect API (through [python-garminconnect](https://github.com/cyberjunky/python-garminconnect)) and the unofficial Zwift Companion API. Both can change without notice.
- A merged Zwift activity gets a new Garmin ID: links to the old one stop working.

## Development

```sh
pip install -e .[dev]
pytest
```

## Credits

garmin-sync-hub reuses code from these projects:

| Project | Author | License | What comes from it |
|---|---|---|---|
| [drkostas/hevy2garmin](https://github.com/drkostas/hevy2garmin) | Konstantinos Georgiou | MIT | the original Garmin sync pipeline: strength FIT generation, exercise mapping to Garmin's catalog, heart rate merge, calorie estimation, web UI and CLI |
| [Zettt/liftosaur2garmin](https://github.com/Zettt/liftosaur2garmin) | Andreas Zeitler | MIT | the port of hevy2garmin to Liftosaur: Liftosaur API client, Liftosaur exercise names, workout normalization |

Libraries and services used as is:

- [python-garminconnect](https://github.com/cyberjunky/python-garminconnect) (MIT): Garmin Connect login and API calls.
- [FastAPI](https://fastapi.tiangolo.com), [Jinja2](https://jinja.palletsprojects.com), [htmx](https://htmx.org) and [Leaflet](https://leafletjs.com) for the web UI; map tiles © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors.
- The Liftosaur REST API ([liftosaur.com/doc/api](https://www.liftosaur.com/doc/api)).

garmin-sync-hub is released under the MIT license (see [LICENSE](LICENSE)).
