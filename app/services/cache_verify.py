"""Delivery evidence and human corrections for geocode-cache owners.

Only this service changes a cache verdict.  The callers (3PL delivery/admin)
name a consignment; we resolve its owner cache entry before recording evidence,
so spelling variants and same-DRS memo reuse cannot create competing entries.
"""

from datetime import datetime, timedelta, timezone
import json
import logging

from google.cloud import firestore

from app.config import (
    GEOCODE_CACHE_MAX_OBSERVATIONS,
    GEOCODE_CACHE_MAX_OBSERVATION_ACCURACY_METERS,
    GEOCODE_CACHE_MIN_VISITS,
    GEOCODE_CACHE_REVIEW_MIN_RUNS,
    GEOCODE_CACHE_REVIEW_RADIUS_METERS,
    GEOCODE_CACHE_REVIEW_TTL_DAYS,
    GEOCODE_CACHE_SUGGEST_RADIUS_METERS,
    GEOCODE_CACHE_UNVERIFIED_TTL_DAYS,
    GEOCODE_CACHE_VERIFY_RADIUS_METERS,
)
from app.db import drs_memo
from app.db.clients import get_fs_client
from app.db.firestore import (
    CONSIGNMENTS_COLLECTION,
    ROUTING_COLLECTION,
    set_routing_cache_metadata,
)
from app.db.geocache import (
    CACHED_RESULT_FIELDS,
    distance_meters,
    find_cache_entry,
    find_merged_keeper,
    get_cache_entry,
    invalidate_snapshot,
    normalize_address,
    save_to_cache,
)
from app.services.address import extract_pincode
from app.services.address_match import (
    conflicting_site,
    building_name_conflict, consignment_match_info, is_precise, loose_key, match_key,
)
from app.services.geocode_codes import SOURCE_CACHE_FUZZY


def _routing(consignment_id):
    snap = get_fs_client().collection(ROUTING_COLLECTION).document(str(consignment_id)).get()
    return (snap.to_dict() or {}) if snap.exists else {}


def _consignment(consignment_id):
    snap = get_fs_client().collection(CONSIGNMENTS_COLLECTION).document(str(consignment_id)).get()
    return (snap.to_dict() or {}) if snap.exists else {}


# What a confirm/correct verdict can change, and so all an undo restores.
# Evidence (observations, variants, label_pincodes, hit_count) gathered after
# the verdict is never rolled back (T5/B4).
RESTORE_FIELDS = (
    "latitude", "longitude", "verified", "verified_by", "verified_at", "source",
    "suggested_pin", "expire_at", "unverified_reason", "unverified_at",
)
TIMESTAMP_FIELDS = frozenset({"verified_at", "expire_at", "unverified_at"})
# `previous` travels through JSON (FastAPI) and 3PL's geocode_flags.cache_before,
# which would turn a datetime into text, and Firestore TTL ignores a text
# expire_at. Timestamps are tagged instead. Not "__ts__": Firestore reserves
# field names matching __.*__, so 3PL could not store it.
TS_TAG = "$ts"


def _encode_value(value):
    if isinstance(value, datetime):
        return {TS_TAG: _as_datetime(value).isoformat()}
    return value


def _decode_value(name, value):
    """A stored value back to what Firestore should hold; `_SKIP` if unusable."""
    if isinstance(value, dict) and set(value) == {TS_TAG}:
        parsed = _as_datetime(value[TS_TAG])
        return parsed if parsed is not None else _SKIP
    if name in TIMESTAMP_FIELDS and isinstance(value, str):
        parsed = _as_datetime(value)   # legacy payloads hold ISO text
        return parsed if parsed is not None else _SKIP
    return value


_SKIP = object()


def _cache_previous(cache_id, data, *, created=False, consignment_id=None):
    """Version 2 undo payload: only the verdict fields, plus which were absent."""
    data = data or {}
    fields, absent = {}, []
    for name in RESTORE_FIELDS:
        if name in data:
            fields[name] = _encode_value(data[name])
        else:
            absent.append(name)
    previous = {"id": cache_id, "created": bool(created), "version": 2,
                "fields": fields, "absent": absent}
    if consignment_id:
        previous["consignmentId"] = str(consignment_id)
    return previous


