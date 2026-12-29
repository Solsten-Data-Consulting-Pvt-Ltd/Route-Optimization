"""Save pipeline — port of the hermes-save Cloud Function."""

import json
import logging
import time
from datetime import datetime, timezone

import pygeohash as pgh

from app.config import GEOHASH_BUILDING_LEN, GEOHASH_LOCALITY_LEN, GOOGLE_MAPS_API_KEY
from app.db.bigquery import (
    deactivate_stale_routing_rows,
    fetch_rows_by_consignment_drs_pairs,
    merge_routing_rows,
)
from app.db.cache_metrics import write_drs_cache_metrics
from app.db.firestore import (
    get_consignments_by_id,
    set_routing_cache_metadata,
    set_routing_candidates,
    upsert_consignments_routing,
)
from app.db import drs_memo, feature_flags
from app.db.geocache import VerifiedPinConflict, get_cached_geocode_with_outcome, save_to_cache
from app.services.cache_verify import is_admin
from app.services import geocode_codes as codes
from app.services.address import (
    build_geocode_address,
    address_match_names,
    build_building_query,
    build_retry_address,
    extract_pincode,
    normalize_to_single_line,
)
from app.services.address_match import consignment_match_info
from app.services.service_area import local_coordinates, local_pin
from app.services.geocoding import (
    derive_exception_flag,
    derive_is_commercial,
    places_search_address,
    places_search_classified,
)

logger = logging.getLogger(__name__)


def build_row(drs_no, drs_id, driver_numeric_id, consignment_id, receiver_address, receiver_name,
              geocode_address_str, latitude, longitude, locality, area, geohash_exact, pincode,
              exception_flag, is_commercial, formatted_address=None, place_id=None, location_type=None,
              street_number=None, route_name=None, district=None, state=None, country_code=None,
              geocode_status="success", geocode_error=None,
              location_overridden=False, overridden_by=None, overridden_at=None,
              planned_latitude=None, planned_longitude=None,
              geocode_resolution=None, geocode_source=None):
    """Build one row dict for BigQuery/Firestore.

    geocode_resolution / geocode_source: the formal reason code and where the
    pin came from (app/services/geocode_codes.py). Always filled in, even with
    geocodeResolutionV2 off, so the distribution can be measured first.

    planned_latitude/planned_longitude are the FIRST point this consignment
    ever resolved to (auto-geocode or a very first manual placement) — the
    BigQuery MERGE (see db/bigquery.py's MERGE_SQL) deliberately excludes
    these two columns from its UPDATE branch, so whatever value is passed
    here is only ever actually stored once, on that first INSERT, and is
    silently ignored on every later save/correction. `latitude`/`longitude`
    above remain the CURRENT point, updated on every save as before.
    """
    return {
        "drsNo": drs_no,
        "drsId": drs_id,
        "driverNumericId": str(driver_numeric_id) if driver_numeric_id is not None else "0",
        "consignmentId": consignment_id,
        "receiverAddress": receiver_address,
        "receiverName": receiver_name,
        "geocode_address": geocode_address_str,
        "starting_address": "PENDING_OPTIMIZATION",
        "starting_latitude": 0.0,
        "starting_longitude": 0.0,
        "latitude": latitude,
        "longitude": longitude,
        "locality": locality or "UNKNOWN",
        "area": area or "UNKNOWN",
        "geohash_locality_loc": geohash_exact[:GEOHASH_LOCALITY_LEN] if geohash_exact else None,
        "geohash_building_loc": geohash_exact[:GEOHASH_BUILDING_LEN] if geohash_exact else None,
        "geohash_exact_loc": geohash_exact,
        "pincode": pincode,
        "exception_flag": exception_flag,
        "is_commercial": is_commercial,
        "formatted_address": formatted_address,
        "place_id": place_id,
        "location_type": location_type,
        "street_number": street_number,
        "route_name": route_name,
        "district": district,
        "state": state,
        "country_code": country_code,
        "geocode_status": geocode_status,
        "geocode_error": geocode_error,
        "locationOverridden": bool(location_overridden),
        "overriddenBy": overridden_by,
        "overriddenAt": overridden_at,
        "planned_latitude": planned_latitude,
        "planned_longitude": planned_longitude,
        "geocode_resolution": geocode_resolution,
        "geocode_source": geocode_source,
    }


def _failed_row(drs_no, drs_id, driver_numeric_id, consignment_id,
                receiver_address, receiver_name, geocode_address_str, reason,
                resolution=None):
    return build_row(
        drs_no, drs_id, driver_numeric_id, consignment_id,
        receiver_address, receiver_name, geocode_address_str,
        None, None, None, None, None, None,
        None, False,
        geocode_status="failed",
        geocode_error=reason,
        geocode_resolution=resolution,
        geocode_source=None,
    )


def _use_v2():
    """geocodeResolutionV2, read once per request. Any error counts as off."""
    try:
        return feature_flags.geocode_resolution_v2()
    except Exception:
        logger.exception("Feature flag lookup failed; geocodeResolutionV2 off")
        return False


def _use_name_match():
    """cacheNameMatch, read once per request. Any error counts as off."""
    try:
        return feature_flags.cache_name_match()
    except Exception:
        logger.exception("Feature flag lookup failed; cacheNameMatch off")
        return False


def _landmark_of(components):
    comps = components if isinstance(components, dict) else {}
    return str(comps.get("landmark") or "").strip() or None


def _components_of(receiver):
    """OCR address components on the consignment (3PL stores them as
    receiver.addressComponent; addressComponents accepted too)."""
    receiver = receiver or {}
    comp = receiver.get("addressComponent") or receiver.get("addressComponents")
    return comp if isinstance(comp, dict) else None


