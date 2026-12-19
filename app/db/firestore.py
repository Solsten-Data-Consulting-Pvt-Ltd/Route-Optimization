"""Firestore reads and writes."""

import logging

from google.cloud import firestore

from app.config import FIRESTORE_BATCH_SIZE
from app.db.clients import get_fs_client

logger = logging.getLogger(__name__)

CONSIGNMENTS_COLLECTION = "consignments"
ROUTING_COLLECTION = "consignments_routing"
DRS_STARTING_POINT_COLLECTION = "drs_starting_point"

# Sources which represent an automated choice, rather than a person moving a
# pin. A correction records one of these exactly once as audit context.
AUTOMATED_GEO_SOURCES = {
    "cache_exact", "cache_fuzzy", "memo", "memo_corrected",
    "places", "places_retry", "preview",
}


def get_consignments_by_id(consignment_ids):
    fs_client = get_fs_client()
    collection = fs_client.collection(CONSIGNMENTS_COLLECTION)

    doc_refs = [collection.document(cid) for cid in consignment_ids]
    fetched_docs = list(fs_client.get_all(doc_refs))

    docs = []
    not_found_ids = []

    for cid, doc in zip(consignment_ids, fetched_docs):
        if doc.exists:
            docs.append(doc)
        else:
            not_found_ids.append(cid)

    # Fallback: field-equality query for anything not found by direct doc id.
    if not_found_ids:
        still_missing = []
        for cid in not_found_ids:
            query_docs = list(
                collection.where("consignmentId", "==", cid).limit(1).stream()
            )
            if query_docs:
                docs.append(query_docs[0])
            else:
                still_missing.append(cid)
        not_found_ids = still_missing

    logger.info(
        "Resolved %d/%d requested consignment(s); %d not found.",
        len(docs),
        len(consignment_ids),
        len(not_found_ids),
    )
    return docs, not_found_ids


