# Meal log server

Self-hosted, stdlib-only Python app. Keeps your Paprika meal history in SQLite, pulls new meals nightly
(23:37 America/New_York) plus on demand, shows a LAN-only dashboard, and serves each day's journal entry as
JSON for an iPhone Shortcut to save into Day One.

## Setup
1. **Tailscale** on the server and your iPhone (same tailnet). Note the server's MagicDNS name or 100.x address.
   Don't expose port 8080 to the internet; Tailscale only.
2. **Env file**: `cp .env.example .env`, then set `API_TOKEN` (`openssl rand -hex 24`), `PAPRIKA_EMAIL`,
   `PAPRIKA_PASSWORD`, `TZ`. `.env` is git-ignored; credentials go only to paprikaapp.com.
3. **Seed file** (first start only): put `meals_enriched.json` in `./seed/`. The lookup CSV, `overrides.tsv` and
   `nolink.txt` are optional; without them entries start unlinked and each sync back-fills recipe links by dish name.
   `mkdir -p data && chown 65534 data`.
4. `docker compose up -d --build`, then open `http://<server>:8080/`, paste the token, press **Sync now**.
   Check `docker compose logs` for the seed summary and any `sync FAILED` lines.

## First live check (run once, on your own machine)
```
cp .env.example .env            # set API_TOKEN, PAPRIKA_EMAIL, PAPRIKA_PASSWORD
mkdir -p data seed && cp meals_enriched_paprika.json seed/meals_enriched.json
docker compose up -d --build
curl -s -X POST -H "Authorization: Bearer <API_TOKEN>" localhost:8080/api/sync
docker compose exec meal-log python -c "import sqlite3;c=sqlite3.connect('/data/meals.db');print(c.execute('select raw_type,slot,count(*) from meals where raw_type is not null group by 1,2').fetchall())"
```
Expect `{"ok": true, "auth": "v1 basic" (or "v1 token"/"v2 token"), ...}` with `dates` and `rows_inserted` above zero. The last command shows which numbers
Paprika uses for each slot (0-3 are assumed Breakfast, Lunch, Dinner, Snack). If `ok` is false, the `errors`
say what broke and contain no credentials; send them over. `docker compose logs` shows the same.

## iPhone Shortcut
1. **Get Contents of URL**: `http://<server>:8080/api/day/` + Formatted Date (Current Date, ISO 8601, date only);
   Method GET; Header `Authorization` = `Bearer <API_TOKEN>`. (Without a date it defaults to today.)
2. **Get Dictionary Value** for `text` from the result (add another for `tags` if wanted).
3. **Day One → New Entry**: Journal = **Cooking Journal**, Text = the value from step 2, Tags = the `tags` value (add a Get Dictionary Value for it). Optionally set the date from `creationDate` (6:30 PM Eastern).

Days with no meals return 404 `{"error": ...}`; wrap steps 2-3 in an **If** on the `error` key being absent.
Run it from a Personal Automation at a time after 23:37, or manually.

## Day One entry format
Matched to a real entry (Sat Jun 18, 2022): title `Meals, Sat Jun 18, 2022`; bold slot headers followed by a blank line; bullets linked to `paprika3://recipes/<uid>` when the recipe is known, plain otherwise; tags are the lowercase slot names, proteins, themes and cuisines of the day plus `paprika`; created at 6:30 PM Eastern. Dishes, drinks and notes are all included.

## API
`GET /api/day[/YYYY-MM-DD]`, `GET /api/stats`, `POST /api/sync` need `Authorization: Bearer <API_TOKEN>`; `GET /` doesn't
(the page holds no data; it asks for the token and stores it in your browser). Sync returns 200 on success, 502 with
`errors` on failure, 409 if one is already running.

## Only pulling what changed
Paprika's status call returns a change counter for each collection. Before a meals sync the app reads it and skips
the download when the meals counter has not moved since the last good sync; the backup does the same per collection
and for the recipe list. A full re-check always happens at least once a week, after any failed run, and when you
force it: `POST /api/sync?force=1` or `POST /api/backup?force=1`. If the status call fails, it just pulls everything
and says so in `warnings`. (The counters are inferred to be change counters from their size; the weekly re-check is
the safety net if that is ever wrong.)

## Backup of your Paprika data
If Paprika's servers ever disappeared, this keeps a full copy you own. Every night at 03:17 Eastern (and when you
press **Back up now** on the page, or `POST /api/backup`) it saves, one request at a time and paced: every recipe
as JSON plus its photo; your categories, groceries, grocery lists, pantry, bookmarks, menus, menu items, meals and
sync status; and a copy of this app's own meal-log database.

Each complete run in which something changed becomes a **restore point** (`backups/<time>/manifest.json`); files
are stored once and shared between points (`objects/`), so 30 points cost little more than one. `BACKUP_KEEP`
(default 30, 0 = keep all) trims the oldest. A failed or partial run keeps what it downloaded but makes no point.
Only recipes whose hash changed are downloaded again (nothing is requested when Paprika's counters have not
moved), so after the first run (about an hour for a large library, safe to interrupt) each night is one list
request plus whatever you edited. The working copy never forgets a recipe: one removed from Paprika stays here
(flagged `removed_from_paprika`) and an empty or short answer from Paprika is refused rather than trusted.
A backup made by the first version of this app is converted automatically (files are moved, not deleted).

