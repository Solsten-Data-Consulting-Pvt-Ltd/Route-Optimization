"""Address-scoped geocode cache.

Before calling Places, check whether this address has already been geocoded
and verified; if so, skip the API call entirely and reuse the stored result.

Ported from the hermes-save `geocache.py`, keeping its matching semantics:

  * `normalize_address` is unchanged — lowercase, collapse commas/whitespace,
    strip any 6-digit pincode, then canonicalize city spellings with a
    word-boundary substitution (a plain str.replace() is unsafe when a variant
    is a substring of its canonical form, e.g. "sarjapur" -> "sarjapura"), and
    re-collapse whitespace afterwards because the pincode strip leaves a hole.
  * The servable-cache gate is still an explicit `verified` boolean, not a
    numeric confidence threshold. Nothing here sets it; it is an ops verdict.
  * The fuzzy scorer is still `fuzz.token_sort_ratio` at 85. token_set_ratio
    treats one address as a match whenever its tokens are a subset of the
    other's, scoring "123 Sarjapur Road" against "456 Sarjapur Road" at 87.5 —
    above the cutoff, so it would false-positive. token_sort_ratio tolerates
    reordering but not changed tokens, scoring that pair at 83.3. A false
    positive sends a driver to the wrong building, which is worse than a fresh
    but flawed API call.

Two things differ from the original, both deliberate:

  1. The cache document stores the WHOLE geocode result, not just lat/lon.
     The original stored four fields, so a cache hit produced a row with
     locality/area = "UNKNOWN", pincode = NULL and is_commercial = False —
     the same address got worse data the second time it was saved.
  2. Lookup tries an indexed equality query on `address_normalized` first and
     only falls back to the fuzzy scan, and that scan runs against a snapshot
     loaded once per process (TTL below) instead of streaming the entire
     collection once per consignment. Documents are also keyed by a hash of
     the normalized address rather than an auto-id, so re-saving an address
     updates one document instead of appending a duplicate.

`pincode_match` is recomputed on every hit rather than read from the cache:
normalization strips the pincode, so two addresses that differ only by their
pincode share a cache entry, and the stored flag would be about the wrong one.

Three improvements over the original port:

  Fix 1 — Address-only cache lookup key.
     `get_cached_geocode` and `save_to_cache` now accept an optional
     `lookup_address` parameter (the raw receiver address; the geocode
     string is now address-only too).  Cache lookup and the Firestore document key both
     use the normalized form of `lookup_address` when it is provided.  The
     full `geocode_address` (now address-only) is still sent to the Places API
     and stored as `geocode_address_raw` for traceability, but the cache key
     is keyed on location only.  This means two consignments for different
     people at the same building (e.g. different employees at Shahi Exports)
     share one cache entry instead of each causing a fresh API call.

  Fix 2 — Google Plus Code stripping.
     Plus Codes (e.g. "VPMX+F5R") that appear in raw address strings are
     stripped by `normalize_address` before fuzzy comparison.  They are
     meaningless tokens that would otherwise cause a genuine location match
     to score below the threshold.

  Fix 3 — Building-name abbreviation normalisation.
     A small `BUILDING_VARIANTS` table (analogous to `CITY_VARIANTS`) maps
     known abbreviation patterns to their canonical forms so that e.g.
     "R K Complex" and "RK Com" normalise to the same token.
"""

import hashlib
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from itertools import combinations
from typing import Optional, Tuple

from rapidfuzz import fuzz, process, utils

from google.api_core.exceptions import AlreadyExists
from google.cloud import firestore

from app.config import (
    GEOCODE_CACHE_FUZZY_THRESHOLD,
    GEOCODE_CACHE_NAME_MATCH_SPREAD_METERS,
    GEOCODE_CACHE_SNAPSHOT_TTL_SECONDS,
    GEOCODE_CACHE_UNVERIFIED_TTL_DAYS,
)
from app.db.clients import get_fs_client
from app.db.firestore import ROUTING_COLLECTION
from app.services.address import extract_pincode
from app.services.service_area import local_pin
from app.services.address_match import (
    ORG_UNIT_WORDS, building_name_conflict, conflicting_site, door_numbers, is_precise, loose_key,
    same_business, site_details,
    match_key, name_match_words, name_words_in_text,
)

logger = logging.getLogger(__name__)

GEOCODE_CACHE_COLLECTION = "geocode_cache"
VERIFY_BATCH_SIZE = 450   # Firestore batches cap at 500 writes

CITY_VARIANTS = {
    "bangalore": "bengaluru",
    "sarjapur": "sarjapura",
    "amblipura": "ambalipura",
    "ambaipura": "ambalipura",   # OCR drops the 'l'
    "benglore": "bengaluru",
    "belandur": "bellandur",
    "ilandur": "bellandur",
    "kasarjpura": "sarjapura",
    # Expand this from real spelling variants found in your own address data
    # (the ~30% address-repeat-rate finding is the right source to mine this from).
}

# Fix 3 — building-name abbreviations.
# Keyed on the LONGER/spaced form so the substitution always goes from verbose
# to compact; order does not matter because each key is matched independently.
BUILDING_VARIANTS = {
    "r k complex": "rk com",
    "domasandra":  "dommasandra",   # common missing-m typo seen in the wild
}

PINCODE_RE = re.compile(r"\b\d{6}\b")

# Fix 2 — Google Plus Codes (e.g. "VPMX+F5R", "9F2X+4C").
# Format: 4-8 uppercase alphanumeric chars (excluding vowels/1), a "+",
# then 2-3 more.  Strip them before fuzzy comparison — they are opaque
# location tokens that match nothing in a human-written address string.
PLUS_CODE_RE = re.compile(
    r"\b[23456789CFGHJMPQRVWX]{4,8}\+[23456789CFGHJMPQRVWX]{2,3}\b",
    re.IGNORECASE,
)

# Everything places_search_address returns, minus pincode_match, which is
# recomputed per lookup against the address actually being geocoded.
CACHED_RESULT_FIELDS = (
    "latitude",
    "longitude",
    "pincode",
    "locality",
    "area",
    "location_type",
    "partial_match",
    "types",
    "formatted_address",
    "place_id",
    "street_number",
    "route_name",
    "district",
    "state",
    "country_code",
)