def _normalise_observations(observations):
    return [item for item in (observations or []) if isinstance(item, dict)]


def _unique_drs_observations(observations):
    """One delivery point per DRS: multiple parcels on a run are one visit."""
    seen = set()
    unique = []
    # An entry with no deliveries yet has no `observations` field at all.
    for observation in _normalise_observations(observations):
        drs_id = str(observation.get("drs_id") or "").strip()
        if not drs_id or drs_id in seen:
            continue
        latitude, longitude = observation.get("latitude"), observation.get("longitude")
        if isinstance(latitude, (int, float)) and isinstance(longitude, (int, float)):
            seen.add(drs_id)
            unique.append(observation)
    return unique


def _within(latitude_a, longitude_a, latitude_b, longitude_b, radius):
    distance = distance_meters(latitude_a, longitude_a, latitude_b, longitude_b)
    return distance is not None and distance <= radius


def visit_count(entry, observations=None):
    """Separate DRS visits agreeing with the currently stored cache pin."""
    observations = _unique_drs_observations(
        observations if observations is not None else entry.get("observations")
    )
    return sum(
        1
        for observation in observations
        if _within(
            entry.get("latitude"), entry.get("longitude"),
            observation.get("latitude"), observation.get("longitude"),
            GEOCODE_CACHE_VERIFY_RADIUS_METERS,
        )
    )


def _centroid(points):
    return (
        sum(point["latitude"] for point in points) / len(points),
        sum(point["longitude"] for point in points) / len(points),
    )


def suggested_pin(entry, observations=None):
    """A separate, three-DRS cluster that is plausible enough for review."""
    observations = _unique_drs_observations(
        observations if observations is not None else entry.get("observations")
    )
    best = None
    for seed in observations:
        cluster = [
            item for item in observations
            if _within(seed["latitude"], seed["longitude"],
                       item["latitude"], item["longitude"],
                       GEOCODE_CACHE_SUGGEST_RADIUS_METERS)
        ]
        if len(cluster) < 3:
            continue
        latitude, longitude = _centroid(cluster)
        if _within(entry.get("latitude"), entry.get("longitude"), latitude, longitude,
                   GEOCODE_CACHE_SUGGEST_RADIUS_METERS):
            continue
        candidate = {"latitude": latitude, "longitude": longitude, "visit_count": len(cluster)}
        if best is None or candidate["visit_count"] > best["visit_count"]:
            best = candidate
    return best


def entry_is_precise(entry):
    """False for an area-only (road-level) entry: one pin can't be right for a
    whole layout or road, so deliveries never auto-verify it (a person can)."""
    text = (entry or {}).get("address_normalized") or ""
    return bool(text) and is_precise(loose_key(match_key(text)))