def sample_recent_routing_points(n, pool):
    """`n` random distinct (lat, lon) pins from up to `pool` active docs of
    `consignments_routing` (single-field filter, so no extra index). Read-only; used by
    the daily OSRM health check. Raises on a Firestore error (the caller
    decides what that means)."""
    import random

    docs = (get_fs_client().collection(ROUTING_COLLECTION)
            .where("is_active", "==", True).limit(pool).stream())
    seen, points = set(), []
    for doc in docs:
        data = doc.to_dict() or {}
        if data.get("is_active") is False:
            continue
        try:
            lat, lon = float(data["latitude"]), float(data["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        key = (round(lat, 5), round(lon, 5))
        if key not in seen:
            seen.add(key)
            points.append((lat, lon))
    return random.sample(points, min(n, len(points)))


def _to_datetime(value):
    """Firestore Timestamp / datetime / ISO string -> aware datetime, else None."""
    from datetime import datetime, timezone
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def get_completion_times(consignment_ids):
    """{consignmentId: datetime} — when each consignment was last marked
    Delivered / Not Delivered (deliveredAt, else statusUpdatedAt), read from
    the 3PL `consignments` docs. Missing docs/fields are left out."""
    ids = [cid for cid in dict.fromkeys(consignment_ids) if cid]
    if not ids:
        return {}
    fs_client = get_fs_client()
    collection = fs_client.collection(CONSIGNMENTS_COLLECTION)
    out = {}
    for doc in fs_client.get_all([collection.document(cid) for cid in ids]):
        if not doc.exists:
            continue
        data = doc.to_dict() or {}
        when = _to_datetime(data.get("deliveredAt")) or _to_datetime(data.get("statusUpdatedAt"))
        if when is not None:
            out[doc.id] = when
    return out


def get_drs_starting_point(drsno):
    """Fetch the depot/hub coordinates for a DRS from drs_starting_point.

    This is the real place that data gets read from — the save pipeline no
    longer touches this collection, since the starting point may not exist yet
    at save-time.
    """
    doc = get_fs_client().collection(DRS_STARTING_POINT_COLLECTION).document(drsno).get()
    if not doc.exists:
        logger.warning("No starting point found in Firestore for DRS: %s", drsno)
        return None

    data = doc.to_dict()
    return {
        "latitude": data.get("latitude"),
        "longitude": data.get("longitude"),
        "starting_address": data.get("starting_address"),
    }


def _iso(value):
    return value.isoformat() if value else None


# Fields written by both pipelines — sequencing/grouping/generic metadata
# only. Deliberately does NOT include latitude/longitude/locationOverridden/
# overriddenBy/overriddenAt/plannedLatitude/plannedLongitude: those are
# owned exclusively by _save_routing_doc below.
#
# This split exists because of a real bug: the sort pipeline
# (upsert_routing_from_sorting, run on every "Optimize Route" click) used to
# reuse this same dict builder, which included those location/override
# fields sourced from whatever row fetch_assigned_rows_for_drs() happened to
# read out of BigQuery. Since sort has no idea whether a manual pin
# correction (from the save pipeline / executive edit / driver correction)
# landed more recently than that BigQuery row, and the Firestore write is a
# merge (so any key present in the payload wins), an Optimize Route run
# could — and did — silently revert a correction someone had just made,
# resetting locationOverridden/overriddenBy/overriddenAt back to
# false/null/null in the process. See
# tests/test_geocode_preview_and_bypass.py::PersistenceTests::
# test_sort_doc_never_writes_location_or_override_fields for the regression
# test, and docs/known-issues.md (3PL-Management-Suite repo) for how this
# surfaced (a corrected consignment pin reverting on the admin/executive
# maps after an Optimize Route re-run).
def _base_routing_doc(row):
    return {
        "sorting_id": row.sorting_id,
        "drsNo": row.drsNo,
        "drsId": row.drsId,
        "driverNumericId": row.driverNumericId,
        "consignmentId": row.consignmentId,
        "receiverAddress": row.receiverAddress,
        "receiverName": row.receiverName,
        "geocode_address": getattr(row, "geocode_address", None),
        "starting_address": row.starting_address,
        "starting_latitude": row.starting_latitude,
        "starting_longitude": row.starting_longitude,
        "locality": row.locality,
        "area": row.area,
        "geohash_locality_loc": row.geohash_locality_loc,
        "geohash_building_loc": row.geohash_building_loc,
        "geohash_exact_loc": row.geohash_exact_loc,
        "pincode": row.pincode,
        "geohash_group_id": row.geohash_group_id,
        "planned_inside_cluster_sequence": row.planned_inside_cluster_sequence,
        "planned_sequence_order": row.planned_sequence_order,
        "actual_inside_cluster_sequence": row.actual_inside_cluster_sequence,
        "actual_sequence_order": row.actual_sequence_order,
        "is_commercial": row.is_commercial,
        "is_active": row.is_active,
        "exception_flag": row.exception_flag,
        "created_at": _iso(getattr(row, "created_at", None)),
        "updated_at": _iso(getattr(row, "updated_at", None)),
    }


# The save pipeline additionally publishes the geocode provenance fields,
# PLUS the location/override fields _base_routing_doc above deliberately
# excludes. The save pipeline is the only writer that ever has a legitimate,
# fresh answer for "where is this point and was it manually corrected" —
# the sort pipeline (_base_routing_doc / upsert_routing_from_sorting) must
# never touch these, see the comment above.
def _save_routing_doc(row):
    doc = _base_routing_doc(row)
    doc.update({
        "latitude": row.latitude,
        "longitude": row.longitude,
        # getattr: safe on rows fetched before the BigQuery columns exist.
        "locationOverridden": bool(getattr(row, "locationOverridden", False) or False),
        "overriddenBy": getattr(row, "overriddenBy", None),
        "overriddenAt": _iso(getattr(row, "overriddenAt", None)),
        # The frozen first-ever point for this consignment (see
        # services/save.py::build_row's docstring) — getattr-guarded same as
        # the override fields above, safe on rows fetched before these
        # BigQuery columns existed.
        "plannedLatitude": getattr(row, "planned_latitude", None),
        "plannedLongitude": getattr(row, "planned_longitude", None),
        "formatted_address": getattr(row, "formatted_address", None),
        "place_id": getattr(row, "place_id", None),
        "location_type": getattr(row, "location_type", None),
        "street_number": getattr(row, "street_number", None),
        "route_name": getattr(row, "route_name", None),
        "district": getattr(row, "district", None),
        "state": getattr(row, "state", None),
        "country_code": getattr(row, "country_code", None),
        "geocode_status": getattr(row, "geocode_status", None),
        "geocode_error": getattr(row, "geocode_error", None),
        # Address resolution — save-owned like the fields above; never in
        # _base_routing_doc, so a re-optimize can't overwrite them.
        "geocode_resolution": getattr(row, "geocode_resolution", None),
        "geocode_source": getattr(row, "geocode_source", None),
    })
    return doc


def _commit_in_batches(rows, doc_builder):
    fs_client = get_fs_client()
    batch = fs_client.batch()
    count = 0

    for row in rows:
        doc_ref = fs_client.collection(ROUTING_COLLECTION).document(row.consignmentId)
        batch.set(doc_ref, doc_builder(row), merge=True)
        count += 1
        if count % FIRESTORE_BATCH_SIZE == 0:
            batch.commit()
            batch = fs_client.batch()

    if count % FIRESTORE_BATCH_SIZE != 0:
        batch.commit()

    logger.info("Upserted %d record(s) to Firestore %s.", count, ROUTING_COLLECTION)
    return count


def upsert_consignments_routing(rows):
    """Post-save sync: routing fields plus geocode provenance."""
    return _commit_in_batches(rows, _save_routing_doc)


def set_routing_candidates(candidates_by_consignment):
    """Firestore-only `geocode_candidates` on each just-saved routing doc:
    the places Google offered for a doubtful pin (MULTI_CANDIDATE /
    PINCODE_MISMATCH), or None to clear an old list once the pin is no
    longer doubtful. Not a BigQuery column — it's review context for the
    admin screen, not routing data. Merge writes, same docs
    upsert_consignments_routing just wrote; the sort pipeline never
    touches it (not in _base_routing_doc)."""
    if not candidates_by_consignment:
        return 0
    fs_client = get_fs_client()
    batch = fs_client.batch()
    count = 0
    for consignment_id, candidates in candidates_by_consignment.items():
        doc_ref = fs_client.collection(ROUTING_COLLECTION).document(consignment_id)
        batch.set(doc_ref, {"geocode_candidates": candidates or None}, merge=True)
        count += 1
        if count % FIRESTORE_BATCH_SIZE == 0:
            batch.commit()
            batch = fs_client.batch()
    if count % FIRESTORE_BATCH_SIZE != 0:
        batch.commit()
    return count


def routing_cache_fields(previous, metadata):
    payload = {"geocode_cache_id": metadata["cache_id"]}
    previous_source = previous.get("geocode_source")
    if (
        (metadata or {}).get("person_corrected")
        and not previous.get("geocode_source_original")
        and previous_source in AUTOMATED_GEO_SOURCES
    ):
        payload["geocode_source_original"] = previous_source
    if "owned" in (metadata or {}):
        # True once a correction gave a fuzzy-served parcel its own entry
        # (cache_verify.correct); a fresh save resets it.
        payload["geocode_cache_owned"] = bool(metadata["owned"])
    return payload


def set_routing_cache_metadata(metadata_by_consignment):
    """Set cache ownership without adding BigQuery columns.

    `geocode_source_original` is deliberately captured before the normal save
    writer updates `geocode_source`: it answers "what automated pin did this
    person replace?" and is never overwritten by later edits.
    """
    if not metadata_by_consignment:
        return 0
    fs_client = get_fs_client()
    batch = fs_client.batch()
    count = 0
    for consignment_id, metadata in metadata_by_consignment.items():
        cache_id = (metadata or {}).get("cache_id")
        if not cache_id:
            continue
        doc_ref = fs_client.collection(ROUTING_COLLECTION).document(consignment_id)
        try:
            previous = doc_ref.get().to_dict() or {}
        except Exception:
            logger.exception("Could not read routing document %s for cache metadata", consignment_id)
            previous = {}
        payload = routing_cache_fields(previous, metadata)
        batch.set(doc_ref, payload, merge=True)
        count += 1
        if count % FIRESTORE_BATCH_SIZE == 0:
            batch.commit()
            batch = fs_client.batch()
    if count % FIRESTORE_BATCH_SIZE != 0:
        batch.commit()
    return count


class StaleOptimization(RuntimeError):
    """The caller no longer owns this DRS optimization."""


def check_optimization(sheet, run_id):
    current = sheet.get("optimizationRunId")
    if not current and not run_id:
        return  # Sheets started by the previous API have no run ID.
    if current != run_id or sheet.get("routingStatus") != "OPTIMIZING":
        raise StaleOptimization("This optimization is no longer active.")


def require_current_optimization(drs_id, run_id, tx=None):
    snapshot = get_fs_client().collection("drs_sheets").document(drs_id).get(transaction=tx)
    if not snapshot.exists:
        raise StaleOptimization("This DRS no longer exists.")
    check_optimization(snapshot.to_dict(), run_id)


def upsert_routing_from_sorting(rows, *, drs_id=None, run_id=None, solved_ids=()):
    """Post-sorting sync: sequencing/grouping fields only. Leaves the geocode
    provenance fields AND the location/override fields (latitude, longitude,
    locationOverridden, overriddenBy, overriddenAt, plannedLatitude,
    plannedLongitude) written by the save pipeline untouched — the writes
    are merges, and _base_routing_doc deliberately omits those keys so a
    route re-optimize can never revert a manual pin correction."""
    if not drs_id:
        if run_id:
            raise StaleOptimization("Missing DRS for this optimization.")
        return _commit_in_batches(rows, _base_routing_doc)

    client = get_fs_client()
    routing = client.collection(ROUTING_COLLECTION)

    @firestore.transactional
    def commit(tx, batch):
        require_current_optimization(drs_id, run_id, tx)
        for row in batch:
            if row.drsId != drs_id:
                raise StaleOptimization("Routing row belongs to another DRS.")
            fields = _base_routing_doc(row)
            if run_id and solved_ids and row.sorting_id in solved_ids:
                fields["optimizationRunId"] = run_id
            tx.set(routing.document(row.consignmentId), fields, merge=True)

    for i in range(0, len(rows), FIRESTORE_BATCH_SIZE):
        commit(client.transaction(), rows[i:i + FIRESTORE_BATCH_SIZE])
    return len(rows)