_snapshot = {"loaded_at": 0.0, "entries": None}


# Company-name spelling variants. Mirrored in 3PL geocodeAddress.js.
COMPANY_VARIANTS = (
    (re.compile(r"[\[(]\s*p\s*[\])]"), "pvt"),
    (re.compile(r"\bpvt\b\.?"), "pvt"),
    (re.compile(r"\bprivate\b"), "pvt"),
    (re.compile(r"\bltd\b\.?"), "ltd"),
    (re.compile(r"\blimited\b"), "ltd"),
    (re.compile(r"\bexports\b"), "export"),
    (re.compile(r"\bimports\b"), "import"),
    (re.compile(r"\benterprises\b"), "enterprise"),
    (re.compile(r"\bindustries\b"), "industry"),
)


SLASH_SPACE_RE = re.compile(r"(?<=[0-9a-z])\s*/\s*(?=[0-9a-z])")


def normalize_address(address: str) -> str:
    if not address:
        return ""
    s = address.lower().strip()
    s = re.sub(r"[,\s]+", " ", s)
    s = PINCODE_RE.sub("", s)      # strip any 6-digit pincode, not just 560xxx
    s = PLUS_CODE_RE.sub("", s)    # Fix 2: strip Google Plus Codes
    s = SLASH_SPACE_RE.sub("/", s)     # "18 / 2a" == "18/2a"
    for pattern, canonical in COMPANY_VARIANTS:
        s = pattern.sub(canonical, s)
    for variant, canonical in CITY_VARIANTS.items():
        s = re.sub(r"\b" + re.escape(variant) + r"\b", canonical, s)
    # Fix 3: normalise building-name abbreviations (longer form -> compact form)
    for verbose, compact in BUILDING_VARIANTS.items():
        s = s.replace(verbose, compact)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def cache_key(normalized: str) -> str:
    return hashlib.sha256(f"v1|{normalized}".encode("utf-8")).hexdigest()[:40]


def _collection():
    return get_fs_client().collection(GEOCODE_CACHE_COLLECTION)


def distance_meters(latitude_a, longitude_a, latitude_b, longitude_b) -> Optional[float]:
    """Great-circle distance, or None when either point is incomplete."""
    values = (latitude_a, longitude_a, latitude_b, longitude_b)
    if not all(isinstance(value, (int, float)) for value in values):
        return None
    from math import asin, cos, radians, sin, sqrt

    delta_lat = radians(latitude_b - latitude_a)
    delta_lng = radians(longitude_b - longitude_a)
    a = (
        sin(delta_lat / 2) ** 2
        + cos(radians(latitude_a)) * cos(radians(latitude_b)) * sin(delta_lng / 2) ** 2
    )
    return 6_371_000 * 2 * asin(sqrt(a))


def _record_variant(doc_ref, normalized: str) -> None:
    """Remember a spelling without changing the cache entry's identity."""
    if not normalized:
        return
    doc_ref.update({
        "address_normalized_variants": firestore.ArrayUnion([normalized]),
        "updated_at": firestore.SERVER_TIMESTAMP,
    })


def get_cache_entry(cache_id: str):
    """Return an entry by its Firestore id, including unverified entries."""
    if not cache_id:
        return None
    snap = _collection().document(cache_id).get()
    return (snap.id, snap.to_dict() or {}) if snap.exists else None


def find_merged_keeper(cache_id: str):
    """(id, data) of the entry an old id was merged into, or None (B10)."""
    if not cache_id:
        return None
    docs = list(_collection().where("merged_from", "array_contains", cache_id).limit(1).stream())
    return (docs[0].id, docs[0].to_dict() or {}) if docs else None


def _conflicts(normalized, data):
    return any(conflicting_site(normalized, data.get(key) or "")
               for key in ("address_normalized", "address_raw"))


def _variant_owner(normalized, *, verified=False):
    query = _collection().where("address_normalized_variants", "array_contains", normalized)
    if verified:
        query = query.where("verified", "==", True)
    docs = list(query.limit(2).stream())
    # A spelling attached to two owners is a review case. Never choose by document order.
    if len(docs) != 1 or _conflicts(normalized, docs[0].to_dict() or {}):
        return None
    return docs[0]


def find_cache_entry(normalized: str):
    """Find any cache entry for an exact spelling or its variants.

    Unlike `_exact_lookup`, this intentionally includes unverified entries for
    the cache-owner API. Serving geocodes remains verified-only.
    """
    if not normalized:
        return None
    docs = list(_collection().where("address_normalized", "==", normalized).limit(1).stream())
    doc = docs[0] if docs else _variant_owner(normalized)
    return (doc.id, doc.to_dict() or {}) if doc else None


# A place id is one Google location, but for a road, area or partial match it
# is shared by every house on it; merging by it then made many different
# addresses into one entry (B2). Only a result for the exact building counts.
PRECISE_PLACE_TYPES = frozenset({"premise", "subpremise", "establishment", "point_of_interest"})
COARSE_PLACE_TYPES = frozenset({"route", "locality", "postal_code"})


def is_precise_place_result(result: dict) -> bool:
    """True when Google matched the exact building, not a road or area."""
    result = result or {}
    if result.get("partial_match"):
        return False
    types = {str(t) for t in (result.get("types") or [])}
    if types & COARSE_PLACE_TYPES or any(t.startswith("sublocality") for t in types):
        return False
    if types & PRECISE_PLACE_TYPES:
        return True
    return "street_address" in types and bool(result.get("street_number"))


def _doors_conflict(normalized_a: str, normalized_b: str) -> bool:
    doors_a = door_numbers(loose_key(match_key(normalized_a or "")))
    doors_b = door_numbers(loose_key(match_key(normalized_b or "")))
    return bool(doors_a and doors_b and not (doors_a <= doors_b or doors_b <= doors_a))