### Restoring (the Backups section of the page)
Every restore point has buttons:
- **Paprika file**: downloads a `.paprikarecipes` file; in the Paprika app use File > Import. Recipes only.
- **Everything (zip)**: recipes, photos, meal plans, groceries, pantry and lists as plain JSON, plus the meal-log
  database. Readable without this app; the way to re-create anything the import file cannot hold.
- **Restore meal log**: puts the meal history in this app back to that point. The current history is first saved to
  `pre-restore/` (last 5 kept). This never writes to Paprika.
- **Check**: re-reads every stored file and verifies its checksum. **Delete**: removes that point (files used by
  other points stay; the page shows how much space it frees). The same actions exist as API calls:
  `GET /api/backups/<id>/export?format=paprika|zip`, `GET .../verify`, `POST .../restore-db`, `DELETE /api/backups/<id>`.

Command line equivalents (on the NAS, from the app folder):
```
docker compose exec meal-log python -m app.backup list
docker compose exec meal-log python -m app.backup verify [id]
docker compose exec meal-log python -m app.backup export-zip /backup/export.zip [id]
docker compose exec meal-log python -m app.backup export-paprika /backup/all.paprikarecipes [id]
```
Set `BACKUP_DIR` to a folder on a different dataset from the app (the compose file uses `./backup`) and snapshot
or replicate that dataset elsewhere; a backup on the same disk only protects you from Paprika, not from the NAS.
Turn it off with `BACKUP_ENABLED=0`.

## Behaviour notes
- Pull replaces rows for each date it returns (dates with at least one non-deleted meal); other dates are kept. An
  empty/unusable pull changes nothing. Replaced rows inherit protein/cuisine/tags/kind from earlier rows with the same dish name.
- Slots in the history (Brunch/party, Snacks/dessert, Other) are kept as labels. Paprika-side moves to Dinner are not
  reflected in the seed file; a sync replaces only the dates Paprika returns (about two months).
- Link priority at seed time (only if the optional files are present): `overrides.tsv` > `nolink.txt` > lookup CSV.
- Tests: `python3 -m unittest discover -s tests` (no network).

## Verified / not verified
**Verified (Python tests + a local smoke run):** text builder, slot mapping, per-date upsert, seed joins, endpoints and
auth, gzip/plain/`{"result":[...]}` handling against a *local fake* Paprika server, sequential calls, no credential in
error output, schedule math, dashboard has no external URLs.

**Not verified:**
- **Backup against the live Paprika API.** The recipe list and recipe endpoints, the photo field names and the
  `.paprikarecipes` import format are taken from other projects' descriptions and tested only against a fake
  server. Run one backup, then `verify`, and try importing a small `.paprikarecipes` into the Paprika app before
  trusting it for a real restore.
- **The Docker image was never built** and compose was never run (no Docker here).
- **The live Paprika API was never called.** No credentials existed in this session, so the login/meals response shapes,
  the type mapping 0-3, and the date format are still unconfirmed assumptions. First real `POST /api/sync` is the test.
- The only live check was the Paprika MCP calendar (24-29 Nov 2026): Wed 25th two Dinners (Lemony Whipped Feta with
  Charred Scallions; Curry-Cashew Deviled Eggs), Sat 28th one Dinner (Kale-Romaine Caesar Salad). This couldn't be
  compared with a pull, and the MCP shows only dinners/recipes, so it says nothing about Breakfast/Lunch/Snack types.
- The seed loader was run against the real `meals_enriched.json` (2,862 rows, none skipped). The lookup CSV, overrides,
  nolink and `make_dayone.py` do not exist for you, so the Day One text (date format in the title, tags, entry time)
  is my guess from your description.
- Meal type numbers (0-3) are unconfirmed by Kappari and pyprika; unknown types stop the sync loudly and the raw number is stored.
- Day One's New Entry action, Tailscale, and the 23:37 job firing in a real container were not exercised.
- **Restore points (new):** creating, listing, sharing files between points, retention, delete with cleanup,
  checksum verification, both exports, meal-log database restore with safety copy, and migration from the first
  layout are covered by tests against a fake Paprika server. The Backups section of the page was written but only
  its JavaScript-free server side is tested; click through it once (Back up now, Check, download, Delete).
- **Restoring into Paprika itself is not automatic.** The `.paprikarecipes` import file is built from the documented
  community format and has not been imported into the real app; meal plans, groceries and pantry have no import path
  and exist only in the zip. Nothing in this app writes to Paprika's servers.

## Garden
The dashboard's **Garden** tab holds the yard's pots and planting log, a planting calendar, the 7-day forecast
(Open-Meteo) with frost and heat warnings, a harvest log, recipes for what's ripe (from the nightly backup, so run
one first; dishes with mammal meat other than bacon are left out), and Paprika pantry updates with a preview.
Garden data lives in `meals.db`, so backups and **Restore meal log** include it.
Optional `.env` settings: `NTFY_URL` (phone pings at 7:00, frost check at 15:00), `GARDEN_LAT`/`GARDEN_LON`,
`GARDEN_LAST_FROST`/`GARDEN_FIRST_FROST`. Pots and crops are defined in `app/garden.py`.
Not yet checked against the live services: the pantry read/write and the forecast.