def _unpack_geocode(res):
    """Unpack modern or pre-cache-owner `_geocode` return values."""
    result, reason, code, outcome = res[:4]
    resolution, source = res[4] if len(res) > 4 and res[4] else (None, None)
    cache_id = res[5] if len(res) > 5 else ((result or {}).get("_cache_id"))
    return result, reason, code, outcome, resolution, source, cache_id


def _unpack_cache_lookup(res):
    """Cache lookup gained an id without breaking test/legacy call sites."""
    result, outcome = res[:2]
    if outcome == "fuzzy_hit" and result and result.get("pincode_match") is False and result.get("pincode"):
        return None, "recheck", None
    return result, outcome, (res[2] if len(res) > 2 else None)


def _cache_id(value):
    """A cache id is always a non-empty Firestore document-id string."""
    return value if isinstance(value, str) and value else None


def _pincode_resolution(result, default):
    """PINCODE_MISMATCH when the (recomputed) pincode_match is False."""
    if result and result.get("pincode_match") is False:
        return codes.PINCODE_MISMATCH
    return default


def _safe(fn, *args, **kwargs):
    """Run a cache/memo side effect; never let it fail the geocode."""
    try:
        return fn(*args, **kwargs)
    except Exception:
        logger.exception("%s failed", getattr(fn, "__name__", "side effect"))
        return None


_MEMO_KNOWN_GOOD_SOURCES = {
    drs_memo.SOURCE_EXEC_CORRECTED, drs_memo.SOURCE_EXEC_ACCEPTED_CACHE,
    drs_memo.SOURCE_GLOBAL_CACHE,
}


def _memo_doubt(resolution, candidates):
    if resolution in codes.REVIEW_RESOLUTIONS:
        return {"resolution": resolution, "candidates": _clean_candidates(candidates)}
    return None


def _memo_resolution(entry, result):
    """Sharing a point does not verify it. Preview and save use the same evidence."""
    if entry.get("source") in _MEMO_KNOWN_GOOD_SOURCES:
        return codes.KNOWN_GOOD
    doubt = entry.get("doubt") or {}
    if doubt.get("resolution") in codes.REVIEW_RESOLUTIONS:
        result["candidates"] = _clean_candidates(doubt.get("candidates"))
        return doubt["resolution"]
    return _pincode_resolution(result, codes.CONFIDENT)


def _memo_hit(drs_id, entry_id, entry, reason, address, lookup_address, consignment_id,
              corrected_tier=False, match_info=None):
    result = drs_memo.result_from_entry(entry, address)
    classification = (_memo_resolution(entry, result),
                      codes.SOURCE_MEMO_CORRECTED if corrected_tier else codes.SOURCE_MEMO)
    logger.info("DRS memo hit (%s, source=%s)", reason, entry.get("source"))
    # A scan may be cancelled or retaken. Only link spellings and phones on save.
    if not consignment_id:
        return result, None, None, "drs_hit", classification
    cache_id = entry.get("cache_id")
    _safe(drs_memo.link, drs_id, entry_id,
          lookup_address=lookup_address, consignment_id=consignment_id,
          phones=(match_info or {}).get("phones"))
    # A new spelling of this place: give it its own (unverified) geocode_cache
    # entry in the same group. It needs its own evidence to become verified.
    # Not for an entry that came straight from the verified cache: that place
    # already has a verified doc, and a second unverified doc for a mere
    # re-spelling of it is just a duplicate.
    if (lookup_address and lookup_address not in (entry.get("variants") or [])
            and entry.get("source") != drs_memo.SOURCE_GLOBAL_CACHE):
        saved_cache_id = _cache_id(_safe(
            save_to_cache, address, result, lookup_address=lookup_address,
            source="drs_memo", drs_memo_group=drs_memo.group_id(drs_id, entry_id),
        ))
        if saved_cache_id:
            cache_id = saved_cache_id
            _safe(drs_memo.link, drs_id, entry_id, cache_id=cache_id)
    if cache_id:
        result["_cache_id"] = cache_id
    return result, None, None, "drs_hit", classification


CONFLICT_MESSAGE = "Conflicting verified pins. Admin review required."


def _conflict_choices(conflict, address):
    # Never expose stored labels, phone numbers or cache IDs as suggestions.
    label = extract_pincode(address)
    return _clean_candidates([
        {"latitude": lat, "longitude": lon, "pincode": pin,
         "in_pincode": bool(label and pin == label)}
        for (lat, lon), pin in conflict.points.items() if local_coordinates(lat, lon)
    ])


def _cache_source(outcome):
    return codes.SOURCE_CACHE_EXACT if outcome == "exact_hit" else codes.SOURCE_CACHE_FUZZY


def _remember_verified(drs_id, info, result, address, cid, cache_id):
    # Replace any stale memo point, including an old executive correction.
    _safe(drs_memo.reconcile, drs_id, info, result, drs_memo.SOURCE_GLOBAL_CACHE,
          lookup_address=address, consignment_id=cid, cache_id=cache_id)


def _audit_pin(cid, drs_id, confirmed, reason, retained=None):
    logger.warning("%s", json.dumps({
        "event": "verified_pin_lock", "reason": reason, "consignmentId": cid,
        "drsId": drs_id, "actorId": confirmed.overriddenBy,
        "time": datetime.now(timezone.utc).isoformat(),
        "requested": [confirmed.latitude, confirmed.longitude],
        "retained": [retained["latitude"], retained["longitude"]] if retained else None,
    }))


