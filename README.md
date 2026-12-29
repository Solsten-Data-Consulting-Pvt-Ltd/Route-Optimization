# Route Optimization

A single FastAPI service running on Cloud Run. It takes delivery consignments,
finds out where they actually are on the map, and then works out the best order
for a driver to deliver them.

It replaces the two older Cloud Functions (`save_consignments` and
`run_sorting`) with one service and two HTTP endpoints.

---

## What it does, in plain words

There are **two jobs**. They run separately, and the order matters.

### Job 1 — Save (`POST /save-consignments`)

**Question it answers: "where is this parcel going?"**

You give it a list of consignment IDs. For each one it:

1. Reads the consignment document from Firestore (`consignments`) to get the
   receiver name and address.
2. Cleans the address into one single line and uses it as the search string
   (the receiver name is not added; it is a person's name).
3. Looks that address up in the **geocode cache** (Firestore `geocode_cache`).
   If the same (or a very similar) address was geocoded before *and* an ops
   person marked it `verified`, it reuses that answer and skips the API call.
   Before and after this step it checks the **DRS address memo** — pins
   already resolved for the same receiver/place earlier in this DRS (see
   [DRS address memo](#drs-address-memo)).
4. On a miss everywhere, calls the **Google Places API** to get latitude, longitude,
   pincode, locality, area and so on. The new result is written back into the
   cache as `verified: false`, so it is stored but not yet trusted for reuse.
5. Turns the coordinates into geohashes at three precisions — exact (8),
   building (6) and locality (5). The locality geohash is what later groups
   nearby parcels into clusters.
6. Writes the row into BigQuery (`consignments_routing`) with a `MERGE`:
   - **New consignment** → a new row is inserted, with a generated `sorting_id`
     and `geohash_group_id = 'UNASSIGNED'`.
   - **Existing consignment** → only the address and geocode columns are
     updated. The sequence and group columns are deliberately **not** touched,
     so re-saving a parcel does not wipe out a route that was already built.
7. Copies the resulting rows back into Firestore (`consignments_routing`) so the
   app can read them.

At this point every parcel has a location, but **no delivery order yet**. The
`starting_*` columns are filled with placeholders (`PENDING_OPTIMIZATION`, 0, 0)
because the driver's start point often does not exist yet when saving happens.

If a consignment has no usable address, or Google cannot resolve it, the row is
still written with `geocode_status = 'failed'` and the reason in
`geocode_error`, and the consignment is listed in the response `failures`.

### Job 2 — Sort (`POST /run-sorting`)

**Question it answers: "in what order should the driver deliver them?"**

You give it one DRS number. For that DRS it:

1. Reads the driver's starting point (hub/depot) from Firestore
   `drs_starting_point`. If it is missing, the first stop is used as the hub and
   a warning is logged.
2. Reads **every active parcel** for that DRS from BigQuery. This query joins
   two tables:
   - `consignments_routing` — our table: coordinates, geohashes, current
     sequence numbers.
   - `consignments_structured` — the delivery-status export: `status` and
     `statusCode`.
3. Splits the parcels into two piles using that status:
   - **Already delivered** (`statusCode = 'DE'`) → these are *frozen*. They keep
     the sequence number they already have, and that number is marked as taken.
   - **Still pending** → these go into the optimizer.
4. Solves the order with **OR-Tools**, as an open-path TSP: start at the hub,
   visit every pending stop once, and do not come back. Distance is
   straight-line (haversine), not road distance. The solver is time-capped at
   1 second (≤10 stops), 3 seconds (≤50) or 5 seconds (more).
5. Drops the solved stops into the sequence numbers that are still free, in
   order.
6. For each stop it also writes:
   - `geohash_group_id` = `<drsNo>_<locality geohash>` — the cluster the stop
     belongs to.
   - `planned_sequence_order` — position in the whole route.
   - `planned_inside_cluster_sequence` — position inside its own cluster.
   - `actual_*` copies of both. These start identical to the plan and are meant
     to drift later as the driver actually works (e.g. skips a stop).
7. Writes all of that back to BigQuery, then syncs the updated rows to Firestore
   `consignments_routing`.

#### Why the delivery status matters — an example

A DRS has 10 stops. The driver has finished stops 1, 2 and 3. Two new parcels
now arrive, so sorting is run again.

- **Without** the status join, the optimizer would renumber all 10 stops from 1.
  Parcels the driver already delivered would move around and the route on his
  phone would stop matching reality.
- **With** it, stops 1–3 are recognised as delivered, their numbers are locked,
  and only the remaining parcels are re-optimized into the free slots 4–10.

That is the only reason `consignments_structured` is read. Note it is an
**inner join**: a parcel present in `consignments_routing` but missing from
`consignments_structured` is silently skipped and never sorted.

#### Building-name retry (with `geocodeResolutionV2`)

When Places answers only an area or a road (all result types are area-level:
locality, sublocality, neighborhood, postal_code, route, ...) and the OCR
components carry a building name (`premise` / `sub_premise`, flat and door
numbers stripped), one more Places search is made with
`"<building>, <locality>, <PIN>"`. A candidate is taken only if it is a
building/business, its name is clearly the same (spelling-tolerant similarity
>= 75, ignoring "the", "of", "apartments", spacing), it is in the same PIN code
and within 3 km of the first answer. Otherwise the first answer is kept. The
source stays `places_retry` ("from Google"); no new status or badge.

Why: SMG9041167 (dev, 19 Nov) - handwritten "Mana Karmel" read as "Manu
Kurmel"; Places returned "Carmelaram, Hadosiddapura" ~700 m away as CONFIDENT.

#### Nearby verified pins for an exact address

For an exact building-level address or a saved spelling, preview and save
can reuse a verified pin when all matching pins are within 2 metres of one
another. Conflicting gates, units or building numbers still require review.
The lookup prefers the canonical spelling, then the lowest document ID.
It leaves the saved coordinates intact. Fuzzy and name matches do not use
this tolerance.

#### Block, main and cross numbers must agree

Text similarity ignores which number belongs to what ("10th Main 7th Cross"
and "7th Main 10th Cross" score 100), so every path that reuses or groups a pin
also compares the numbered parts of the two labels
(`address_match.py::conflicting_numbers`): block, main, cross, stage, phase,
sector and lettered block.

- Both name a part and share no value: not the same place. A letter suffix
  counts ("32nd" is not "32nd B"); East/West counts only when both say it.
- Each names a main or cross the other lacks: not the same place.
- Extra detail on one side only is allowed.

A spelling saved earlier on an entry whose numbers disagree is no longer served
or followed by corrections and delivery evidence. It is not deleted. Cache
lookups no longer save new spellings; a similarity match stays a `cache_fuzzy`
match each time. Save-time grouping (same building, same Google place, same DRS)
still adds spellings, subject to the same number check. A verified entry's
Google details are filled when blank but not replaced. Tests:
`tests/test_address_numbers.py`.

#### Cache: same words in another order

After an exact miss, a label with the same words as a verified entry's spelling
(its own or an absorbed one), in another order, is served from that entry before
the fuzzy lookup runs, which scores only `address_normalized`. Numbers and
single letters must stay beside their neighbours ("2nd cross 6th main" is not
"6th cross 2nd main"), the fuzzy guards apply, and two matching entries mean no
pick. It reports as a fuzzy hit. Tests: `tests/test_geocache_reordered_words.py`.

#### Name-aware "Several matches" (with `geocodeResolutionV2`)

Only the old MULTI_CANDIDATE case (2+ in-PIN results more than 300 m apart)
looks at names. The names on the label are `premise` / `sub_premise` plus the
first three address parts that look like a building or business (two or more
words; not a road, area, the label's own locality, or a "near / opposite"
phrase). A result matches when its name resembles one of them (spelling
tolerant, or at least two words and 75% of the label name found in it; one
shared word never matches, so "Wipro" does not match "Wipro Technologies"; area
results never match).

- exactly one match -> CONFIDENT, that result
- several matches within `COMPOUND_SPREAD_M` (800 m): one compound (towers,
  phases, gates, duplicate listings) -> CONFIDENT, best-named one
- several matches farther apart -> MULTI_CANDIDATE, listing ONLY those
- no match (a landmark or random places) -> the building-name retry above; a hit
  there becomes CONFIDENT (`places_retry`), otherwise the stop stays Several
  matches exactly as before (same pin, same list)
- no building name on the label -> exactly as before

No new resolution code, flag or badge. Replay of the 31 MULTI_CANDIDATE stops in
prod (19 Nov): 13 became CONFIDENT, 12 go to the retry (then stay Several
matches if it finds nothing), 2 stay Several matches (far apart), 3 unchanged. Tests: `tests/test_name_aware_matches.py`.

#### Re-optimize after the driver has started (always on)

When some stops are already Delivered / Not_Delivered, the remaining stops are
planned from the pin of the stop the driver finished **most recently**
(`deliveredAt`, else `statusUpdatedAt`, on the 3PL `consignments` doc), not
from the hub. Finished stops keep their numbers; the stored `starting_*`
fields stay the hub. If nothing is finished, or the times can't be read, the
hub is used as before. The sort response adds `planned_from`
(`hub` / `last_completed:<consignmentId>`).

Why: on DHRD10238 (18 Nov) a mid-route re-optimize planned from the hub, so
two stops near the hub jumped to #7/#8 ahead of #9 where the driver was
standing, and he had to skip them. Replaying that DRS from the last finished
stop puts #9 next and keeps the two Odion stops together.

#### Road distances (`featureFlags/roadDistanceRouting`, starts off)

By default the optimizer uses straight-line distance between pins, so it can
order 11 -> 12 -> 13 when 12 looks close to 11 but is only reachable by road
past 13 (a lake, a field, a layout with one entry). With the flag on, the
distance table comes from **road distance** (`app/services/road_matrix.py`):

- Google **Routes API, Compute Route Matrix**, `DRIVE`, `TRAFFIC_UNAWARE`
  (Essentials SKU), with the existing `GOOGLE_MAPS_API_KEY`.
- DRSs up to `ROAD_FULL_MATRIX_MAX_POINTS` (101 points = 100 stops + start)
  get **every pair by road**, nothing guessed. Bigger DRSs look up each stop's
  `ROAD_DISTANCE_NEIGHBOURS` (12) nearest stops in both directions; other
  pairs are straight line x this DRS's own road/straight ratio (clamped
  1.3-3.0; `ROAD_DETOUR_FACTOR` 1.4 with too few samples).
  Why 101 (was 61): on DHRD10230 (76 stops, 3 Nov 2026), scored in real road
  km, nearest-12 + estimates planned 89.8 km, every pair by road 82.4 km.
- One origin per request, nearest destinations first, asked in rounds (every
  stop's nearest chunk, then the next), so a cap or a long rate limit only
  loses far pairs. At most `ROAD_MAX_ELEMENTS_PER_RUN` (10,100) elements per
  optimize; a fresh 76-stop DRS is 5,852, repeats come from the cache.
- Google's per-minute element quota answers HTTP 429 (seen at ~3,300 elements
  inside a minute). Those requests are retried every
  `ROAD_RATE_LIMIT_PAUSE_S` (15 s) for at most `ROAD_RATE_LIMIT_MAX_WAIT_S`
  (90 s) per run, then estimated. Raising the quota in Google Cloud avoids
  the wait.
- Search time: 1 s up to 10 stops, 3 s up to 50, **15 s above** (76 stops:
  5 s gave 85.6 km, 15 s gave 82.4 km, 30 s nothing better).
- Results are cached in Firestore `road_distance_cache` for 30 days.
- Any other failure (API not enabled, network) falls back to straight lines
  for the pairs affected, so sorting never fails because of it.

The response adds `distance_source` (`road` / `straight_line`) and
`road_distance` (`road_pairs`, `from_cache`, `from_api`, `api_elements`,
`api_errors`, `rate_limited`, `estimated_pairs`, `mode`, `detour_factor`).

#### Road distances from our own OSRM server (`featureFlags/roadDistanceProvider`)

Where the road-distance table comes from, once `roadDistanceRouting` is on. One
Firestore doc `featureFlags/roadDistanceProvider` with `{ "value": "google" | "shadow" | "osrm" }`
(missing / anything else = `google`; read every ~45 s, no redeploy):

- `google` - as above.
- `shadow` - the route is built from Google as above; OSRM is asked for the same
  points and only the comparison is logged on the `routing_runs` doc
  (`shadow_median_ratio`, `shadow_p90_ratio`, `shadow_off_pairs`, `shadow_off_pct`,
  `snap_outliers`). OSRM problems are ignored (`shadow_error`).
- `osrm` - every pair from OSRM (`app/services/osrm.py`), **no Google call**. The
  road cache is not used and OSRM answers are not written to it. A pair OSRM
  cannot route, or whose stop snaps more than `OSRM_MAX_SNAP_M` (200 m) from any
  road, uses the straight-line estimate. If OSRM cannot be reached at all, that DRS
  is planned on straight lines (as for any road-matrix failure) and an alert goes to
  the project's Google Chat space (`osrm_matrix_failed`, at most one per 30 min
  per instance).

Config (env): `OSRM_BASE_URL` (empty = OSRM off, e.g. `http://10.160.0.2:5000`),
`OSRM_TIMEOUT_S` (10), `ALERT_CHAT_WEBHOOK_URL` (secret, a Chat space incoming
webhook; empty = alerts are only logged), `ALERT_ENV_NAME` (`dev` / `prod`, prefix
of every alert). The server is a private VM reached over the VPC (Cloud Run Direct
VPC egress, see `deploy-dev.yml`). Big DRSs are asked in 100 x 100 blocks.

**Daily health check:** `GET /health/osrm` asks OSRM for a known Bengaluru route
(about 3,867 m) and a small table. 200 = ok (or `disabled` when `OSRM_BASE_URL` is
empty); 503 = failed, and a failure always posts to the Chat space. `?notify=true`
also posts an OK, so a missing morning message means the check did not run.
Schedule it with Cloud Scheduler at 07:00 IST (`DEPLOYMENT.md` section 11).

Measured on 3 real DRSs against Google (offline_eval/phase2-results.md): distances
match within about 1% at the median; the route order is 1-10% longer by road on big
DRSs because OpenStreetMap lacks some one-way / closed-lane detail.

**Setup before turning it on:** enable *Routes API* on the Google Cloud project
of `GOOGLE_MAPS_API_KEY` (and allow it on the key if the key has API
restrictions), set a billing budget alert and a daily quota cap on Compute
Route Matrix, and add the Firestore TTL policy above. Cost at 1-5 DRS/day:
inside the free monthly allowance (India price list: 70,000 Essentials
elements/month).

### Typical order of operations

```
save-consignments   ->  parcel has coordinates, no order yet
(driver start point exists in drs_starting_point)
run-sorting         ->  parcel has cluster + sequence number
run-sorting again   ->  delivered stops stay put, the rest are re-optimized
```

---

## DRS address memo

Executives verify `geocode_cache` entries only at the end of a DRS, so during
the day a second parcel to the same receiver misses the cache and would call
Places again (and may get a slightly different pin). The memo closes that gap.

**Lookup order** (`_geocode` in `app/services/save.py`):

| Step | Source | Notes |
|------|--------|-------|
| 0 | `confirmedLocations` on save | As before; the confirmed pin is also written to the memo |
| 1 | Memo — executive-**corrected** entries | A correction made in this DRS today beats everything |
| 2 | Verified `geocode_cache` | Addresses verified at the end of earlier DRSs |
| 3 | Memo — any entry | Same receiver/place resolved earlier in this DRS |
| 4 | Places API | Result is saved to `geocode_cache` and the memo |

**When two consignments count as the same place** (`app/services/address_match.py`),
using `receiver.fullAddress` (falls back to `receiver.address`),
`receiver.phone` and `receiver.addressComponent`:

1. Different pincode → never.
2. Same `receiver.phone` → yes, unless both have door numbers and they differ.
   Only `receiver.phone` is used; numbers inside the address text are ignored.
3. Either address road-level (no door number, fewer than 3 distinctive words,
   e.g. OCR text "Kodathi Village Main Road, Kodathi Gate, Bangalore …") → no
   text match.
4. Door numbers identical, and the texts are equal, one contains the other
   (≥ 90 % of the shorter one's words), or `token_sort_ratio` ≥ 90.

Thresholds are in `app/config.py` (`DRS_MEMO_*`).

**End-of-DRS verification.** When a memo pin is reused under a new spelling,
that spelling gets its own unverified `geocode_cache` entry with the same pin
and a `drs_memo_group` field. `app.db.geocache.verify_cache_group(group, by)`
verifies every spelling in a group at once, so all of them are served from
the cache the next day.

**Scan preview.** `POST /geocode/preview` accepts optional `drsId` and
`consignmentId`. With `consignmentId` the backend reads phone / fullAddress
from the consignment itself; without either, the memo is skipped.

**One-time setup.** Enable a Firestore TTL policy on collection
`drs_address_memo`, field `expires_at` (entries live `DRS_MEMO_TTL_DAYS` = 2
days).

---

## Address resolution

Every geocode result gets three routing fields (codes in
`app/services/geocode_codes.py`; the 3PL apps read these exact names):

| Field | Values |
|-------|--------|
| `geocode_status` | `success` · `needs_review` · `failed` |
| `geocode_resolution` (new) | `KNOWN_GOOD` · `CONFIDENT` · `ZERO_RESULTS` · `MISSING_ADDRESS` · `SERVICE_ERROR` · `MULTI_CANDIDATE` · `PINCODE_MISMATCH` |
| `geocode_source` (new) | `confirmed` · `preview` · `admin` · `memo_corrected` · `memo` · `cache_exact` · `cache_fuzzy` · `places` · `places_retry` |

`MULTI_CANDIDATE` and `PINCODE_MISMATCH` rows are `needs_review`: saved with a
pin and **still routed**, flagged for admin. Only `ZERO_RESULTS` /
`MISSING_ADDRESS` block the executive.

**Feature flag `featureFlags/geocodeResolutionV2`** (starts off).

| | Flag off (today) | Flag on |
|---|---|---|
| Pin choice | `places[0]`, one query | up to 5 candidates; prefer the address's pincode; > 300 m apart → `MULTI_CANDIDATE` |
| Zero results | `failed` | one retry with a shortened address first (`places_retry`) |
| `geocode_status` | `success` / `failed` only | adds `needs_review` |
| `geocode_error` | today's text | one standard message per resolution |
| Accepted preview pin | as today | carries the preview's `resolution` and `pincode` |
| `geocode_resolution` / `geocode_source` | **filled in** | filled in |

**API (all additive/optional).** `/geocode/preview` returns `resolution`,
`source`, `pincode` (doubtful pins stay `status: "success"`; failures return
`resolution: ZERO_RESULTS | SERVICE_ERROR | MISSING_ADDRESS`) and accepts
`addressComponents`. `ConfirmedLocation` in `/save-consignments` accepts
`resolution`, `source` (`"admin"` for admin fixes) and `pincode`.

**One-time schema change — run before deploying, dev first, then prod:**

```sql
ALTER TABLE `<project>.Hermes_Exports.consignments_routing`
  ADD COLUMN IF NOT EXISTS geocode_resolution STRING,
  ADD COLUMN IF NOT EXISTS geocode_source STRING;
```

The MERGE writes both columns, so a deploy without them fails every save.

**Candidates for doubtful pins (Firestore only, no schema change):** with the
flag on, a `MULTI_CANDIDATE` / `PINCODE_MISMATCH` pin also gets
`consignments_routing.geocode_candidates` — up to 5 places Google offered
(`name`, `formatted_address`, `latitude`, `longitude`, `pincode`, `place_id`,
`in_pincode`). The preview returns the same list as `candidates`, and 3PL
sends it back in `confirmedLocations[id].candidates` with an accepted pin, so
the admin review screen shows exactly what was compared. Any other resolution
(including an admin fix) writes `null`, clearing the list.

**Rollout:** ALTER TABLE (dev) → deploy with the flag off and count rows by
`geocode_resolution` for 2–3 days → deploy the 3PL side → flag on in dev,
then prod. Turning the flag off takes effect within 45 s, no redeploy.

---

## Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/health` | Liveness check |
| `POST` | `/save-consignments` | Geocode and persist consignments |
| `POST` | `/run-sorting` | Optimize route order for a DRS |
| `GET` | `/docs` | OpenAPI / Swagger UI |
| `GET` | `/redoc` | ReDoc |

### Save consignments

```http
POST /save-consignments
Content-Type: application/json

{ "consignmentIds": ["id1", "id2"] }
```

A single id is also accepted: `{ "consignmentId": "id1" }`.

Success (`200`):

```json
{
  "status": "ok",
  "saved": 2,
  "failed": 0,
  "failures": [],
  "started_at": "...",
  "finished_at": "...",
  "duration_seconds": 1.23
}
```

`status` is `partial_success` when some ids fail geocoding or are missing.
Failures are listed as `{ "consignmentId", "reason" }`. Missing body returns
`400`; unexpected errors return `500`.

### Run sorting

```http
POST /run-sorting
Content-Type: application/json

{ "drsno": "DRS123" }
```

Query param `?drsno=` is also accepted.

The 3PL API sends `drsno`, `drsId` and `optimizationRunId` together.
Once a sheet has a run ID, only the active run may publish stop order.
An outdated request receives HTTP 409. Number-only calls are for older
sheets without a run ID. Roll out this service first, let existing sorts
finish, then update the 3PL API with the combined service configured.

Success (`200`):

```json
{
  "status": "ok",
  "drsNo": "DRS123",
  "optimized_count": 40,
  "starting_time": "...",
  "ending_time": "...",
  "duration_seconds": 4.56
}
```

`optimized_count` is the number of rows that were given a new sequence — that
is, pending stops only. Delivered stops are counted as part of the route length
but are not re-numbered, so this figure is usually smaller than the DRS size.

If there are no active BigQuery rows for that DRS, `optimized_count` is `0` and
a `message` is returned.

---

## Data stores

| Store | Read / Write | Use |
|-------|--------------|-----|
| Firestore `consignments` | read | Source consignment documents (receiver name and address) |
| Firestore `geocode_cache` | read + write | Previously geocoded addresses. Only entries flagged `verified: true` are reused; new entries are stored as `verified: false` |
| Firestore `featureFlags` | read | 3PL's flag collection. `geocodeResolutionV2` turns on address resolution; `roadDistanceRouting` turns on road distances in sorting (below). `enabled: true` = on; cached 45 s, missing/error = off |
| Firestore `road_distance_cache` | read + write | Road distances between ~150 m cells (geohash-7, per direction) from the Routes API, so repeat areas aren't paid for twice. Add a TTL policy on `expires_at` (30 days) |
| Firestore `routing_runs` | write | One doc per optimize run (`app/db/routing_runs.py`): points, distances needed, bought from Google (`from_api`), served from cache (`from_cache`), estimated, API errors. For reading the Routes API cost and cache savings per day. Add a TTL policy on `expire_at` (90 days). Best-effort, never affects the route |
| Firestore `drs_address_memo` | read + write | One document per DRS: pins already resolved in that DRS, reused for later same-place consignments. Needs a TTL policy on `expires_at` |
| Firestore `drs_cache_metrics` | write | One aggregate cache summary per DRS save run: exact/fuzzy hits, misses, API calls, and hit rate. This is written after the routing save and never blocks it. |
| Firestore `drs_starting_point` | read | Hub/depot lat/lon and address, keyed by DRS number |
| Firestore `consignments_routing` | write | Mirror of the BigQuery row, written after both pipelines, so the app can read it |
| BigQuery `consignments_routing` (`BQ_TABLE`) | read + write | System of record for geocode fields, clusters and sequence |
| BigQuery `consignments_structured` (`BQ_STRUCTURED_TABLE`) | read only | Delivery status (`status`, `statusCode`). Used only to protect already-delivered stops during re-sorting |

Save writes geocode data and leaves grouping as `UNASSIGNED` with `starting_*`
placeholders. Sort fills `geohash_group_id`, the `planned_*` / `actual_*`
sequence fields, and the real starting point.

The two Firestore syncs differ slightly: after save, the geocode provenance
fields (`formatted_address`, `place_id`, `geocode_status`, …) are included;
after sorting only the routing fields are written, so the provenance from save
is left untouched. Both writes are merges.

---

## Layout

```
app/
  main.py                 FastAPI app, CORS, /health
  config.py               Environment variables
  schemas.py              Request models
  routers/                HTTP handlers
    save.py
    sorting.py
  services/               Business logic
    address.py            Address cleanup
    geocoding.py          Google Places lookup + flag derivation
    save.py               Save pipeline
    tsp.py                OR-Tools open-path TSP
    sorting.py            Sort pipeline
  db/                     Data access
    clients.py            Shared BQ / Firestore clients
    firestore.py          Firestore reads/writes
    geocache.py           Address-scoped geocode cache (exact + fuzzy match)
    bigquery.py           BigQuery reads/writes
Procfile                  Cloud Run buildpacks start command
.python-version           Python 3.13 (ubuntu2404 builder)
requirements.txt
```

---

## Environment variables

All of these are read with `os.environ[...]` and have **no defaults** — if one
is missing the app fails to start.

| Variable | Required | Example | Description |
|----------|----------|---------|-------------|
| `GOOGLE_MAPS_API_KEY` | Yes | — | Google Places / Geocoding API key |
| `BQ_PROJECT` | Yes | `prj-dev-hermes` | GCP project for BigQuery |
| `BQ_DATASET` | Yes | `Hermes_Exports` | BigQuery dataset holding both tables |
| `BQ_TABLE` | Yes | `consignments_routing` | Routing table (read + write) |
| `BQ_STRUCTURED_TABLE` | Yes | `consignments_structured` | Delivery-status export (read only) |
| `FIRESTORE_PROJECT` | Yes | `prj-dev-hermes` | Firestore project |
| `PORT` | Cloud Run | `8080` | HTTP port |

Both BigQuery tables are expected in the same project and dataset.

The runtime service account needs BigQuery Data Editor on `BQ_TABLE` (or the
equivalent query/update rights), read access on `BQ_STRUCTURED_TABLE`, and
Firestore read/write on the collections listed above.

Tuning constants that are **not** environment variables live in `app/config.py`:
geohash lengths, batch sizes (500), the fuzzy-cache threshold (85) and the cache
snapshot TTL (300 s).

---

## Local run

Python 3.11+ locally (Cloud Run buildpacks use 3.13). Application Default
Credentials (for example `gcloud auth application-default login`).

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

$env:GOOGLE_MAPS_API_KEY  = "YOUR_KEY"
$env:BQ_PROJECT           = "prj-dev-hermes"
$env:BQ_DATASET           = "Hermes_Exports"
$env:BQ_TABLE             = "consignments_routing"
$env:BQ_STRUCTURED_TABLE  = "consignments_structured"
$env:FIRESTORE_PROJECT    = "prj-dev-hermes"

uvicorn app.main:app --reload --port 8080
```

Then open http://localhost:8080/docs or use the curl / Postman steps below (skip
the `Authorization` header for local).

---

## Environments and deployment

The repository has two isolated environments, and the branch decides which one
you are deploying to:

| Branch | Environment | Cloud Run service |
|---|---|---|
| `dev` | development | `route-optimization-dev` |
| `main` | production | `route-optimization` |

Pull requests run the test suite only. Merging is what deploys.

> **Full details are in [`DEPLOYMENT.md`](./DEPLOYMENT.md)** — every GitHub
> secret and variable and what it is for, how the OIDC login to GCP works, the
> deploy command flag by flag, one-time GCP setup, the step-by-step flow for
> shipping a bug fix, rollback, and troubleshooting.

Two things to know before you change anything:

- **The app's environment variables are set by the workflow files**, not the
  Cloud Run console. Editing them in the console lasts only until the next
  deploy. To change a table or dataset name, edit the workflow YAML.
- **`GOOGLE_MAPS_API_KEY` comes from Secret Manager**, secret name
  `google-maps-api-key`. It is never in git.

---

## Cloud Run service reference

### Service

| Setting | Value |
|---------|--------|
| Service name | `route-optimization` |
| Region | `asia-south1` |
| URL | `https://route-optimization-567483485783.asia-south1.run.app` |
| Authentication | Require authentication (IAM) |
| Billing | Request-based |
| Ingress | All |
| Timeout | 300 seconds |
| Build type | Cloud Run source deploy (Dockerfile) |
| Branch trigger | GitHub Actions `main` workflow |
| Build context | `/` |
| Function target | leave empty |

The repo root has a `Dockerfile` used by the deployment workflow.

### Environment variables on the service

These are applied by the deploy workflow on every rollout, so the workflow YAML
is the place to change them:

| Variable | Set by | Example |
|----------|--------|---------|
| `BQ_PROJECT` | workflow (from the project-ID variable) | `prj-dev-hermes` |
| `FIRESTORE_PROJECT` | workflow (from the project-ID variable) | `prj-dev-hermes` |
| `BQ_DATASET` | workflow | `Hermes_Exports` |
| `BQ_TABLE` | workflow | `consignments_routing` |
| `BQ_STRUCTURED_TABLE` | workflow | `consignments_structured` |
| `GOOGLE_MAPS_API_KEY` | Secret Manager (`google-maps-api-key:latest`) | — |

Memory, CPU and concurrency are *not* set by the workflow, so console changes to
those survive a deploy. Raise timeout and memory if DRS batches are large;
sorting time grows with stop count (OR-Tools search is capped at 1–5 seconds
internally).

### Shipping a change

The short version — the full walkthrough is in
[`DEPLOYMENT.md`](./DEPLOYMENT.md):

```
branch off dev  ->  PR into dev   ->  merge  ->  development deploys
verify on development
PR dev -> main  ->  merge  ->  production deploys
```

Never commit directly to `dev` or `main`, and never put a secret value in git.

---

## Testing

Set the base URL. For local use `http://localhost:8080`. For Cloud Run:

```powershell
$base = "https://route-optimization-567483485783.asia-south1.run.app"
```

The service requires IAM authentication, so every request needs a Bearer token:

```powershell
$token = gcloud auth print-identity-token
```

The token expires in about an hour. Re-run `print-identity-token` if you get
`401` or `403`.

On Windows PowerShell, do **not** put JSON inline in `curl.exe -d '...'`.
PowerShell strips quotes and FastAPI returns `json_invalid`. Write the body to a
file instead.

### curl — health

```powershell
curl.exe -sS -X GET "$base/health" `
  -H "Authorization: Bearer $token"
```

Expected: `{"status":"ok"}`

### curl — save consignments

```powershell
[System.IO.File]::WriteAllText("$pwd\save-body.json", '{"consignmentIds":["HRD363615390"]}')

curl.exe -g -sS -m 300 -X POST "$base/save-consignments" `
  -H "Authorization: Bearer $token" `
  -H "Content-Type: application/json" `
  --data-binary "@save-body.json"
```

Single consignment:

```powershell
[System.IO.File]::WriteAllText("$pwd\save-body.json", '{"consignmentId":"HRD363615390"}')
```

Several consignments:

```powershell
[System.IO.File]::WriteAllText("$pwd\save-body.json", '{"consignmentIds":["HRD363615390","HRD363615391"]}')
```

### curl — run sorting

```powershell
[System.IO.File]::WriteAllText("$pwd\sort-body.json", '{"drsno":"DRS123"}')

curl.exe -g -sS -m 300 -X POST "$base/run-sorting" `
  -H "Authorization: Bearer $token" `
  -H "Content-Type: application/json" `
  --data-binary "@sort-body.json"
```

Or pass DRS as a query param:

```powershell
curl.exe -g -sS -m 300 -X POST "$base/run-sorting?drsno=DRS123" `
  -H "Authorization: Bearer $token"
```

### curl — Linux / macOS / Git Bash

Quotes work normally here. Still use `-g` so `[...]` is not treated as a URL range.

```bash
BASE="https://route-optimization-567483485783.asia-south1.run.app"
TOKEN="$(gcloud auth print-identity-token)"

curl -sS -X GET "$BASE/health" \
  -H "Authorization: Bearer $TOKEN"

curl -g -sS -m 300 -X POST "$BASE/save-consignments" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"consignmentIds":["HRD363615390"]}'

curl -g -sS -m 300 -X POST "$BASE/run-sorting" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"drsno":"DRS123"}'
```

Local (no token):

```bash
curl -sS http://localhost:8080/health
curl -g -sS -X POST http://localhost:8080/save-consignments \
  -H "Content-Type: application/json" \
  -d '{"consignmentIds":["HRD363615390"]}'
curl -g -sS -X POST http://localhost:8080/run-sorting \
  -H "Content-Type: application/json" \
  -d '{"drsno":"DRS123"}'
```

### Postman

1. Create a collection, e.g. **Route Optimization**.
2. Add a collection variable `baseUrl` = `https://route-optimization-567483485783.asia-south1.run.app` (or `http://localhost:8080`).
3. **Auth (Cloud Run only)**
   - In the collection **Authorization** tab, type **Bearer Token**.
   - Token value: run `gcloud auth print-identity-token` in a terminal and paste the output.
   - Child requests can use **Inherit auth from parent**.
   - For local, set Authorization to **No Auth**.
4. Create three requests:

**Health**

| Field | Value |
|-------|--------|
| Method | `GET` |
| URL | `{{baseUrl}}/health` |

**Save consignments**

| Field | Value |
|-------|--------|
| Method | `POST` |
| URL | `{{baseUrl}}/save-consignments` |
| Headers | `Content-Type: application/json` |
| Body | **raw** → **JSON** |

```json
{
  "consignmentIds": ["HRD363615390"]
}
```

**Run sorting**

| Field | Value |
|-------|--------|
| Method | `POST` |
| URL | `{{baseUrl}}/run-sorting` |
| Headers | `Content-Type: application/json` |
| Body | **raw** → **JSON** |

```json
{
  "drsno": "DRS123"
}
```

5. Send. Typical results:
   - `200` with `"status": "ok"` or `"partial_success"` — request reached the app.
   - `401` / `403` — missing or expired token, or your user lacks `roles/run.invoker`.
   - `400` — missing `consignmentIds` / `drsno`.
   - `500` with a BigQuery `Name ... not found inside T` — the target table is missing a column (for example `geocode_address`).

Save can take a while (geocoding). In Postman set **Settings → Request timeout**
high enough (e.g. 300000 ms), matching the Cloud Run timeout of 300 seconds.

---

## Known rough edges

Worth knowing before you debug something surprising:

- **The status join is an inner join.** A parcel in `consignments_routing` with
  no matching row in `consignments_structured` is dropped from sorting entirely
  and never gets a sequence number.
- **One row per consignment is assumed.** If `consignments_structured` ever
  holds more than one row for the same `(drsNo, consignmentId)`, the join will
  fan out and the same parcel will be sorted more than once.
- **Distances are straight-line, not road distance.** Haversine ignores
  one-ways, rivers and flyovers, so the solved order is a good approximation and
  not a driving-time optimum.
- **A delivered parcel with no existing sequence number** cannot hold a slot; it
  is logged as a warning and the numbering can end up not landing exactly on
  `1..N`.
- **Auto-verify on delivery** (`POST /geocode-cache/confirm`, called by 3PL
  for every delivered parcel): the entry becomes `verified: true` once
  `GEOCODE_CACHE_MIN_VISITS` (1) separate DRS visit delivered within
  `GEOCODE_CACHE_VERIFY_RADIUS_METERS` (500 m) of the pin. GPS worse than
  100 m is ignored; parcels from one DRS count as one visit. Since 20 Nov 2026
  (14-20 Nov it was 2 visits within 150 m). Suggested Pins still need 3
  visits agreeing within `GEOCODE_CACHE_SUGGEST_RADIUS_METERS` (150 m).