def find_cache_entry_by_place_id_near(place_id: str, result: dict, radius_meters=50,
                                      normalized: Optional[str] = None):
    """One place-id represents one Google location; reuse it only nearby, only
    for a precise result, and never across different door numbers."""
    if not place_id or not result or not is_precise_place_result(result):
        return None
    latitude, longitude = result.get("latitude"), result.get("longitude")
    owner = None
    for doc in _collection().where("place_id", "==", place_id).stream():
        data = doc.to_dict() or {}
        if normalized and (_conflicts(normalized, data) or _doors_conflict(normalized, data.get("address_normalized") or "")):
            continue
        distance = distance_meters(latitude, longitude, data.get("latitude"), data.get("longitude"))
        if distance is not None and distance <= radius_meters:
            if owner is not None:
                return None
            owner = doc.id, data
    return owner


def _expiry_fields(existing: Optional[dict] = None) -> dict:
    """`expire_at` for an UNVERIFIED doc; {} when the existing doc is verified.

    A Firestore TTL policy on `expire_at` deletes unverified entries that nobody
    verified (e.g. a test DRS that was never delivered). The deadline is pushed
    out on every write, so an address that keeps coming back stays alive.
    Verified docs never carry `expire_at` (verify_cache_group removes it), and
    a write to an already-verified doc must not add one back.
    """
    if existing and existing.get("verified"):
        return {}
    return {
        "expire_at": datetime.now(timezone.utc)
        + timedelta(days=GEOCODE_CACHE_UNVERIFIED_TTL_DAYS)
    }


# A verified entry's pin is a verdict (deliveries or a person agreed with it).
# All ordinary saves (including human submissions) preserve verified pins.
# Only the authenticated correction flow changes a verified point.
VERIFIED_PIN_FIELDS = ("latitude", "longitude", "source", "partial_match", "location_type")


def _blank(value) -> bool:
    return value is None or (isinstance(value, (str, list)) and len(value) == 0)


def _update_payload(payload: dict, existing: Optional[dict]) -> dict:
    """The part of `payload` an UPDATE of `existing` may write.

    * Never blank a stored field: a confirmed-location save carries only
      lat/lng/formatted_address, and writing its None/""/[] for place_id,
      locality, area, types ... wiped the entry's Google details (B1).
    * Never move a verified pin or rewrite its source, even for a submitted correction.
    * Only fill the gaps in a verified entry's Google details: they describe the
      verified pin, not whatever point or text a later save carries.
    `create()` of a new entry keeps the full payload.
    """
    out = {key: value for key, value in payload.items() if not _blank(value)}
    if (existing or {}).get("verified") is True:
        for key in VERIFIED_PIN_FIELDS:
            out.pop(key, None)
        for key in CACHED_RESULT_FIELDS:
            if not _blank(existing.get(key)):
                out.pop(key, None)
    return out


def _refresh(snapshot, ref, fields):
    # A concurrent verification must invalidate an unverified read. Metadata
    # updates that contain no point cannot move a pin and need no precondition.
    if "latitude" in fields or "longitude" in fields:
        version = getattr(snapshot, "update_time", None)
        if version is not None:
            ref.update(fields, option=firestore.LastUpdateOption(version))
            return
    ref.update(fields)


def _verified_entries():
    """Verified cache entries, loaded once per process and reused for the TTL.

    The original streamed the whole collection for every consignment; a 500-row
    DRS against a 10k-entry cache was 5M document reads per batch.
    """
    now = time.monotonic()
    if (
        _snapshot["entries"] is not None
        and now - _snapshot["loaded_at"] < GEOCODE_CACHE_SNAPSHOT_TTL_SECONDS
    ):
        return _snapshot["entries"]

    docs = list(_collection().where("verified", "==", True).stream())
    entries = [(doc.id, doc.to_dict() or {}) for doc in docs]
    _snapshot["entries"] = entries
    _snapshot["loaded_at"] = now
    logger.info("Loaded %d verified geocode cache entry(ies).", len(entries))
    return entries


def search_verified_entries(query):
    """Manual lookup only. Never geocode a miss or change automatic matching."""
    terms = re.findall(r"\w+", normalize_address(query))
    requested_pin = extract_pincode(query)
    if not requested_pin and sum(map(len, terms)) < 3:
        return
    for _, entry in _verified_entries():
        if entry.get("verified") is not True:
            continue
        address = entry.get("address_raw") or entry.get("address_normalized") or ""
        formatted = entry.get("formatted_address") or ""
        pincode = extract_pincode(entry.get("pincode"), formatted, address)
        if requested_pin and requested_pin != pincode:
            continue
        # Normalized keys omit pincodes and may use a different spelling.
        text = f"{entry.get('address_normalized') or ''} {address} {formatted}".casefold()
        if all(term in text for term in terms):
            yield entry, pincode


def nearby_verified_entries(latitude, longitude, radius_meters):
    matches = []
    for cache_id, entry in _verified_entries():
        distance = distance_meters(latitude, longitude, entry.get("latitude"), entry.get("longitude"))
        if distance is not None and distance <= radius_meters:
            matches.append((distance, cache_id, entry))
    return sorted(matches, key=lambda match: (match[0], match[1]))


def invalidate_snapshot():
    _snapshot["entries"] = None
    _snapshot["loaded_at"] = 0.0


class VerifiedPinConflict(Exception):
    """Different verified entrances matched. Do not choose by document order."""

    def __init__(self, matches=()):
        super().__init__("Verified delivery points need review")
        self.points = {(d.get("latitude"), d.get("longitude")): d.get("pincode") for _, d in matches}


VERIFIED_PIN_TOLERANCE_METERS = 2.0