def _as_datetime(value):
    """A Firestore timestamp, datetime or ISO string as an aware datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def far_runs_since_verified(entry, observations=None):
    """Separate DRS runs, since the entry was verified, that delivered farther
    than GEOCODE_CACHE_REVIEW_RADIUS_METERS from its pin. Without a readable
    verified_at every run counts; with one, an observation without a time is
    older evidence and does not."""
    since = _as_datetime(entry.get("verified_at"))
    count = 0
    for observation in _unique_drs_observations(
        observations if observations is not None else entry.get("observations")
    ):
        if since is not None:
            observed = _as_datetime(observation.get("observed_at"))
            if observed is None or observed < since:
                continue
        distance = distance_meters(
            entry.get("latitude"), entry.get("longitude"),
            observation.get("latitude"), observation.get("longitude"),
        )
        if distance is not None and distance > GEOCODE_CACHE_REVIEW_RADIUS_METERS:
            count += 1
    return count


def _drs_id(routing, consignment):
    return str(
        routing.get("drsId") or routing.get("drsNo")
        or consignment.get("drsId") or consignment.get("drsNo") or ""
    ).strip()


def _names_other_building(entry, address, *, numbers=True):
    """True when a cache entry's own identity names a different building or,
    with `numbers`, a different block/main/cross.

    A fuzzy hit used to link a consignment to an entry for another building on
    the same road (Purva Skydale -> RBD Still Water) and write its spelling
    onto that entry. Corrections and delivery evidence must not follow that
    link, or they overwrite the real owner's pin.
    """
    own = entry.get("address_normalized") or ""
    if not own or not address:
        return False
    return (
        conflicting_site(address, own, numbers=numbers)
        or conflicting_site(address, entry.get("address_raw"), numbers=numbers)
        or building_name_conflict(
            loose_key(match_key(normalize_address(address))), loose_key(match_key(own)),
        )
    )


def _detach_foreign_owner(cache_id, address):
    """Forget the stray spelling a wrong fuzzy hit recorded on `cache_id`."""
    get_fs_client().collection("geocode_cache").document(cache_id).update({
        "address_normalized_variants": firestore.ArrayRemove([normalize_address(address)]),
    })
    invalidate_snapshot()


def _resolve_owner(consignment_id, *, read_only=False):
    """(cache_id, entry, routing, consignment) or no owner.

    The resolution order is deliberately stable: routing's explicit owner,
    address text/variants, then the same-DRS memo group.
    """
    return _owner_for_records(consignment_id, _routing(consignment_id), _consignment(consignment_id),
                              read_only=read_only)


def _owner_for_records(consignment_id, routing, consignment, *, read_only, owners=None):
    receiver = consignment.get("receiver") or {}
    address = receiver.get("address") or routing.get("receiverAddress") or ""

    cache_id = routing.get("geocode_cache_id")
    if cache_id:
        # B10: an entry merged into another (3PL merge tool, 8 Dec clean-up)
        # is gone; its keeper lists the old id in merged_from.
        hit = owners.get(cache_id) if owners is not None else get_cache_entry(cache_id)
        hit = hit or find_merged_keeper(cache_id)
        if hit and _names_other_building(hit[1], address):
            # Ignore the link. Only a different building or site removes the
            # saved spelling; number mismatches are left for a person to clean.
            if not read_only and _names_other_building(hit[1], address, numbers=False):
                _detach_foreign_owner(hit[0], address)
        elif hit:
            return *hit, routing, consignment

    hit = find_cache_entry(normalize_address(address))
    if hit and _names_other_building(hit[1], address):
        if not read_only and _names_other_building(hit[1], address, numbers=False):
            _detach_foreign_owner(hit[0], address)
    elif hit:
        return *hit, routing, consignment

    drs_id = _drs_id(routing, consignment)
    if drs_id:
        entries = drs_memo.load_entries(drs_id)
        info = consignment_match_info(receiver) if receiver else None
        memo_hit = drs_memo.find_match(entries, info) if info else None
        if memo_hit and memo_hit[1].get("cache_id"):
            hit = get_cache_entry(memo_hit[1]["cache_id"])
            if hit and not _names_other_building(hit[1], address):
                return *hit, routing, consignment
        for entry in entries.values():
            if consignment_id in (entry.get("consignment_ids") or []) and entry.get("cache_id"):
                hit = get_cache_entry(entry["cache_id"])
                if hit and not _names_other_building(hit[1], address):
                    return *hit, routing, consignment
    return None, None, routing, consignment


# A borrowed pin's entry takes a delivery as evidence only this close to it.
BORROWED_EVIDENCE_RADIUS_METERS = 150


def _consignment_address(routing, consignment):
    receiver = consignment.get("receiver") or {}
    return receiver.get("address") or routing.get("receiverAddress") or ""


def is_borrowed(entry, routing, consignment):
    """True when the parcel's pin came from ANOTHER address's entry.

    A fuzzy or building-name hit (geocode_source cache_fuzzy) serves a pin from
    an entry saved under different text. Corrections and evidence for this
    parcel belong to its own address, not to that entry (T6/B3). Not borrowed
    once a correction gave the parcel its own entry (geocode_cache_owned), or
    when the entry's own text is this address.
    """
    if routing.get("geocode_source") != SOURCE_CACHE_FUZZY or routing.get("geocode_cache_owned"):
        return False
    own = normalize_address(_consignment_address(routing, consignment))
    return bool(own) and (entry or {}).get("address_normalized") != own


def _pincodes(routing, consignment):
    values = set()
    for value in (routing.get("pincode"), (consignment.get("receiver") or {}).get("address"),
                  routing.get("receiverAddress")):
        if pin := extract_pincode(value):
            values.add(pin)
    return sorted(values)


class MissingSavedPin(LookupError):
    """A completed lookup with no pin linked to one or more deliveries."""

    def __init__(self, ids):
        self.consignment_ids = list(ids)
        super().__init__("No geocode cache entry is linked to this consignment.")


def confirm(consignment_id, delivery_location, actor):
    cache_id, entry, routing, consignment = _resolve_owner(consignment_id)
    if not entry:
        raise MissingSavedPin([consignment_id])

    previous = _cache_previous(cache_id, entry, consignment_id=consignment_id)
    update, summary = confirmation_update(entry, routing, consignment, delivery_location, actor)
    get_fs_client().collection("geocode_cache").document(cache_id).update(update)
    set_routing_cache_metadata({consignment_id: {"cache_id": cache_id, "person_corrected": False}})
    # A memo can span different cache owners and coordinates. This delivery
    # supports only its resolved owner (including that owner's spellings).
    invalidate_snapshot()
    return {"id": cache_id, "previous": previous, **summary}


def confirmation_update(entry, routing, consignment, delivery_location, actor):
    observations = _normalise_observations(entry.get("observations"))
    accuracy = delivery_location.get("accuracy")
    drs_id = _drs_id(routing, consignment)
    accepted = accuracy is None or accuracy <= GEOCODE_CACHE_MAX_OBSERVATION_ACCURACY_METERS
    borrowed_far = is_borrowed(entry, routing, consignment) and not _within(
        entry.get("latitude"), entry.get("longitude"),
        delivery_location.get("latitude"), delivery_location.get("longitude"),
        BORROWED_EVIDENCE_RADIUS_METERS,
    )
    if borrowed_far:
        # Another address's entry: a delivery this far off says nothing about it.
        accepted = False
    new_observation = None
    if accepted and drs_id and not any(str(item.get("drs_id")) == drs_id for item in observations):
        new_observation = {
            "latitude": float(delivery_location["latitude"]),
            "longitude": float(delivery_location["longitude"]),
            "accuracy": float(accuracy) if accuracy is not None else None,
            "drs_id": drs_id,
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }
        observations.append(new_observation)
    observations = observations[-GEOCODE_CACHE_MAX_OBSERVATIONS:]
    visits = visit_count(entry, observations)
    was_verified = entry.get("verified") is True
    # Deliveries verify only a precise (building-level) address; an area-only
    # one keeps its observation but waits for a person (T2/B5).
    verify = (not was_verified and not borrowed_far and visits >= GEOCODE_CACHE_MIN_VISITS
              and entry_is_precise(entry))
    # A verified pin goes back to review only after several separate far runs;
    # one late mark (Shahi Exports, 2.7 km) must not undo a person's pin.
    unverify = bool(
        was_verified and new_observation
        and far_runs_since_verified(entry, observations) >= GEOCODE_CACHE_REVIEW_MIN_RUNS
    )
    reconfirmed = bool(
        was_verified and not unverify and new_observation
        and _within(entry.get("latitude"), entry.get("longitude"),
                    new_observation["latitude"], new_observation["longitude"],
                    GEOCODE_CACHE_VERIFY_RADIUS_METERS)
    )
    update = {
        "label_pincodes": firestore.ArrayUnion(_pincodes(routing, consignment)),
        "updated_at": firestore.SERVER_TIMESTAMP,
    }
    # An inaccurate delivery is not evidence at all; in particular, do not
    # create a misleading empty observations list on a previously untouched
    # entry. Existing observations are left intact.
    if (accepted and drs_id) or "observations" in entry:
        update["observations"] = observations
    candidate = suggested_pin(entry, observations)
    if candidate:
        update["suggested_pin"] = candidate
    if verify:
        update.update({
            "verified": True,
            "verified_by": actor,
            "verified_at": firestore.SERVER_TIMESTAMP,
            "source": "verified",
            "expire_at": firestore.DELETE_FIELD,
            "unverified_reason": firestore.DELETE_FIELD,
        })
    elif unverify:
        # The pin is left where it is; it is just no longer served as known-good.
        update.update({
            "verified": False,
            "unverified_reason": "deliveries_far_from_pin",
            "unverified_at": firestore.SERVER_TIMESTAMP,
            "expire_at": datetime.now(timezone.utc) + timedelta(days=GEOCODE_CACHE_REVIEW_TTL_DAYS),
        })
    elif reconfirmed:
        # Keep who verified it, when, and how (source): a person-placed pin
        # must stay recognisable as one. Count the agreement instead.
        update.update({
            "last_confirmed_at": firestore.SERVER_TIMESTAMP,
            "confirm_count": firestore.Increment(1),
        })
    return update, {
        "visitCount": visits,
        "verified": verify or (was_verified and not unverify),
        "observationAccepted": accepted and bool(drs_id),
        "suggestedPin": candidate,
        **({"unverifiedReason": "deliveries_far_from_pin"} if unverify else {}),
    }


def _own_entry_for_borrowed(cache_id, routing, consignment, latitude, longitude):
    """Give a fuzzy-served parcel its own entry; the served one keeps its pin.

    A fuzzy hit recorded this spelling as a variant of the served entry; it is
    removed there first so the new pin lands on the parcel's own address.
    Returns (own_id, own_entry, created).
    """
    address = _consignment_address(routing, consignment)
    _detach_foreign_owner(cache_id, address)
    # An entry this address already has is used as it is, so the undo
    # snapshot taken by correct() still holds its pin before the move.
    existing = find_cache_entry(normalize_address(address))
    if existing:
        return existing[0], existing[1], False
    result = {field: None for field in CACHED_RESULT_FIELDS}
    result.update({"latitude": latitude, "longitude": longitude, "pincode": routing.get("pincode")})
    own_id = save_to_cache(address, result, lookup_address=address, source="verified")
    hit = get_cache_entry(own_id) if own_id else None
    if not hit:
        raise LookupError("Could not create a geocode cache entry for this address.")
    return own_id, hit[1], True


def correction_update(latitude, longitude, actor):
    return {
        "latitude": float(latitude),
        "longitude": float(longitude),
        "verified": True,
        "verified_by": actor,
        "verified_at": firestore.SERVER_TIMESTAMP,
        "source": "verified",
        "suggested_pin": firestore.DELETE_FIELD,
        "expire_at": firestore.DELETE_FIELD,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }


def is_admin(actor):
    # The private API gets the Firebase UID from 3PL, never an APK role.
    if not actor or "/" in actor:
        return False
    user = get_fs_client().collection("users").document(actor).get()
    return user.exists and (user.to_dict() or {}).get("role") == "admin"


def correct(consignment_id, latitude, longitude, actor):
    if not is_admin(actor):
        raise PermissionError("Only an admin may correct a saved address.")
    cache_id, entry, routing, consignment = _resolve_owner(consignment_id)
    created = False
    owned = None
    if entry and is_borrowed(entry, routing, consignment):
        cache_id, entry, created = _own_entry_for_borrowed(
            cache_id, routing, consignment, latitude, longitude,
        )
        owned = True
    if not entry:
        receiver = consignment.get("receiver") or {}
        address = receiver.get("address") or routing.get("receiverAddress") or ""
        if not address:
            raise LookupError("No address is available to create a geocode cache entry.")
        result = {field: None for field in CACHED_RESULT_FIELDS}
        result.update({"latitude": latitude, "longitude": longitude, "pincode": routing.get("pincode")})
        cache_id = save_to_cache(address, result, lookup_address=address, source="verified")
        entry = get_cache_entry(cache_id)[1] if cache_id else None
        created = True
    if not entry or not cache_id:
        raise LookupError("Could not create a geocode cache entry.")

    previous = _cache_previous(cache_id, entry, created=created, consignment_id=consignment_id)
    visits = visit_count(entry)
    get_fs_client().collection("geocode_cache").document(cache_id).update(correction_update(latitude, longitude, actor))
    set_routing_cache_metadata({consignment_id: {
        "cache_id": cache_id, "person_corrected": True,
        **({"owned": True} if owned else {}),
    }})
    invalidate_snapshot()
    logging.getLogger(__name__).info("%s", json.dumps({
        "event": "admin_pin_correction", "actorId": actor, "consignmentId": consignment_id,
        "cacheId": cache_id, "time": datetime.now(timezone.utc).isoformat(),
        "previous": [entry.get("latitude"), entry.get("longitude")] if not created else None,
        "applied": [latitude, longitude],
    }))
    return {"id": cache_id, "previous": previous, "visitCount": visits, "verified": True}


def _used_by_other_rows(cache_id, consignment_id):
    """True when routing rows other than the verdict's own consignment point at
    this entry. Without the consignment id (legacy payloads) two references
    are needed, since one of them may be the original consignment."""
    rows = (
        get_fs_client().collection(ROUTING_COLLECTION)
        .where("geocode_cache_id", "==", cache_id).limit(3).stream()
    )
    ids = [row.id for row in rows]
    if consignment_id:
        return any(row_id != str(consignment_id) for row_id in ids)
    return len(ids) >= 2


def _restore_update(source_fields, absent):
    update = {}
    for name in RESTORE_FIELDS:
        if name in source_fields:
            value = _decode_value(name, source_fields[name])
            if value is not _SKIP:
                update[name] = value
        elif name in absent:
            update[name] = firestore.DELETE_FIELD
    return update


def restore(previous):
    """Undo a confirm/correct response.  Accepts the exact returned payload.

    Only the fields a verdict changes are written back, with update(), so
    evidence added since the verdict survives and timestamps stay timestamps.
    Accepts the version 2 payload, the older whole-entry payload and the
    pre-Phase-3 flattened payload.
    """
    previous = previous or {}
    cache_id = previous.get("id")
    if not cache_id:
        raise ValueError("previous.id is required")
    ref = get_fs_client().collection("geocode_cache").document(cache_id)
    snap = ref.get()
    if not snap.exists:
        # Expired or merged away since the verdict: nothing to put back, and
        # recreating a stub without its address would only add a broken entry.
        invalidate_snapshot()
        return {"id": cache_id, "restored": False, "reason": "entry_missing"}
    if previous.get("linkedVariants"):
        ref.update({"address_normalized_variants": firestore.ArrayRemove(previous["linkedVariants"]),
                    "updated_at": firestore.SERVER_TIMESTAMP})
    elif previous.get("created"):
        if _used_by_other_rows(cache_id, previous.get("consignmentId")):
            # Other parcels route by this entry now: stop serving it, don't delete.
            ref.update({
                "verified": False,
                "unverified_reason": "verdict_undone",
                "unverified_at": firestore.SERVER_TIMESTAMP,
                "expire_at": datetime.now(timezone.utc)
                + timedelta(days=GEOCODE_CACHE_UNVERIFIED_TTL_DAYS),
                "updated_at": firestore.SERVER_TIMESTAMP,
            })
        else:
            ref.delete()
    elif isinstance(previous.get("fields"), dict):
        update = _restore_update(previous["fields"], set(previous.get("absent") or ()))
        if update:
            ref.update({**update, "updated_at": firestore.SERVER_TIMESTAMP})
    else:
        entry = previous.get("entry")
        if isinstance(entry, dict):
            # Older payload: the whole entry. Take only the verdict fields;
            # one it did not have was absent before the verdict.
            absent = {name for name in RESTORE_FIELDS if name not in entry}
            update = _restore_update(entry, absent)
            if update:
                ref.update({**update, "updated_at": firestore.SERVER_TIMESTAMP})
        else:
            # Flags written by the pre-Phase-3 3PL service held only the
            # fields it used to mutate. Route their undo through the owner as
            # well; merge keeps fields that old clients never knew about.
            legacy_fields = {
                key: previous[key]
                for key in (
                    "latitude", "longitude", "verified", "source",
                    "verified_by", "verified_at", "updated_at",
                )
                if key in previous
            }
            if not legacy_fields:
                raise ValueError("previous.entry is required")
            for name in ("verified_at", "updated_at"):
                if isinstance(legacy_fields.get(name), str):
                    parsed = _as_datetime(legacy_fields[name])
                    if parsed is None:
                        legacy_fields.pop(name)
                    else:
                        legacy_fields[name] = parsed
            ref.set(legacy_fields, merge=True)
    invalidate_snapshot()
    return {"id": cache_id, "restored": True}