def _geocode(address, lookup_address=None, drs_id=None, match_info=None,
             consignment_id=None, use_v2=False, retry_address=None, building_query=None,
             match_names=None, landmark=None, name_match=False, conflict_choices=None):
    """Resolve a pin. Order:

      1. verified address (including stored variants)
      2. DRS memo, executive-corrected entries
      3. DRS memo, any entry
      4. Places API

    Steps 2 and 3 run only when `drs_id` and `match_info` are given; without
    them the verified cache still takes precedence over Places.

    Fix 1 — `lookup_address` (receiver_address without name prefix) is
    forwarded to the cache functions so that the cache key is location-only.

    Returns (result, error_reason, error_code, cache_outcome,
    (resolution, source)) — the 5th value classifies every tier:

      1 verified cache         KNOWN_GOOD                     cache_exact / cache_fuzzy
      2 memo, corrected entry  KNOWN_GOOD                      memo_corrected
      3 memo, other entry      verified cache or original review state
      4 Places (+ v2 retry)    classify_places()               places / places_retry
      failure                  ZERO_RESULTS / SERVICE_ERROR    None

    `use_v2` (geocodeResolutionV2) enables the multi-candidate pick and the
    one `retry_address` retry; off, step 4 is today's places_search_address.
    """
    use_memo = bool(drs_id and match_info and match_info.get("entry_id"))
    memo_entries = {}
    if use_memo:
        try:
            memo_entries = drs_memo.load_entries(drs_id)
        except Exception:
            logger.exception("DRS memo read failed for drs=%s", drs_id)
            use_memo = False

    # Verified data outranks even a previously corrected DRS memo.
    try:
        cached, cache_outcome, cache_id = _unpack_cache_lookup(
            get_cached_geocode_with_outcome(
                address, lookup_address=lookup_address, include_cache_id=True, strict=True,
                consignment_id=consignment_id, drs_id=drs_id,
                match_names=match_names, landmark=landmark, name_match=name_match,
            )
        )
    except VerifiedPinConflict as conflict:
        if conflict_choices is not None:
            conflict_choices.extend(_conflict_choices(conflict, address) or [])
        return None, CONFLICT_MESSAGE, None, "conflict", (codes.MULTI_CANDIDATE, None)
    except Exception:
        # A transient read failure must not let a stale memo or Places
        # replace a verified point on a saved parcel. Preview can still warn.
        if consignment_id:
            raise
        logger.warning("Geocode cache read failed")
        cached = None
        cache_outcome = "cache_error"
        cache_id = None

    # A previously verified result may predate the service-area guard.
    if cached and not local_pin(cached):
        cached, cache_outcome, cache_id = None, "miss", None

    if cached:
        logger.info("Geocode cache hit")
        if use_memo and consignment_id:
            _remember_verified(drs_id, match_info, cached, lookup_address, consignment_id, cache_id)
        source = _cache_source(cache_outcome)
        if cache_id:
            cached["_cache_id"] = cache_id
        return cached, None, None, cache_outcome, (codes.KNOWN_GOOD, source)

    # Never recover a rejected verified loan through the same DRS memo,
    # including the second read after Places returns.
    if cache_outcome == "recheck":
        use_memo = False
    # Memo ranking is shared by previews, new saves and reconciliation.
    if use_memo:
        hit = drs_memo.find_match(memo_entries, match_info)
        if hit:
            return _memo_hit(drs_id, *hit, address, lookup_address, consignment_id,
                             corrected_tier=hit[1].get("source") == drs_memo.SOURCE_EXEC_CORRECTED,
                             match_info=match_info)

    # 4. Places. Flag off -> exactly today's call and pick.
    if use_v2:
        geocode_result, error_reason, error_code, resolution, source = places_search_classified(
            address, use_v2=True, retry_address=retry_address, building_query=building_query,
            match_names=match_names,
        )
    else:
        geocode_result, error_reason, error_code = places_search_address(address)
        resolution = (_pincode_resolution(geocode_result, codes.CONFIDENT) if geocode_result
                      else codes.resolution_for_error(error_code))
        source = codes.SOURCE_PLACES if geocode_result else None

    if geocode_result and consignment_id:
        # A pre-save preview with no consignment remains side-effect-free.
        # Every real save, including a consignment that has not yet been put
        # in a DRS, receives an owner cache id for routing/audit purposes.
        if use_memo:
            # Another worker may have stored the same-place memo while this
            # request was waiting on Places. Re-read before creating a cache
            # entry, then reuse that authoritative pin rather than racing it.
            try:
                latest_entries = drs_memo.load_entries(drs_id)
                late_hit = drs_memo.find_match(latest_entries, match_info)
            except Exception:
                logger.exception("DRS memo recheck failed for drs=%s", drs_id)
                late_hit = None
            if late_hit:
                return _memo_hit(drs_id, *late_hit, address, lookup_address,
                                 consignment_id, match_info=match_info)
            group = drs_memo.group_id(drs_id, match_info["entry_id"])
            try:
                cache_id = _cache_id(save_to_cache(
                    address, geocode_result, lookup_address=lookup_address,
                    drs_memo_group=group, match_names=match_names, landmark=landmark,
                ))
            except Exception:
                logger.warning("Geocode cache write failed")
                cache_id = None
            doubt = _memo_doubt(resolution, geocode_result.get("candidates"))
            _safe(drs_memo.remember, drs_id, match_info, geocode_result, drs_memo.SOURCE_API,
                  lookup_address=lookup_address, consignment_id=consignment_id,
                  cache_id=cache_id, entries=memo_entries, doubt=doubt)
        else:
            try:
                cache_id = _cache_id(save_to_cache(
                    address, geocode_result, lookup_address=lookup_address,
                    match_names=match_names, landmark=landmark,
                    separate=cache_outcome == "recheck",
                ))
            except Exception:
                logger.warning("Geocode cache write failed")
                cache_id = None

    if geocode_result and cache_id:
        geocode_result["_cache_id"] = cache_id
    return geocode_result, error_reason, error_code, cache_outcome, (resolution, source)


