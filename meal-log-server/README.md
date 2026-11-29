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
If Paprika's servers ever disappeared, this keeps a full copy you own. Every night at 03:17 Eastern (and on
`POST /api/backup`) it saves, one request at a time and paced:
- every recipe as its own JSON file, plus its photo (`recipes/`, `photos/`)
- your categories, groceries, pantry, bookmarks, menus, menu items, meals and sync status (`collections/`),
  with dated copies kept whenever one changes (`snapshots/`, last 60)

Only recipes whose hash changed are downloaded again (and nothing is requested at all when Paprika's counters have
not moved), so after the first run (about an hour for a large library,
safe to interrupt) each night is one list request plus whatever you edited. Nothing is ever deleted from the
backup: a recipe removed from Paprika stays here, flagged `removed_from_paprika`, and an empty or short answer
from Paprika is refused rather than trusted. `GET /api/backup/status` shows progress and counts.

Commands (on the NAS, from the app folder):
```
docker compose exec meal-log python -m app.backup verify                                 # check every file
docker compose exec meal-log python -m app.backup export-zip /backup/export.zip           # plain JSON + photos
docker compose exec meal-log python -m app.backup export-paprika /backup/all.paprikarecipes  # for the Paprika app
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