def _same_verified_stop(matches, normalized):
    # Only an exact, building-level spelling can absorb small pin differences.
    if not normalized or not is_precise(loose_key(match_key(normalized))):
        return False
    # An abbreviated alias can hide different gates, units or building numbers.
    # Unlabelled slash numbers (often fragmented PIDs) are checked against the
    # incoming label by _conflicts, not compared across historical spellings.
    gates, units, buildings = set(), set(), set()
    for _, data in matches:
        if not local_pin(data):
            return False
        for field in ("address_normalized", "address_raw"):
            details = site_details(data.get(field) or "")
            for seen, values in zip((gates, units, buildings), details[:3]):
                if values:
                    seen.add(values)
                    if len(seen) > 1:
                        return False
    # Check the diameter, not just distances from whichever pin was read first.
    return all(
        distance_meters(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
        <= VERIFIED_PIN_TOLERANCE_METERS
        for (_, a), (_, b) in combinations(matches, 2)
    )


def _verified_owner(matches, *, exact_address=None):
    points = {(data.get("latitude"), data.get("longitude")) for _, data in matches}
    if len(points) > 1:
        if not _same_verified_stop(matches, exact_address):
            raise VerifiedPinConflict(matches)
        # Keep a real verified pin. Prefer the canonical spelling, then a stable ID.
        return min(matches, key=lambda item: (item[1].get("address_normalized") != exact_address, item[0]))
    return next(iter(matches), None)


def _verified_exact(normalized):
    # A canonical owner and an absorbed spelling may coexist after a merge.
    owners = {}
    for field, op in (("address_normalized", "=="), ("address_normalized_variants", "array_contains")):
        for doc in _collection().where(field, op, normalized).stream():
            data = doc.to_dict() or {}
            if data.get("verified") is True and not _conflicts(normalized, data):
                owners[doc.id] = data
    return _verified_owner(list(owners.items()), exact_address=normalized)


def _exact_lookup(normalized: str):
    docs = list(
        _collection()
        .where("address_normalized", "==", normalized)
        .where("verified", "==", True)
        .limit(1)
        .stream()
    )
    if docs:
        return docs[0].id, (docs[0].to_dict() or {})

    # A consolidated multi-spelling entry (see save_to_cache's drs_memo_group
    # reuse below) stores every OTHER spelling it has absorbed here, since
    # its own address_normalized only ever holds the first/canonical one.
    doc = _variant_owner(normalized, verified=True)
    return (doc.id, doc.to_dict() or {}) if doc else None


def _is_safe_fuzzy_match(incoming: str, cached: str) -> bool:
    """A fuzzy text score cannot overrule a different building number or name.

    Vague road-only strings are equally unsafe: a high token score there means
    only that two labels name the same road, not the same delivery point.
    """
    if conflicting_site(incoming, cached):
        return False
    incoming_key = loose_key(match_key(incoming))
    cached_key = loose_key(match_key(cached))
    if not is_precise(incoming_key) or not is_precise(cached_key):
        return False
    incoming_doors = door_numbers(incoming_key)
    cached_doors = door_numbers(cached_key)
    if (
        incoming_doors
        and cached_doors
        and not (incoming_doors <= cached_doors or cached_doors <= incoming_doors)
    ):
        return False
    # Same road and city is not the same building: both labels naming
    # different buildings (RBD Still Water vs Purva Skydale) is no match.
    return not building_name_conflict(incoming_key, cached_key)


def safe_cache_similarity(left: str, right: str) -> bool:
    """Read-only pair comparison with the same cutoff and guards as cache lookup."""
    return (fuzz.token_sort_ratio(left, right, processor=utils.default_process) >= GEOCODE_CACHE_FUZZY_THRESHOLD
            and _is_safe_fuzzy_match(left, right))


def _fuzzy_lookup(normalized: str, *, strict=False):
    entries = _verified_entries()
    if not entries:
        return None

    candidates = {doc_id: data.get("address_normalized") or "" for doc_id, data in entries}
    matches = process.extract_iter(
        normalized,
        candidates,
        scorer=fuzz.token_sort_ratio,
        processor=utils.default_process,
        score_cutoff=GEOCODE_CACHE_FUZZY_THRESHOLD,
    )
    by_id = dict(entries)
    owner = None
    for _matched_text, _score, doc_id in matches:
        data = by_id[doc_id]
        if _conflicts(normalized, data) or not _is_safe_fuzzy_match(normalized, data.get("address_normalized") or ""):
            continue
        # A weak label can fit two entrances. Never turn their query order
        # into a permanent spelling on one of them.
        if owner is not None:
            if not strict:
                return None
            _verified_owner([owner, (doc_id, data)])
            continue
        owner = doc_id, data
    return owner


_ORDINAL_RE = re.compile(r"\d+(st|nd|rd|th)")
_WORD_SPLIT_RE = re.compile(r"[\s.,;:#()\-]+")
# A number before one of these names it ("2 cross", "6 main").
_NUMBERED_WORDS = frozenset({"cross", "main", "floor", "stage", "phase", "block"})


def _word_order_key(normalized: str):
    """The words of a spelling in any order, with each number and single letter
    kept beside its neighbour, so "2nd cross 6th main" never equals "6th cross
    2nd main", nor "c block tower a" "a block tower c"."""
    words = [w for w in (p.strip("/") for p in _WORD_SPLIT_RE.split(normalized)) if w]
    pairs = []
    for i, word in enumerate(words):
        before = words[i - 1] if i else ""
        after = words[i + 1] if i + 1 < len(words) else ""
        if _ORDINAL_RE.fullmatch(word):
            pairs.append((word, after))
        elif len(word) == 1 and word.isalpha():
            pairs.append((before, word, after))
        elif any(c.isdigit() for c in word):
            pairs.append((before, word))
            if after in _NUMBERED_WORDS:
                pairs.append((word, after))
    return tuple(sorted(words)), tuple(sorted(pairs))


_AMBIGUOUS = object()


def _reordered_lookup(normalized: str, *, strict=False):
    """The one verified entry that has these words, in another order, as its own
    or an absorbed spelling.

    `_exact_lookup` needs the identical string and `_fuzzy_lookup` scores only
    `address_normalized`, so a label that reordered a variant missed both and
    went to Places (DHRD10281, 23 Dec 2026: nine Shahi Exports parcels). Two
    owners is ambiguous, as everywhere else: none is picked.
    """
    wanted = _word_order_key(normalized)
    owner = None
    for doc_id, data in _verified_entries():
        spellings = [data.get("address_normalized"), *(data.get("address_normalized_variants") or [])]
        if any(
            s and _word_order_key(s) == wanted and _is_safe_fuzzy_match(normalized, s)
            for s in spellings
        ) and not _conflicts(normalized, data):
            if owner is not None and owner[0] != doc_id:
                if not strict:
                    return _AMBIGUOUS
                _verified_owner([owner, (doc_id, data)])
                continue
            owner = doc_id, data
    return owner


def _entry_text(data: dict) -> str:
    """The label text an entry was saved under (raw spelling plus the
    normalized and absorbed variants), for reading the names it carries."""
    parts = [data.get("address_raw"), data.get("geocode_address_raw"), data.get("address_normalized")]
    parts.extend(data.get("address_normalized_variants") or [])
    return " ".join(str(p) for p in parts if p)


def _usable_names(match_names, landmark=None):
    """Building names worth matching on: 2+ distinctive words, not only the
    label's landmark words. Each name is returned as its word list."""
    landmark_words = set(name_match_words(landmark or ""))
    names = []
    for name in match_names or []:
        words = name_match_words(name)
        if len(words) < 2 or set(words) <= landmark_words:
            continue
        names.append(words)
    return names


SAME_BUILDING_RADIUS_METERS = 50


def _same_building_nearby(match_names, landmark, geocode_result, requested_pin, normalized, label=None):
    """(doc_id, data) of the ONE verified entry this new spelling belongs to, or None.

    A label that starts with a department or shop name ("INWARD DEPT, Ujjivan
    Small Finance Bank, BMTC Building ...") matches no entry by text, variant,
    memo group or place id, so it used to create a new entry each time (B12).
    It joins a verified entry when:
      * a building name from the label (2+ distinctive words, not only landmark
        words) is fully present in the entry's text, as in _name_lookup;
      * a pincode on both sides agrees;
      * the entry's pin is within SAME_BUILDING_RADIUS_METERS of the new result;
      * the two labels don't name different businesses (building_name_conflict,
        ignoring department words: AU Bank vs Kotak in one building stay apart);
      * exactly one entry qualifies.
    """
    names = _usable_names(match_names, landmark)
    latitude, longitude = (geocode_result or {}).get("latitude"), (geocode_result or {}).get("longitude")
    details = site_details(normalized)
    if (not names and not (details[1] or details[3])) or latitude is None or longitude is None:
        return None
    new_key = loose_key(match_key(normalized))
    hits = []
    for doc_id, data in _verified_entries():
        gap = distance_meters(latitude, longitude, data.get("latitude"), data.get("longitude"))
        if gap is None or gap > SAME_BUILDING_RADIUS_METERS:
            continue
        entry_pins = _label_evidence_pincodes(data)
        if requested_pin and entry_pins and requested_pin not in entry_pins:
            continue
        if _conflicts(normalized, data):
            continue
        saved = data.get("address_normalized") or ""
        text = _entry_text(data)
        # Only extend reuse beyond the existing name check with a matching
        # company, postal evidence and a complete shared unit or plot identifier.
        anchored = (requested_pin and requested_pin in entry_pins and (details[1] or details[3])
                    and details == site_details(saved) and same_business(label or normalized, data.get("address_raw")))
        if not anchored and not any(name_words_in_text(words, text) for words in names):
            continue
        if _doors_conflict(normalized, saved):
            continue
        entry_key = loose_key(match_key(saved))
        if building_name_conflict(new_key, entry_key, ignore=ORG_UNIT_WORDS):
            continue
        hits.append((doc_id, data))
    if len(hits) != 1:
        if hits:
            logger.info("Same-building attach skipped for %d eligible entries", len(hits))
        return None
    return hits[0]


def _name_lookup(match_names, requested_pin=None, landmark=None, normalized=None, *, strict=False):
    """Building-name match against VERIFIED entries, after exact and fuzzy miss.

    For labels whose text is too different from a cached label for the fuzzy
    score ("Godrej Park Retreat, Sarjapura Road, Kodathi Wipro" vs "Tower C,
    Godrej Park Retreat, Chikkakkannahali, Hadosiddapura, Carmelaram, ..."),
    but which name the same building. Tower/wing/block/flat labels and numbers
    and the landmark carry no weight; the building name carries all of it:

      * a name needs 2+ distinctive words and EVERY one must be in the entry
        (one shared word is never enough);
      * a name that is only the label's landmark words is not a building name;
      * a pincode on both sides must agree;
      * the matching entries must sit within GEOCODE_CACHE_NAME_MATCH_SPREAD_METERS
        of each other - a name that points at several far-apart places
        ("Shubh Enclave") is not a unique place, so nothing is used.

    Returns (doc_id, data) of the matching entry nearest the matches' centre, or
    None. Never raises on a bad entry.
    """
    names = _usable_names(match_names, landmark)
    if not names:
        return None

    matches = []
    for doc_id, data in _verified_entries():
        if data.get("latitude") is None or data.get("longitude") is None:
            continue
        if requested_pin:
            entry_pins = _label_evidence_pincodes(data)
            if entry_pins and requested_pin not in entry_pins:
                continue
        text = _entry_text(data)
        if any(name_words_in_text(words, text) for words in names):
            matches.append((doc_id, data))
    if not matches:
        return None

    if normalized:
        matches = [(key, entry) for key, entry in matches if not _conflicts(normalized, entry)
                   and not _doors_conflict(normalized, entry.get("address_normalized") or "")]
        if len(matches) != 1:
            return _verified_owner(matches) if strict else None

    for _id_a, a in matches:
        for _id_b, b in matches:
            gap = distance_meters(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
            if gap is not None and gap > GEOCODE_CACHE_NAME_MATCH_SPREAD_METERS:
                logger.info("Name cache match skipped: %d verified entries %.0f m apart", len(matches), gap)
                return None

    lat = sum(d["latitude"] for _i, d in matches) / len(matches)
    lon = sum(d["longitude"] for _i, d in matches) / len(matches)

    def _centre_gap(item):
        gap = distance_meters(item[1]["latitude"], item[1]["longitude"], lat, lon)
        return gap if gap is not None else 0.0

    return min(matches, key=_centre_gap)


def _label_evidence_pincodes(data: dict) -> set:
    """Pincodes this entry already has evidence for.

    `label_pincodes` is learned from deliveries, so an entry that was verified
    before it existed has none. For a VERIFIED entry (a person confirmed the
    pin) the pincode written in its own address text counts as evidence too.
    Spellings in address_normalized(_variants) cannot be used: normalize_address
    strips pincodes, so only the raw / formatted address still carries one.
    """
    pins = {str(pin) for pin in (data.get("label_pincodes") or []) if pin}
    if data.get("verified") is True:
        for field in ("address_raw", "formatted_address"):
            if pin := extract_pincode(data.get(field)):
                pins.add(pin)
        if data.get("pincode"):
            pins.add(str(data["pincode"]))
    return pins


def _result_from_cache(data: dict, address: str, *, outcome=None, normalized=None) -> dict:
    result = {field: data.get(field) for field in CACHED_RESULT_FIELDS}
    result["types"] = result.get("types") or []
    result["partial_match"] = bool(result.get("partial_match"))

    requested_pin = extract_pincode(address)
    cached_pin = result.get("pincode")
    label_pincodes = _label_evidence_pincodes(data)
    lookup_key = normalized or data.get("address_normalized") or ""
    precise = is_precise(loose_key(match_key(lookup_key)))
    if outcome == "fuzzy_hit":
        # A similar spelling needs prior label evidence for this pincode.
        result["pincode_match"] = not requested_pin or requested_pin in label_pincodes
    elif outcome == "exact_hit" and not precise:
        # Exact road-only text is safe only after this label pincode has been
        # seen on a delivery; building-level exact text does not nag ops.
        result["pincode_match"] = not requested_pin or requested_pin in label_pincodes
    elif outcome == "exact_hit":
        # Exact, building-level text is stronger evidence than a pincode
        # disagreement in an address label; do not create a review badge.
        result["pincode_match"] = True
    else:
        result["pincode_match"] = not (requested_pin and cached_pin and requested_pin != cached_pin)
    return result


def _linked_verified_owner(normalized, consignment_id, drs_id):
    """An edited parcel may still own a merged or memo-only spelling."""
    if not consignment_id or not drs_id:
        return None
    snap = get_fs_client().collection(ROUTING_COLLECTION).document(consignment_id).get()
    row = (snap.to_dict() or {}) if snap.exists else {}
    if row.get("drsId") != drs_id or normalize_address(row.get("receiverAddress") or "") != normalized:
        return None
    # A previously borrowed pin is not an exact owner. Recheck the current
    # spelling and postal evidence, including on executive edits.
    if row.get("geocode_source") == "cache_fuzzy" and not row.get("geocode_cache_owned"):
        return None
    owner = row.get("geocode_cache_id")
    hit = get_cache_entry(owner) or find_merged_keeper(owner)
    if hit and hit[1].get("verified") and not _conflicts(normalized, hit[1]):
        return hit
    return None


def get_cached_geocode_with_outcome(
    address: str,
    lookup_address: Optional[str] = None,
    include_cache_id: bool = False,
    match_names=None,
    landmark: Optional[str] = None,
    name_match: bool = False,
    *,
    strict: bool = False,
    consignment_id=None,
    drs_id=None,
    read_only=False,
) -> Tuple[Optional[dict], str]:
    """Return a cached result and its outcome: exact_hit, fuzzy_hit, miss or recheck.

    Fix 1 — `lookup_address` is the raw receiver address WITHOUT the receiver
    name prefix.  When provided, the cache lookup key is derived from
    `lookup_address` so that deliveries to the same building for different
    recipients (e.g. different employees at Shahi Exports) still get a hit.
    `address` (full geocode string) is only used to recompute
    `pincode_match` on a hit and is not used as the lookup key.

    If `lookup_address` is omitted the behaviour is identical to before.

    `name_match` (feature flag cacheNameMatch, read by the caller) adds one last
    try after exact and fuzzy miss: `_name_lookup` on `match_names`. It reports
    as a fuzzy_hit, and its spelling is NOT recorded as a variant of the entry.
    Off by default, so existing callers behave exactly as before.

    A lookup never saves the spelling on the entry it hit. A similarity match is
    a guess; saving it made every later lookup an "exact" hit that nothing
    re-checked, and hid that the pin was borrowed from another address.
    """
    key_str = lookup_address if lookup_address else address
    normalized = normalize_address(key_str)
    if not normalized:
        return None, "miss"

    hit = _verified_exact(normalized) if strict else _exact_lookup(normalized)
    if strict and not hit:
        hit = _linked_verified_owner(normalized, consignment_id, drs_id)
    if hit and _conflicts(normalized, hit[1]):
        hit = None
    outcome = "exact_hit"
    if not hit:
        # Reported as a fuzzy hit: the same label-pincode evidence is required,
        # and a correction does not move the served entry's pin.
        hit = _reordered_lookup(normalized, strict=strict)
        if hit is _AMBIGUOUS:
            # A weaker lookup can see only one owner and permanently attach
            # the spelling to it. Leave the choice to the next geocoding tier.
            return None, "miss"
        if not hit:
            hit = _fuzzy_lookup(normalized, strict=strict)
        outcome = "fuzzy_hit"
    if not hit and name_match:
        hit = _name_lookup(match_names, extract_pincode(address, key_str), landmark, normalized, strict=strict)
        if hit:
            logger.info("Name cache hit")
    if not hit:
        return None, "miss"

    if strict and outcome == "fuzzy_hit":
        # Fuzzy/name candidates come from a per-worker snapshot. Never use
        # stale coordinates from before an admin correction or revocation.
        hit = get_cache_entry(hit[0])
        if not hit or not hit[1].get("verified"):
            raise VerifiedPinConflict()
        if _conflicts(normalized, hit[1]) or _doors_conflict(normalized, hit[1].get("address_normalized") or ""):
            return None, "recheck"
    doc_id, data = hit
    result = _result_from_cache(data, address, outcome=outcome, normalized=normalized)
    if outcome == "fuzzy_hit" and not result["pincode_match"]:
        # Legacy verified entries sometimes have no PIN evidence at all.
        # A known disagreement must never teach the spelling or count a hit.
        if _label_evidence_pincodes(data):
            return None, "recheck"
    if read_only:
        return (result, outcome, doc_id) if include_cache_id else (result, outcome)
    try:
        _collection().document(doc_id).update({
            "hit_count": firestore.Increment(1),
            "last_hit_at": firestore.SERVER_TIMESTAMP,
        })
    except Exception:
        logger.exception("Geocode cache hit_count update failed")

    return (result, outcome, doc_id) if include_cache_id else (result, outcome)


def get_cached_geocode(
    address: str,
    lookup_address: Optional[str] = None,
) -> Optional[dict]:
    """Best-match lookup against verified cache entries, or None on a miss.

    This compatibility wrapper preserves the original public cache API. Save
    pipeline analytics use ``get_cached_geocode_with_outcome`` to distinguish
    exact and fuzzy reuse without changing any existing callers.
    """
    result, _outcome = get_cached_geocode_with_outcome(address, lookup_address)
    return result


def _docs_by_group(drs_memo_group: str):
    """Every geocode_cache doc tagged with this drs_memo_group - normally 0
    (first spelling of a new place) or 1 (every later spelling of a place the
    DRS memo already resolved earlier today reuses that same doc instead of
    writing its own).

    A doc has ONE creating group (scalar `drs_memo_group`) plus every group
    that has since written to it (`drs_memo_groups`). Two memo groups can
    normalise to the same cache key (e.g. "Unit 17A, 18/2A ..." and "Unit 17
    ..." both end up as "ambalipura sarjapura road ..."); the later group must
    not steal the doc's tag, or verifying the earlier group would verify
    nothing. Docs written before `drs_memo_groups` existed only have the
    scalar, which is still queried.
    """
    docs = {d.id: d for d in _collection().where("drs_memo_group", "==", drs_memo_group).stream()}
    for d in _collection().where("drs_memo_groups", "array_contains", drs_memo_group).stream():
        docs.setdefault(d.id, d)
    return list(docs.values())


def _label_pincodes(address: str, result: dict) -> list[str]:
    """Pincodes actually observed with this cache label.

    The Google result can have a locality pincode that is broader than the
    receiver's typed label. Keep both, but never invent a label pincode from
    normalization (which intentionally removes it).
    """
    pin = extract_pincode(address)
    values = {pin} if pin else set()
    if result and result.get("pincode"):
        values.add(str(result["pincode"]))
    return sorted(values)


def save_to_cache(
    address: str,
    geocode_result: dict,
    lookup_address: Optional[str] = None,
    source: str = "api",
    drs_memo_group: Optional[str] = None,
    match_names=None,
    landmark: Optional[str] = None,
    separate: bool = False,
) -> Optional[str]:
    """Persist a geocode result to the cache.

    Fix 1 — `lookup_address` is the raw receiver address WITHOUT the receiver
    name prefix.  When provided, both the Firestore document key and
    `address_normalized` are derived from `lookup_address` so that future
    consignments for different recipients at the same location can find this
    entry.  `address` (full geocode string sent to the API) is stored as
    `geocode_address_raw` for traceability.

    If `lookup_address` is omitted the behaviour is identical to before.

    `source` is "api" for a fresh Places result or "drs_memo" when the pin was
    reused from another consignment in the same DRS. `drs_memo_group` links
    all address variants that share one DRS-memo pin, so end-of-day
    verification can verify them together (see `verify_cache_group`).

    `match_names`/`landmark` (the label's building names, see
    address_match_names) let a new spelling of a known building join that
    building's verified entry instead of creating another (_same_building_nearby).
    """
    key_str = lookup_address if lookup_address else address
    normalized = normalize_address(key_str)
    if not normalized or not geocode_result:
        return None

    payload = {field: geocode_result.get(field) for field in CACHED_RESULT_FIELDS}
    payload["types"] = payload.get("types") or []
    payload["partial_match"] = bool(payload.get("partial_match"))
    payload.update({
        "address_raw":         address,     # full geocode string (address-only)
        "geocode_address_raw": address,     # alias kept for clarity
        "address_normalized":  normalized,  # Fix 1: keyed on location only
        "source": source,
        "updated_at": firestore.SERVER_TIMESTAMP,
    })
    label_pincodes = _label_pincodes(address, geocode_result)
    label_update = (
        {"label_pincodes": firestore.ArrayUnion(label_pincodes)}
        if label_pincodes else {}
    )
    # The group tag is NOT part of `payload`: an existing doc keeps its creating
    # group and only gains this one in `drs_memo_groups` (see _docs_by_group).
    group_update = (
        {"drs_memo_groups": firestore.ArrayUnion([drs_memo_group])} if drs_memo_group else {}
    )
    # A rejected fuzzy match must not rejoin its old owner by a second route
    # (memo sibling, Google place id or nearby building).
    if drs_memo_group and not separate:
        # Reuse a sibling entry the DRS memo already tagged with this same
        # group (see drs_memo.py & address_match.py::drs_match - it can
        # match two spellings that don't even look similar as text, e.g. via
        # a shared phone number) rather than writing yet another row keyed
        # on this spelling's own hash. The group is a cheaper, already-made
        # "same place" decision - this doesn't need to re-derive it from
        # text similarity, which is all cache_key()/_fuzzy_lookup() alone
        # could ever do.
        siblings = [doc for doc in _docs_by_group(drs_memo_group)
                    if not _conflicts(normalized, doc.to_dict() or {})]
        if len(siblings) == 1:
            # address_normalized/address_raw/geocode_address_raw are left
            # OUT of this update on purpose. A Firestore document's id is
            # fixed at creation - here, cache_key() of whichever spelling
            # this doc was FIRST written under - and can never change to
            # match a later spelling. Overwriting the scalar
            # address_normalized field to this spelling's text would make
            # it claim an id it doesn't actually have, so a later, ungrouped
            # write for that exact same text (see _exact_lookup/save below)
            # would compute cache_key() of it, find nothing at THAT id, and
            # wrongly create a duplicate doc instead of finding this one.
            # Only the array (which _exact_lookup also checks) is grown.
            sibling_data = siblings[0].to_dict()
            sibling_payload = {
                k: v for k, v in _update_payload(payload, sibling_data).items()
                if k not in ("address_normalized", "address_raw", "geocode_address_raw")
            }
            _refresh(siblings[0], siblings[0].reference, {
                **sibling_payload,
                **group_update,
                **label_update,
                **_expiry_fields(sibling_data),
                "address_normalized_variants": firestore.ArrayUnion([normalized]),
            })
            return siblings[0].id

    doc_ref = _collection().document(cache_key(normalized))
    # An existing entry keeps its ops verdict and hit count; only the geocode
    # payload is refreshed.
    existing = doc_ref.get()
    if existing.exists:
        existing_data = existing.to_dict()
        _refresh(existing, doc_ref, {
            **_update_payload(payload, existing_data), **group_update,
            **label_update, **_expiry_fields(existing_data),
        })
        _record_variant(doc_ref, normalized)
        return doc_ref.id

    # An entry with this exact normalized text may live under a DIFFERENT id: a
    # legacy auto-id doc from before entries were hash-keyed, or one written
    # under the spelling rules of its day. Update that one instead of adding a
    # second doc for the same text. (Any verified state, unlike _exact_lookup.)
    same_text = list(
        _collection()
        .where("address_normalized", "==", normalized)
        .limit(1)
        .stream()
    )
    if same_text:
        text_data = same_text[0].to_dict()
        text_payload = {
            k: v for k, v in _update_payload(payload, text_data).items()
            if k not in ("address_normalized", "address_raw", "geocode_address_raw")
        }
        _refresh(same_text[0], same_text[0].reference,
            {**text_payload, **group_update, **label_update,
             **_expiry_fields(text_data)}
        )
        _record_variant(same_text[0].reference, normalized)
        return same_text[0].id

    # This exact spelling has no doc of its own - but it may already be a
    # recorded VARIANT of another doc (absorbed there under a drs_memo_group
    # by an earlier write, possibly one this call has no group for - e.g. a
    # DRS-unaware preview geocode running after a grouped save already
    # claimed this text). That other doc's real id is whatever ITS first
    # spelling hashed to, which is never `cache_key(normalized)` for a
    # variant spelling - so without this check, every such write would
    # wrongly create a fresh duplicate here every single time.
    variant = _variant_owner(normalized)
    if variant:
        variant_data = variant.to_dict()
        sibling_payload = {
            k: v for k, v in _update_payload(payload, variant_data).items()
            if k not in ("address_normalized", "address_raw", "geocode_address_raw")
        }
        _refresh(variant, variant.reference,
            {**sibling_payload, **group_update, **label_update,
             **_expiry_fields(variant_data)}
        )
        _record_variant(variant.reference, normalized)
        return variant.id

    # Places occasionally returns several spellings for exactly the same
    # physical location. Avoid one cache doc per spelling when place-id and
    # coordinates agree; record this spelling as a variant of the owner.
    same_place = not separate and find_cache_entry_by_place_id_near(
        geocode_result.get("place_id"), geocode_result, normalized=normalized,
    )
    if same_place:
        existing_id, existing_data = same_place
        owner_ref = _collection().document(existing_id)
        owner_snapshot = owner_ref.get()
        existing_data = owner_snapshot.to_dict() or {}
        owner_payload = {
            key: value for key, value in _update_payload(payload, existing_data).items()
            if key not in ("address_normalized", "address_raw", "geocode_address_raw")
        }
        _refresh(owner_snapshot, owner_ref, {
            **owner_payload,
            **group_update,
            **label_update,
            **_expiry_fields(existing_data),
            "address_normalized_variants": firestore.ArrayUnion([normalized]),
        })
        return existing_id

    # A new spelling of a verified building ("INWARD DEPT, Ujjivan ..." next to
    # "Operations Department, Ujjivan ..."): add it as a variant of that entry.
    # The entry's pin and Google details are left as they are.
    # The correction API needs a distinct owner and undo snapshot. Only
    # explicit Address Review choices may link it to a nearby verified pin.
    same_building = not separate and source != "verified" and _same_building_nearby(
        match_names, landmark, geocode_result,
        extract_pincode(address, key_str), normalized, label=key_str,
    )
    if same_building:
        building_id, building_data = same_building
        _collection().document(building_id).update({
            **group_update,
            **label_update,
            **_expiry_fields(building_data),
            "address_normalized_variants": firestore.ArrayUnion([normalized]),
            "updated_at": firestore.SERVER_TIMESTAMP,
        })
        logger.info("New spelling joined a same-building entry")
        invalidate_snapshot()
        return building_id

    # create() (not set()): if another request wrote this same id after the
    # exists() check above, set() would replace that doc wholesale and reset its
    # verified flag and hit_count. create() refuses, and we refresh it instead.
    try:
        doc_ref.create({
            **payload,
            **({"drs_memo_group": drs_memo_group, "drs_memo_groups": [drs_memo_group]}
               if drs_memo_group else {}),
            "address_normalized_variants": [normalized],
            "label_pincodes": label_pincodes,
            "verified": False,
            "verified_by": None,
            "verified_at": None,
            "hit_count": 0,
            "created_at": firestore.SERVER_TIMESTAMP,
            **_expiry_fields(),
        })
        return doc_ref.id
    except AlreadyExists:
        raced = doc_ref.get()
        raced_data = raced.to_dict()
        _refresh(raced, doc_ref, {
            **_update_payload(payload, raced_data), **group_update,
            **label_update, **_expiry_fields(raced_data),
        })
        _record_variant(doc_ref, normalized)
        return doc_ref.id


def verify_cache_group(drs_memo_group: str, verified_by: str) -> int:
    """Mark every geocode_cache entry in one DRS-memo group as verified.

    For the end-of-DRS verification step: when an executive verifies one
    address, the other spellings of it seen in the same DRS (which reused its
    pin via the DRS memo) become servable too. Returns the number updated.
    """
    if not drs_memo_group:
        return 0
    docs = _docs_by_group(drs_memo_group)
    if not docs:
        return 0
    # A Firestore batch holds at most 500 writes; a large DRS (500+ places in
    # one group chain) must be committed in chunks or the whole verify fails.
    for start in range(0, len(docs), VERIFY_BATCH_SIZE):
        batch = get_fs_client().batch()
        for doc in docs[start:start + VERIFY_BATCH_SIZE]:
            batch.update(doc.reference, {
                "verified": True,
                "verified_by": verified_by,
                "verified_at": firestore.SERVER_TIMESTAMP,
                "expire_at": firestore.DELETE_FIELD,   # verified docs never expire
            })
        batch.commit()
    invalidate_snapshot()
    return len(docs)