def _preview_match_context(receiver_address, drs_id, consignment_id):
    """(drs_id, match_info) for a scan preview — see _preview_context."""
    drs, info, _components = _preview_context(receiver_address, drs_id, consignment_id)
    return drs, info


def _preview_context(receiver_address, drs_id, consignment_id,
                     address_components=None, receiver_phone=None):
    """(drs_id, match_info, address_components) for a scan preview.

    With a consignmentId the consignment document supplies receiver.phone,
    receiver.fullAddress and addressComponent (and drsId, if not given). With
    only a drsId, use the current scan's address, OCR parts and optional phone
    with the same matching rules as save. With neither, skip the DRS memo.
    """
    if consignment_id:
        try:
            docs, _missing = get_consignments_by_id([consignment_id])
        except Exception:
            logger.exception("Preview: consignment lookup failed for %s", consignment_id)
            docs = []
        if docs:
            data = docs[0].to_dict() or {}
            drs_id = (drs_id or str(data.get("drsId") or "").strip()
                      or str(data.get("drsNo") or "").strip() or None)
            receiver = data.get("receiver") or {}
            return drs_id, consignment_match_info(receiver), _components_of(receiver)
    if drs_id:
        return drs_id, consignment_match_info({
            "address": receiver_address,
            "addressComponents": address_components,
            "phone": receiver_phone,
        }), None
    return None, None, None


def preview_geocode(receiver_name, receiver_address, drs_id=None, consignment_id=None,
                    address_components=None, receiver_phone=None):
    """Cache-first, Places-on-miss lookup with no BigQuery/Firestore
    consignments_routing side effects — used to show a pin before a
    consignment is saved.

    Normalises and builds the address exactly like save_consignments_pipeline's
    per-row geocode step. An unsaved scan can read the DRS memo but cannot
    add a new pin or link a spelling to the memo before Save Delivery.

    The response carries the classification (resolution, source, pincode) so
    the executive's accepted pin can send it back with the save. Doubtful
    pins (MULTI_CANDIDATE, PINCODE_MISMATCH) stay status "success"; only
    ZERO_RESULTS / SERVICE_ERROR / MISSING_ADDRESS come back "failed".
    """
    receiver_name = normalize_to_single_line(str(receiver_name or ""))
    receiver_address = normalize_to_single_line(str(receiver_address or ""))

    if not receiver_address:
        return {"status": "failed", "error": "Receiver address is missing.",
                "resolution": codes.MISSING_ADDRESS}

    geocode_address_str = build_geocode_address(receiver_name, receiver_address)

    memo_drs_id, match_info, doc_components = _preview_context(
        receiver_address, (drs_id or "").strip() or None, (consignment_id or "").strip() or None,
        address_components=address_components, receiver_phone=receiver_phone,
    )

    use_v2 = _use_v2()
    retry_address = (
        build_retry_address(receiver_address, address_components or doc_components)
        if use_v2 else None
    )

    geocode_result, error_reason, error_code, _cache_outcome, resolution, source, _cache_id = _unpack_geocode(
        _geocode(
            geocode_address_str, lookup_address=receiver_address or None,
            drs_id=memo_drs_id, match_info=match_info, consignment_id=consignment_id or None,
            use_v2=use_v2, retry_address=retry_address,
            building_query=build_building_query(address_components or doc_components),
            match_names=address_match_names(address_components or doc_components, receiver_address),
            landmark=_landmark_of(address_components or doc_components),
            name_match=_use_name_match(),
        )
    )

    if geocode_result is None:
        return {"status": "failed", "error": error_reason,
                "resolution": resolution or codes.resolution_for_error(error_code)}

    return {
        "status": "success",
        "latitude": geocode_result["latitude"],
        "longitude": geocode_result["longitude"],
        "formatted_address": geocode_result.get("formatted_address"),
        "exception_flag": None if resolution == codes.KNOWN_GOOD else derive_exception_flag(geocode_result),
        "resolution": resolution or codes.CONFIDENT,
        "source": source,
        "pincode": geocode_result.get("pincode"),
        # The places Google offered, only for a doubtful pin — 3PL sends
        # them back with the accepted pin so admin reviews the same set.
        "candidates": _review_candidates(
            use_v2, resolution, geocode_result.get("candidates"),
        ) or [],
    }


def _new_drs_cache_counts(drs_no):
    return {
        "drsNo": drs_no,
        "consignmentsProcessed": 0,
        "invalidAddresses": 0,
        "cacheLookups": 0,
        "exactHits": 0,
        "fuzzyHits": 0,
        "drsHits": 0,
        "misses": 0,
        "cacheErrors": 0,
        "apiCalls": 0,
        "apiFailures": 0,
    }


# Where an automated pin came from. A plain acceptance keeps the one the
# preview reported (it is sent back with the save), so "accepted, not moved"
# never hides whether the pin was Google's, the saved pin's or the DRS memo's.
_AUTOMATED_SOURCES = {
    codes.SOURCE_PLACES, codes.SOURCE_PLACES_RETRY,
    codes.SOURCE_CACHE_EXACT, codes.SOURCE_CACHE_FUZZY,
    codes.SOURCE_MEMO, codes.SOURCE_MEMO_CORRECTED,
}


