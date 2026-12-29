"""DRS address memo - reuse a pin for same-place consignments in one DRS.

Only verified entries are reusable across runs. The DRS memo also remembers
new and unverified addresses so similar parcels can share a lookup today.

Storage: ONE Firestore document per DRS,

    drs_address_memo/{drsId}
        drs_id, updated_at, expires_at       (TTL policy on expires_at)
        entries: {
          <entry_id>: {
            latitude, longitude, ...          same fields as geocode_cache
            match:  {match_address, match_key, phones, pincode, locality_words}
            source: exec_corrected | exec_accepted_cache | exec_accepted | global_cache | api
            variants:        [receiver.address strings that used this pin]
            consignment_ids: [...]
          }
        }

so a scan costs one document read. Entries are written with set(merge=True)
on distinct map keys, so concurrent scans in the same DRS do not clobber each
other.

Matching rules live in `app.services.address_match.drs_match`.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from google.cloud import firestore

from app.config import DRS_MEMO_COLLECTION, DRS_MEMO_TTL_DAYS
from app.db.clients import get_fs_client
from app.db.geocache import CACHED_RESULT_FIELDS, _result_from_cache
from app.services.address_match import drs_match
from app.services.geocoding import is_coarse_level
from app.services.service_area import local_pin

logger = logging.getLogger(__name__)

SOURCE_EXEC_CORRECTED = "exec_corrected"
SOURCE_EXEC_ACCEPTED = "exec_accepted"
# An executive accepted a pin the preview served from a VERIFIED cache entry.
# Outranks an accepted Places pin, so the first Google guess of a DRS cannot
# replace a verified pin for the same place.
SOURCE_EXEC_ACCEPTED_CACHE = "exec_accepted_cache"
SOURCE_GLOBAL_CACHE = "global_cache"
SOURCE_API = "api"

# Higher wins; a lower-priority source never overwrites a higher one.
_SOURCE_PRIORITY = {
    SOURCE_API: 0,
    SOURCE_EXEC_ACCEPTED: 2,
    SOURCE_EXEC_ACCEPTED_CACHE: 3,
    SOURCE_EXEC_CORRECTED: 4,
    SOURCE_GLOBAL_CACHE: 5,
}
_REASON_RANK = {"phone": 0, "exact": 1, "contained": 2, "fuzzy": 3}

MATCH_FIELDS = ("match_address", "match_key", "phones", "pincode", "locality_words")


def _doc(drs_id):
    return get_fs_client().collection(DRS_MEMO_COLLECTION).document(str(drs_id))


def group_id(drs_id, entry_id) -> str:
    """Links geocode_cache variant entries to one memo entry (EOD verification)."""
    return f"{drs_id}:{entry_id}"


def load_entries(drs_id) -> dict:
    snap = _doc(drs_id).get()
    if not snap.exists:
        return {}
    return (snap.to_dict() or {}).get("entries") or {}


def _usable_entry(entry):
    # An old automatic Places result may predate the city-centre guard.
    return local_pin(entry) and not (
        entry.get("source") in (SOURCE_API, SOURCE_EXEC_ACCEPTED) and is_coarse_level(entry)
    )


def find_match(entries: dict, info: dict, sources=None) -> Optional[Tuple[str, dict, str]]:
    """Best (entry_id, entry, reason) for `info`, or None.

    Verified entries win, then executive corrections. Within each tier: phone > exact > contained > fuzzy.
    """
    best = None
    for entry_id, entry in (entries or {}).items():
        source = entry.get("source")
        if sources and source not in sources:
            continue
        if not _usable_entry(entry):
            continue
        reason = drs_match(info, entry.get("match") or {})
        if not reason:
            continue
        rank = (-_SOURCE_PRIORITY.get(source, 0), _REASON_RANK.get(reason, 9))
        if best is None or rank < best[0]:
            best = (rank, entry_id, entry, reason)
    return (best[1], best[2], best[3]) if best else None


def result_from_entry(entry: dict, address: str) -> dict:
    """Same shape as a geocode_cache hit; pincode_match recomputed for `address`."""
    return _result_from_cache(entry, address)


def remember(drs_id, info: dict, result: dict, source: str, *,
             lookup_address: Optional[str] = None,
             consignment_id: Optional[str] = None,
             cache_id: Optional[str] = None,
             entries: Optional[dict] = None,
             doubt: Optional[dict] = None,
             _target_entry_id: Optional[str] = None) -> Optional[str]:
    """Store `result` as this consignment's memo entry. Returns the entry id.

    `entries` (already-loaded memo) avoids a second read; if omitted it is
    loaded. An entry is never downgraded (e.g. an API pin never replaces an
    executive correction) - in that case only variants/ids are appended.

    `doubt` ({"resolution": "MULTI_CANDIDATE", "candidates": [...]}) records that
    a pin needs review. Accepting an unchanged preview retains its warning.
    An explicit correction or verified cache hit clears the warning.

    `_target_entry_id` (internal, set by `reconcile`) writes into an
    already-matched entry instead of this address's own hash - used to
    upgrade a same-place entry found under a different spelling.
    """
    entry_id = _target_entry_id or (info or {}).get("entry_id")
    if not drs_id or not entry_id or not result:
        return None
    if not local_pin(result):
        return None

    if entries is None:
        entries = load_entries(drs_id)
    existing = entries.get(entry_id)
    if _usable_entry(existing) and _SOURCE_PRIORITY.get(existing.get("source"), 0) > _SOURCE_PRIORITY.get(source, 0):
        link(drs_id, entry_id, lookup_address=lookup_address,
             consignment_id=consignment_id, cache_id=cache_id)
        return entry_id

    entry = {field: result.get(field) for field in CACHED_RESULT_FIELDS}
    entry["types"] = entry.get("types") or []
    entry["partial_match"] = bool(entry.get("partial_match"))
    entry["match"] = {field: info.get(field) for field in MATCH_FIELDS}
    entry["source"] = source
    entry["doubt"] = doubt or None
    entry["updated_at"] = firestore.SERVER_TIMESTAMP
    if cache_id:
        entry["cache_id"] = cache_id
    if lookup_address:
        entry["variants"] = firestore.ArrayUnion([lookup_address])
    if consignment_id:
        entry["consignment_ids"] = firestore.ArrayUnion([consignment_id])

    _doc(drs_id).set({
        "drs_id": str(drs_id),
        "updated_at": firestore.SERVER_TIMESTAMP,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=DRS_MEMO_TTL_DAYS),
        "entries": {entry_id: entry},
    }, merge=True)
    return entry_id


def link(drs_id, entry_id, *, lookup_address=None, consignment_id=None, phones=None,
         cache_id=None) -> None:
    """Record that another consignment reused this entry's pin.

    `phones` (the new consignment's receiver phones) are added to the entry's
    match phones. Without this an entry only ever knew the FIRST consignment's
    phone, so a later consignment sharing a phone with a later member of the
    group could not be linked to it by the phone rule.
    """
    update = {}
    phones = [p for p in (phones or []) if p]
    if phones:
        update["match"] = {"phones": firestore.ArrayUnion(phones)}
    if lookup_address:
        update["variants"] = firestore.ArrayUnion([lookup_address])
    if consignment_id:
        update["consignment_ids"] = firestore.ArrayUnion([consignment_id])
    if cache_id:
        update["cache_id"] = cache_id
    if not update:
        return
    _doc(drs_id).set({
        "updated_at": firestore.SERVER_TIMESTAMP,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=DRS_MEMO_TTL_DAYS),
        "entries": {entry_id: update},
    }, merge=True)


def reconcile(drs_id, info: dict, result: dict, source: str, *,
              lookup_address: Optional[str] = None,
              consignment_id: Optional[str] = None,
              cache_id: Optional[str] = None,
              entries: Optional[dict] = None,
              doubt: Optional[dict] = None) -> Tuple[dict, Optional[str], Optional[dict]]:
    """Like `remember`, but runs `find_match` first so a pin that was NOT
    reached via `_geocode` (i.e. an executive-confirmed location, which
    skips `_geocode` entirely) can still merge with a same-place entry that
    exists under a different spelling.

    `remember` alone only merges on an exact `entry_id` hash collision
    (byte-identical normalized address text) - it never runs the
    phone/door-number/fuzzy rules in `drs_match`. Any caller that has not
    already run `find_match` immediately beforehand should use this instead.

    Returns (authoritative_result, entry_id, reused_entry) so a tied match retains its evidence:
      - if a same-place entry already exists and is at least as trustworthy
        as `source` (a new human correction beats an equal-rank one), that entry's own pin is returned (and `consignment_id`
        is linked to it) - callers should persist THIS result, not their
        own, so the saved row agrees with the rest of the group.
      - otherwise `result` is persisted (upgrading the matched entry in
        place if one was found, else stored as a new entry keyed on this
        address's own hash) and returned unchanged.
    """
    entry_id = (info or {}).get("entry_id")
    if not drs_id or not entry_id or not result:
        return result, None, None
    if not local_pin(result):
        return result, None, None

    if entries is None:
        entries = load_entries(drs_id)

    hit = find_match(entries, info)
    if hit:
        match_id, entry, _reason = hit
        existing_rank = _SOURCE_PRIORITY.get(entry.get("source"), 0)
        new_rank = _SOURCE_PRIORITY.get(source, 0)
        # A tie normally goes to the existing entry, EXCEPT for an explicit
        # human correction (a dragged pin): that must replace an earlier
        # correction of the same place, otherwise a second drag is silently
        # discarded and the old pin comes back on the next optimize.
        keep_existing = existing_rank > new_rank or (
            existing_rank == new_rank and source not in (SOURCE_EXEC_CORRECTED, SOURCE_GLOBAL_CACHE)
        )
        if keep_existing:
            # Existing entry is at least as trustworthy - reuse its pin
            # instead of drifting off on this consignment's own point.
            link(drs_id, match_id, lookup_address=lookup_address, consignment_id=consignment_id,
                 phones=(info or {}).get("phones"), cache_id=cache_id)
            return result_from_entry(entry, lookup_address or ""), match_id, entry
        # This source outranks the match - upgrade that SAME entry in
        # place (not a new one keyed on this address's own hash).
        remember(drs_id, info, result, source, lookup_address=lookup_address,
                 consignment_id=consignment_id, cache_id=cache_id,
                 entries=entries, doubt=doubt, _target_entry_id=match_id)
        return result, match_id, None

    # No existing entry for this place - fall back to hash-keyed remember.
    remember(drs_id, info, result, source, lookup_address=lookup_address,
             consignment_id=consignment_id, cache_id=cache_id, entries=entries, doubt=doubt)
    return result, entry_id, None