def _confirmed_classification(confirmed):
    """(resolution, source) for an executive/admin-confirmed location.

      corrected=True                -> KNOWN_GOOD, "confirmed" (or "admin")
      accepted verified cache pin   -> KNOWN_GOOD, original cache source
      corrected=False + resolution  -> that resolution; source stays the
                                       preview's own (places, cache_exact, ...)
                                       (an accepted MULTI_CANDIDATE stays doubtful)
      corrected=False, no usable source sent -> "preview" (older app builds)
      corrected=False, none sent    -> CONFIDENT, "preview" (older app builds)
    """
    sent_source = confirmed.source or ""
    if sent_source == codes.SOURCE_ADMIN:
        source = codes.SOURCE_ADMIN
    elif confirmed.corrected:
        source = codes.SOURCE_CONFIRMED
    elif sent_source in _AUTOMATED_SOURCES:
        source = sent_source
    else:
        source = codes.SOURCE_PREVIEW
    if confirmed.corrected or source in (codes.SOURCE_CACHE_EXACT, codes.SOURCE_CACHE_FUZZY):
        return codes.KNOWN_GOOD, source
    sent = (confirmed.resolution or "").strip()
    if sent in codes.RESOLUTIONS and sent not in codes.FAILED_RESOLUTIONS:
        return sent, source
    return codes.CONFIDENT, source


_CANDIDATE_TEXT_FIELDS = ("name", "formatted_address", "pincode", "place_id")


def _clean_candidates(candidates):
    """Candidates sent back by 3PL with an accepted preview pin: at most 5,
    numeric coordinates, short strings only. Anything malformed is dropped."""
    cleaned = []
    for c in (candidates or [])[:5]:
        if not isinstance(c, dict):
            continue
        lat, lng = c.get("latitude"), c.get("longitude")
        if not local_coordinates(lat, lng):
            continue
        item = {"latitude": float(lat), "longitude": float(lng),
                "in_pincode": bool(c.get("in_pincode"))}
        for key in _CANDIDATE_TEXT_FIELDS:
            value = c.get(key)
            item[key] = str(value)[:300] if isinstance(value, (str, int)) and str(value) else None
        cleaned.append(item)
    return cleaned or None


def _review_candidates(use_v2, resolution, candidates):
    """Only doubtful pins keep a candidate list; anything else clears it."""
    if use_v2 and resolution in codes.REVIEW_RESOLUTIONS and candidates:
        return candidates
    return None


def _dedupe(consignment_ids):
    seen = set()
    deduped = []
    for cid in consignment_ids:
        if cid and cid not in seen:
            seen.add(cid)
            deduped.append(cid)
    return deduped


def save_consignments_pipeline(consignment_ids, confirmed_locations=None):
    """Fetch specific consignments by ID, geocode each, and insert-or-update
    (merge) them into BigQuery.

    Does NOT look up drs_starting_point here — that data may not exist yet at
    save-time (it's set later, before/during run_sorting). starting_* fields
    are written as placeholders and get filled in properly during route
    optimization.

    Geocoding strategy (simplified, no fallback):
      - `geocode_address_str` is the combined "ReceiverName, ReceiverAddress"
        string built by `build_geocode_address` (or whichever of the two
        exists). This SAME string is both what gets sent to the Google Places
        API and what gets persisted as the `geocode_address` column — there is
        no separate fallback query to receiverAddress alone, since the combined
        string consistently resolves better/more precise lat/lon (e.g. it can
        disambiguate apartment/unit-level matches that a bare street address
        can't).

    `confirmed_locations` (optional) maps consignmentId -> ConfirmedLocation.
    Submitted points skip Places but must respect verified addresses.

    Returns a summary dict including a `failures` list of
    {consignmentId, reason} so the frontend can show exactly which
    consignments failed and why (e.g. bad/unresolvable address, or not found).
    """
    if not GOOGLE_MAPS_API_KEY:
        raise RuntimeError("GOOGLE_MAPS_API_KEY environment variable is not set.")

    start_dt = datetime.now(timezone.utc)
    start_perf = time.perf_counter()
    logger.info(
        "save_consignments_pipeline started at %s for %d requested consignment id(s)",
        start_dt.isoformat(), len(consignment_ids),
    )

    use_v2 = _use_v2()
    use_name_match = _use_name_match()
    deduped_ids = _dedupe(consignment_ids)
    docs, not_found_ids = get_consignments_by_id(deduped_ids)

    rows_to_merge = []
    # consignmentId -> places Google offered for a doubtful pin (or None to
    # clear). Written to Firestore after the routing upsert below.
    candidates_by_cid = {}
    # Firestore-only ownership metadata. This must be written before the
    # ordinary routing upsert, because it reads the previous source to retain
    # what a human correction replaced.
    cache_metadata_by_cid = {}
    cache_metrics_by_drs = {}
    failures = [
        {"consignmentId": cid, "reason": "Consignment not found."}
        for cid in not_found_ids
    ]
    saved_count = 0

    for doc in docs:
        data = doc.to_dict() or {}
        consignment_id = data.get("consignmentId") or doc.id
        receiver = data.get("receiver") or {}

        receiver_name = normalize_to_single_line(str(receiver.get("name") or ""))
        receiver_address = normalize_to_single_line(str(receiver.get("address") or ""))

        drs_no = str(data.get("drsNo") or "").strip()
        drs_id = str(data.get("drsId") or "").strip()
        driver_numeric_id = data.get("driverNumericId")
        metric_drs_id = drs_id or "UNKNOWN"
        drs_metrics = cache_metrics_by_drs.setdefault(
            metric_drs_id, _new_drs_cache_counts(drs_no)
        )
        drs_metrics["consignmentsProcessed"] += 1
        memo_drs_id = drs_id or drs_no or None
        match_info = consignment_match_info(receiver)

        geocode_address_str = build_geocode_address(receiver_name, receiver_address)

        if not geocode_address_str:
            drs_metrics["invalidAddresses"] += 1
            reason = "Receiver address is missing."
            failures.append({"consignmentId": consignment_id, "reason": reason})
            rows_to_merge.append(_failed_row(
                drs_no, drs_id, driver_numeric_id, consignment_id,
                receiver_address, receiver_name, geocode_address_str,
                codes.message_for(codes.MISSING_ADDRESS) if use_v2 else reason,
                resolution=codes.MISSING_ADDRESS,
            ))
            candidates_by_cid[consignment_id] = None
            continue

        confirmed = (confirmed_locations or {}).get(consignment_id)

        protected = None
        conflict = False
        conflict_choices = []
        recheck = False
        if confirmed and confirmed.source == codes.SOURCE_ADMIN:
            # Only the authenticated admin handler supplies this provenance.
            if not confirmed.corrected or not is_admin(confirmed.overriddenBy):
                confirmed = confirmed.model_copy(update={"source": None})
        if confirmed and confirmed.source != codes.SOURCE_ADMIN:
            # Includes accepted previews, retries and each member of bulk saves.
            # On a failed read let the pipeline retry, never teach either cache.
            try:
                protected, outcome, owner = _unpack_cache_lookup(get_cached_geocode_with_outcome(
                    geocode_address_str, lookup_address=receiver_address or None,
                    include_cache_id=True, strict=True, read_only=True, name_match=use_name_match,
                    consignment_id=consignment_id, drs_id=drs_id,
                    match_names=address_match_names(_components_of(receiver), receiver_address),
                    landmark=_landmark_of(_components_of(receiver)),
                ))
            except VerifiedPinConflict as error:
                _audit_pin(consignment_id, drs_id, confirmed, "conflicting_verified_addresses")
                conflict_choices = _conflict_choices(error, geocode_address_str) or []
                conflict = True
            if protected and not local_pin(protected):
                protected = None
            if not protected and not conflict:
                recheck = outcome == "recheck"
                if recheck:
                    memo_drs_id = None
                # A Places preview already paid for the recheck. Accept that
                # point with its review status, never as a verified cache hit.
                places_preview = (
                    confirmed.source in (codes.SOURCE_PLACES, codes.SOURCE_PLACES_RETRY)
                    and confirmed.resolution in (codes.CONFIDENT, codes.MULTI_CANDIDATE, codes.PINCODE_MISMATCH)
                )
                if not confirmed.corrected and (
                    confirmed.source == codes.SOURCE_CACHE_FUZZY or (recheck and not places_preview)
                ):
                    confirmed = None

        if (confirmed and not protected and not conflict
                and not local_coordinates(confirmed.latitude, confirmed.longitude)):
            # Older clients can submit stale previews. Reject before teaching
            # either cache and use the existing manual-pin recovery flow.
            reason = "Pin outside the Bengaluru service area. Place a local pin."
            failures.append({"consignmentId": consignment_id, "reason": reason})
            rows_to_merge.append(_failed_row(
                drs_no, drs_id, driver_numeric_id, consignment_id,
                receiver_address, receiver_name, geocode_address_str, reason,
                resolution=codes.ZERO_RESULTS,
            ))
            candidates_by_cid[consignment_id] = None
            continue

        if conflict:
            confirmed = None
            geocode_result, error_reason, resolution = None, CONFLICT_MESSAGE, codes.MULTI_CANDIDATE
            source = cache_id = None
        elif protected:
            if (confirmed.latitude, confirmed.longitude) != (protected["latitude"], protected["longitude"]):
                _audit_pin(consignment_id, drs_id, confirmed, "retained_verified_pin", protected)
            confirmed = None  # no override metadata, proposed candidates or cache write
            geocode_result, error_reason, cache_id = protected, None, owner
            resolution, source = codes.KNOWN_GOOD, _cache_source(outcome)
            if memo_drs_id:
                _remember_verified(memo_drs_id, match_info, protected, receiver_address, consignment_id, owner)
        elif confirmed:
            geocode_result = {
                "latitude": confirmed.latitude,
                "longitude": confirmed.longitude,
                "formatted_address": confirmed.formatted_address,
            }
            if use_v2 and confirmed.pincode:
                # The accepted preview's pincode, so the row isn't blank.
                geocode_result["pincode"] = confirmed.pincode
            error_reason = None
            _memo_entry_id = None
            resolution, source = _confirmed_classification(confirmed)
            cache_id = None
            logger.info(
                "Using executive-confirmed location for consignment %s (corrected=%s)",
                consignment_id, confirmed.corrected,
            )
            # Reuse stronger same-DRS evidence for an unverified address.
            confirmed_source = (
                drs_memo.SOURCE_EXEC_CORRECTED if confirmed.corrected
                else drs_memo.SOURCE_EXEC_ACCEPTED
            )
            # An accepted pin that the preview served from the verified cache
            # ranks above an accepted Places pin in the memo, so an earlier
            # Google guess for this place cannot replace it. The global cache
            # itself still gets `confirmed_source` (unchanged).
            memo_source = (
                drs_memo.SOURCE_EXEC_ACCEPTED_CACHE
                if not confirmed.corrected
                and source in (codes.SOURCE_CACHE_EXACT, codes.SOURCE_CACHE_FUZZY)
                else confirmed_source
            )
            # Building names on the label, so a new spelling of a known
            # building joins its cache entry (save_to_cache, B12).
            confirmed_names = address_match_names(_components_of(receiver), receiver_address)
            confirmed_landmark = _landmark_of(_components_of(receiver))
            # An authenticated admin can supersede even a verified memo.
            if source == codes.SOURCE_ADMIN:
                memo_source = drs_memo.SOURCE_GLOBAL_CACHE
            if memo_drs_id:
                geocode_result, _memo_entry_id, reused_entry = _safe(
                    drs_memo.reconcile, memo_drs_id, match_info, geocode_result,
                    memo_source,
                    doubt=_memo_doubt(resolution, confirmed.candidates),
                    lookup_address=receiver_address or None,
                    consignment_id=consignment_id,
                ) or (geocode_result, None, None)
                if reused_entry is not None:
                    # A verified memo may own a different spelling. Do not
                    # attribute its pin or teach it as an executive move.
                    if confirmed.corrected:
                        _audit_pin(consignment_id, drs_id, confirmed, "retained_memo_pin", geocode_result)
                        confirmed = None
                        confirmed_source = "drs_memo"
                        source = codes.SOURCE_MEMO
                    inherited = _memo_resolution(reused_entry, geocode_result)
                    # A legacy memo with no warning must not erase a fresh one.
                    if inherited != codes.CONFIDENT or resolution not in codes.REVIEW_RESOLUTIONS:
                        resolution = inherited
                    if source in _AUTOMATED_SOURCES:
                        # The saved pin is now the memo's, not the one the
                        # preview showed, so say so.
                        source = codes.SOURCE_MEMO
                # Feed this spelling into geocode_cache too - same as the
                # auto-geocode path already does (see _geocode's step 4 and
                # _memo_hit) - so a confirmed/corrected save also teaches the
                # global cache instead of only ever updating the DRS memo.
                # save_to_cache() is idempotent per normalized address text
                # (its Firestore doc id is a hash of that text), so this is
                # safe to call unconditionally - it updates the existing row
                # if this exact spelling was already cached, never doubles it.
                if _memo_entry_id:
                    cache_id = _cache_id(_safe(
                        save_to_cache, geocode_address_str, geocode_result,
                        lookup_address=receiver_address or None,
                        source=confirmed_source,
                        drs_memo_group=drs_memo.group_id(memo_drs_id, _memo_entry_id),
                        match_names=confirmed_names, landmark=confirmed_landmark,
                    ))
            # A human-confirmed pin owns a cache record even outside a DRS.
            # The no-group write is safe and makes later correction/restore
            # actions address a stable cache id.
            if not cache_id:
                cache_id = _cache_id(_safe(
                    save_to_cache, geocode_address_str, geocode_result,
                    lookup_address=receiver_address or None,
                    source=confirmed_source,
                    match_names=confirmed_names, landmark=confirmed_landmark,
                    separate=recheck,
                ))
            if cache_id and memo_drs_id and _memo_entry_id:
                _safe(drs_memo.link, memo_drs_id, _memo_entry_id, cache_id=cache_id)
        else:
            geocode_result, error_reason, error_code, cache_outcome, resolution, source, cache_id = \
                _unpack_geocode(_geocode(
                    geocode_address_str,
                    lookup_address=receiver_address or None,
                    drs_id=memo_drs_id,
                    match_info=match_info,
                    consignment_id=consignment_id,
                    conflict_choices=conflict_choices,
                    use_v2=use_v2,
                    retry_address=(
                        build_retry_address(receiver_address, _components_of(receiver))
                        if use_v2 else None
                    ),
                    building_query=build_building_query(_components_of(receiver)),
                    match_names=address_match_names(_components_of(receiver), receiver_address),
                    landmark=_landmark_of(_components_of(receiver)),
                    name_match=use_name_match,
                ))
            if geocode_result is None and not resolution:
                resolution = codes.resolution_for_error(error_code)
            drs_metrics["cacheLookups"] += 1
            if cache_outcome == "exact_hit":
                drs_metrics["exactHits"] += 1
            elif cache_outcome == "fuzzy_hit":
                drs_metrics["fuzzyHits"] += 1
            elif cache_outcome == "drs_hit":
                drs_metrics["drsHits"] += 1
            elif cache_outcome in ("miss", "recheck"):
                drs_metrics["misses"] += 1
            else:
                drs_metrics["cacheErrors"] += 1

            if cache_outcome not in ("exact_hit", "fuzzy_hit", "drs_hit", "conflict"):
                drs_metrics["apiCalls"] += 1
        # Places Google offered for this pin: from the accepted preview
        # (confirmed, not moved) or from this save's own Places call. Kept
        # only for a doubtful pin; a corrected/verified pin clears the list.
        if confirmed:
            row_candidates = None if confirmed.corrected else (
                geocode_result.get("candidates") or _clean_candidates(confirmed.candidates)
            )
        else:
            row_candidates = (geocode_result or {}).get("candidates")
        candidates_by_cid[consignment_id] = conflict_choices or _review_candidates(use_v2, resolution, row_candidates)

        geocode_error = error_reason
        geocode_status = codes.status_for(geocode_result, resolution, use_v2)

        if geocode_result is None:
            drs_metrics["apiFailures"] += 1
            logger.warning("Geocoding failed for a consignment")
            # failures[].reason keeps today's strings (3PL save-result handling);
            # only the routing row's geocode_error switches to the standard text.
            failures.append({"consignmentId": consignment_id, "reason": geocode_error})
            rows_to_merge.append(_failed_row(
                drs_no, drs_id, driver_numeric_id, consignment_id,
                receiver_address, receiver_name, geocode_address_str,
                codes.message_for(resolution) if use_v2 and resolution != codes.MULTI_CANDIDATE else geocode_error,
                resolution=resolution,
            ))
            continue

        if cache_id:
            cache_metadata_by_cid[consignment_id] = {
                "cache_id": cache_id,
                "person_corrected": bool(confirmed and confirmed.corrected),
                "owned": False,
            }

        exception_flag = None if resolution == codes.KNOWN_GOOD else derive_exception_flag(geocode_result)
        if use_v2:
            if resolution == codes.PINCODE_MISMATCH:
                exception_flag = "PINCODE_MISMATCH"
            geocode_error = (
                codes.message_for(
                    resolution,
                    found=geocode_result.get("pincode"),
                    given=extract_pincode(geocode_address_str) or match_info.get("pincode"),
                )
                if geocode_status == codes.STATUS_NEEDS_REVIEW else None
            )

        geohash_exact = pgh.encode(
            geocode_result["latitude"], geocode_result["longitude"], precision=8
        )

        rows_to_merge.append(build_row(
            drs_no, drs_id, driver_numeric_id, consignment_id,
            receiver_address, receiver_name, geocode_address_str,
            geocode_result["latitude"], geocode_result["longitude"],
            geocode_result.get("locality"), geocode_result.get("area"),
            geohash_exact, geocode_result.get("pincode"),
            exception_flag,
            derive_is_commercial(geocode_result),
            formatted_address=geocode_result.get("formatted_address"),
            place_id=geocode_result.get("place_id"),
            location_type=geocode_result.get("location_type"),
            street_number=geocode_result.get("street_number"),
            route_name=geocode_result.get("route_name"),
            district=geocode_result.get("district"),
            state=geocode_result.get("state"),
            country_code=geocode_result.get("country_code"),
            geocode_status=geocode_status,
            geocode_error=geocode_error,
            location_overridden=bool(confirmed and confirmed.corrected),
            overridden_by=confirmed.overriddenBy if confirmed and confirmed.corrected else None,
            overridden_at=datetime.now(timezone.utc) if confirmed and confirmed.corrected else None,
            # Whatever this save resolved to, in case this turns out to be
            # this consignment's first-ever row (see build_row's docstring)
            # — ignored by the MERGE on every subsequent save.
            planned_latitude=geocode_result["latitude"],
            planned_longitude=geocode_result["longitude"],
            geocode_resolution=resolution,
            geocode_source=source,
        ))
        saved_count += 1

    if rows_to_merge:
        merge_routing_rows(rows_to_merge)
        # (consignmentId, drsNo) pairs actually just merged — used to scope
        # both the stale-row cleanup and the Firestore read-back to exactly
        # this save, never every DRS this consignmentId has ever touched.
        # See fetch_rows_by_consignment_drs_pairs' docstring for why an
        # unscoped-by-drsNo read-back silently corrupted Firestore whenever
        # a consignment had been reassigned/redelivered to more than one DRS.
        saved_pairs = [(r["consignmentId"], r["drsNo"]) for r in rows_to_merge]
        try:
            deactivate_stale_routing_rows(saved_pairs)
        except Exception:
            # Best-effort cleanup only — must never fail a save that has
            # already succeeded. Worst case, a stale row is left active and
            # gets cleaned up on this consignment's next save instead.
            logger.exception("Failed to deactivate stale routing rows")
        bq_rows = fetch_rows_by_consignment_drs_pairs(saved_pairs)
        try:
            set_routing_cache_metadata(
                {cid: item for cid, item in cache_metadata_by_cid.items()
                 if cid in {saved_cid for saved_cid, _drs in saved_pairs}}
            )
        except Exception:
            # Ownership metadata enriches cache management only; the route
            # save itself has already completed in BigQuery.
            logger.exception("Failed to store geocode cache ownership metadata")
        upsert_consignments_routing(bq_rows)
        try:
            saved_ids = {cid for cid, _drs in saved_pairs}
            set_routing_candidates(
                {cid: c for cid, c in candidates_by_cid.items() if cid in saved_ids}
            )
        except Exception:
            # Review context only — never fail a save that already succeeded.
            logger.exception("Failed to store geocode candidates")

    try:
        write_drs_cache_metrics(cache_metrics_by_drs, start_dt)
    except Exception:
        # Analytics must never make the customer-facing save operation fail.
        logger.exception("Failed to write DRS cache metrics")

    end_dt = datetime.now(timezone.utc)
    duration_seconds = round(time.perf_counter() - start_perf, 3)
    logger.info(
        "save_consignments_pipeline finished at %s (duration: %.3fs) - "
        "saved=%d failed=%d synced_rows=%d",
        end_dt.isoformat(), duration_seconds, saved_count, len(failures), len(rows_to_merge),
    )

    return {
        "saved": saved_count,
        "failed": len(failures),
        "failures": failures,
        "started_at": start_dt.isoformat(),
        "finished_at": end_dt.isoformat(),
        "duration_seconds": duration_seconds,
        "cache_metrics": [
            {
                "drsId": drs_id,
                "drsNo": counts["drsNo"],
                "consignmentsProcessed": counts["consignmentsProcessed"],
                "invalidAddresses": counts["invalidAddresses"],
                "cacheLookups": counts["cacheLookups"],
                "exactHits": counts["exactHits"],
                "fuzzyHits": counts["fuzzyHits"],
                "drsHits": counts["drsHits"],
                "misses": counts["misses"],
                "cacheErrors": counts["cacheErrors"],
                "apiCalls": counts["apiCalls"],
                "apiFailures": counts["apiFailures"],
                "hitRate": round(
                    ((counts["exactHits"] + counts["fuzzyHits"]) / counts["cacheLookups"]) * 100,
                    2,
                ) if counts["cacheLookups"] else 0.0,
            }
            for drs_id, counts in cache_metrics_by_drs.items()
        ],
    }
