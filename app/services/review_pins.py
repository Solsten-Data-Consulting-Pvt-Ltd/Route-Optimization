"""Read-only owner preview and atomic writes for one delivery review."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
import json

from google.cloud import firestore

from app.db.clients import get_fs_client
from app.db.firestore import CONSIGNMENTS_COLLECTION, ROUTING_COLLECTION, routing_cache_fields
from app.db.geocache import (
    SAME_BUILDING_RADIUS_METERS, cache_key, find_cache_entry, get_cache_entry,
    invalidate_snapshot, nearby_verified_entries, normalize_address,
)
from app.services import cache_verify as verify
from app.services.address_match import extract_pincode, same_business
from app.services.delivery_pin_groups import match_saved_pin_pairs
from app.schemas import ReviewDelivery, SavedPinLabel


class Changed(Exception):
    """The preview no longer names the same records."""


@dataclass
class Target:
    delivery: ReviewDelivery
    routing: dict
    consignment: dict
    cache_id: str
    entry: dict | None
    borrowed_from: str | None = None

    @property
    def address(self):
        return verify._consignment_address(self.routing, self.consignment)


def _read_documents(client, refs, transaction=None):
    # BatchGet may return documents out of order. Match by reference.
    records = {}
    for i in range(0, len(refs), 100):
        snapshots = client.get_all(refs[i:i + 100], transaction=transaction)
        records.update((snap.reference, snap.to_dict()) for snap in snapshots)
    if len(records) != len(refs):
        raise Changed()
    return records


def _load_records(deliveries):
    client = get_fs_client()
    routes = client.collection(ROUTING_COLLECTION)
    consignments = client.collection(CONSIGNMENTS_COLLECTION)
    cache = client.collection("geocode_cache")
    ids = [delivery.consignmentId for delivery in deliveries]
    documents = _read_documents(client, [collection.document(cid) for cid in ids
                                        for collection in (routes, consignments)])
    records = {cid: (documents[routes.document(cid)] or {}, documents[consignments.document(cid)] or {})
               for cid in ids}
    keys = {route["geocode_cache_id"] for route, _ in records.values() if route.get("geocode_cache_id")}
    entries = _read_documents(client, [cache.document(key) for key in keys])
    owners = {key: (key, entries[cache.document(key)]) for key in keys if entries[cache.document(key)] is not None}
    return records, owners


def _target(delivery, correcting, records, owners):
    owner, entry, routing, consignment = verify._owner_for_records(
        delivery.consignmentId, *records[delivery.consignmentId], read_only=True, owners=owners)
    address = verify._consignment_address(routing, consignment)
    borrowed = owner if correcting and verify.is_borrowed(entry, routing, consignment) else None
    if correcting and (borrowed or not entry):
        # A borrowed spelling can itself be an alias on the original pin.
        # Only an entry with this exact primary address can receive the move.
        normalized = normalize_address(address)
        if not normalized:
            raise LookupError("Missing delivery address")
        own = find_cache_entry(normalized)
        if not own or own[1].get("address_normalized") != normalized:
            own = get_cache_entry(cache_key(normalized))
        if own and own[1].get("address_normalized") != normalized:
            raise Changed()
        owner, entry = own if own else (cache_key(normalized), None)
    if not owner:
        return None
    return Target(delivery, routing, consignment, owner, entry, borrowed)


def _plan(request):
    if len({item.consignmentId for item in request.deliveries}) != len(request.deliveries):
        raise ValueError("Duplicate consignment")
    records, owners = _load_records(request.deliveries)
    with ThreadPoolExecutor(max_workers=5) as pool:
        targets = list(pool.map(lambda item: _target(item, request.correction is not None, records, owners),
                                request.deliveries))
    missing = [item.consignmentId for item, target in zip(request.deliveries, targets) if target is None]
    if missing:
        raise verify.MissingSavedPin(missing)
    pins = {}
    for target in targets:
        entry = target.entry or {}
        pins.setdefault(target.cache_id, {
            "address": entry.get("address_raw") or target.address,
            "latitude": entry.get("latitude"), "longitude": entry.get("longitude"),
            "creating": target.entry is None, "verified": entry.get("verified") is True,
        })
    state = [(target.delivery.model_dump(), target.address, target.cache_id, target.borrowed_from,
              verify._cache_previous(target.cache_id, target.entry), target.entry is None) for target in targets]
    revision = sha256(json.dumps([state, request.correction and request.correction.model_dump()],
                                 sort_keys=True, default=str).encode()).hexdigest()
    return targets, {"revision": revision, "pinCount": len(pins), "pins": list(pins.values()),
                     "newPins": sum(pin["creating"] for pin in pins.values())}


def _reuse_blocker(new, data, saved, incoming, results, raw, allow_possible):
    """Why a nearby verified pin cannot take this delivery's spelling, or None when it can."""
    if not new:
        return "has_history"
    if not all(label.pincode and label.pincode == saved.pincode for label in incoming):
        return "pincode"
    if any(verify._names_other_building(data, label.normalized) for label in incoming):
        return "other_building"
    if not allow_possible and not all(result == "strong" or same_business(label.address, raw)
                                      for label, result in zip(incoming, results)):
        return "weak_match"
    return None


def _nearby_options(targets, point, revision, allow_possible=False):
    """Propose existing verified locations without ever overwriting a different owner."""
    owned = {target.cache_id for target in targets}
    labels = set()
    for target in targets:
        receiver = target.consignment.get("receiver") or {}
        raw = receiver.get("fullAddress") or target.address
        components = receiver.get("addressComponent") or receiver.get("addressComponents") or {}
        postcode = components.get("postal_code") or target.routing.get("pincode")
        labels.add((raw, target.address, extract_pincode(raw, target.address, str(postcode or "")) or ""))
    incoming = [SavedPinLabel(address=raw, normalized=normalize_address(address), pincode=postcode,
                              latitude=point.latitude, longitude=point.longitude)
                for raw, address, postcode in labels]
    # Only a genuinely new spelling can be attached. Existing documents
    # require the separate merge preview and borrowed pins retain their own undo.
    new = all(not t.entry and not t.borrowed_from and not t.routing.get("geocode_cache_id") for t in targets)
    for gap, key, data in nearby_verified_entries(point.latitude, point.longitude, SAME_BUILDING_RADIUS_METERS):
        if key in owned or not data.get("verified"):
            continue
        raw = data.get("address_raw") or data.get("address_normalized") or ""
        if not raw or not (data.get("address_normalized") or normalize_address(raw)):
            continue
        saved = SavedPinLabel(address=raw, normalized=data.get("address_normalized") or normalize_address(raw),
                              pincode=extract_pincode(raw) or str(data.get("pincode") or ""),
                              latitude=data["latitude"], longitude=data["longitude"])
        results = match_saved_pin_pairs([(label, saved) for label in incoming])
        if "different" in results:
            continue
        option = {"address": raw, "latitude": saved.latitude, "longitude": saved.longitude,
                  "distanceMeters": round(gap)}
        blocked = _reuse_blocker(new, data, saved, incoming, results, raw, allow_possible)
        if blocked:
            option["reuseBlockedBy"] = blocked
        else:
            option["reuseRevision"] = sha256(json.dumps(
                [revision, key, option, saved.normalized], sort_keys=True).encode()).hexdigest()
        yield key, data, option


def preview(request):
    targets, plan = _plan(request)
    if request.checkNearby and request.correction and all(t.address for t in targets):
        plan["nearbyMatches"] = [option for _, _, option in
                                 _nearby_options(targets, request.correction, plan["revision"], request.allowPossibleReuse)]
    return plan


def _create_pin(target, point, actor):
    address = target.address
    normalized = normalize_address(address)
    fields = verify.correction_update(point.latitude, point.longitude, actor)
    return {**{k: v for k, v in fields.items() if v is not firestore.DELETE_FIELD},
            "address_raw": address, "geocode_address_raw": address, "address_normalized": normalized,
            "address_normalized_variants": [normalized], "created_at": firestore.SERVER_TIMESTAMP,
            "pincode": target.routing.get("pincode"), "hit_count": 0,
            "label_pincodes": verify._pincodes(target.routing, target.consignment)}


def _commit(tx, client, request, targets, reuse=None):
    # Read every dependency before queuing writes. A retry must validate
    # against the preview again, even when another reviewer edited a sibling.
    cache = client.collection("geocode_cache")
    routes = client.collection(ROUTING_COLLECTION)
    consignments = client.collection(CONSIGNMENTS_COLLECTION)
    expected = {}
    owners = {}
    detach = defaultdict(set)
    for target in targets:
        cid = target.delivery.consignmentId
        owners.setdefault(target.cache_id, target)
        if target.borrowed_from:
            detach[target.borrowed_from].add(normalize_address(target.address))
        expected[routes.document(cid)] = target.routing or None
        expected[consignments.document(cid)] = target.consignment or None
        expected[cache.document(target.cache_id)] = target.entry
    if reuse:
        keeper, entry, _ = reuse
        expected[cache.document(keeper)] = entry
    current = _read_documents(client, list(expected), transaction=tx)
    if current != expected:
        raise Changed()

    if reuse:
        # The alias is itself the lookup link. Do not move a verified point,
        # overwrite a delivery's routing history or create a second document.
        aliases = sorted({normalize_address(t.address) for t in targets})
        for alias in aliases:
            for field, op in (("address_normalized", "=="), ("address_normalized_variants", "array_contains")):
                if list(cache.where(field, op, alias).limit(1).stream(transaction=tx)):
                    raise Changed()
        tx.update(cache.document(keeper), {"address_normalized_variants": firestore.ArrayUnion(aliases),
                                           "updated_at": firestore.SERVER_TIMESTAMP})
        return [{"id": keeper, "linkedVariants": aliases}]

    previous = []
    for key, target in owners.items():
        ref = cache.document(key)
        previous.append(verify._cache_previous(key, target.entry, created=target.entry is None,
                                                consignment_id=target.delivery.consignmentId))
        if target.entry is None:
            tx.create(ref, _create_pin(target, request.correction, request.actor))
            continue
        if request.correction:
            update = verify.correction_update(request.correction.latitude, request.correction.longitude, request.actor)
        else:
            # A group is one review per unique pin, just as a single review
            # records one observation. Never count parcels as extra visits.
            update, _ = verify.confirmation_update(target.entry, target.routing, target.consignment,
                                                    target.delivery.model_dump(), request.actor)
        tx.update(ref, update)
    for key, variants in detach.items():
        tx.update(cache.document(key), {"address_normalized_variants": firestore.ArrayRemove(sorted(variants))})
    for target in targets:
        data = {"cache_id": target.cache_id, "person_corrected": request.correction is not None}
        if target.borrowed_from:
            data["owned"] = True
        fields = routing_cache_fields(target.routing, data)
        if any(target.routing.get(key) != value for key, value in fields.items()):
            tx.set(routes.document(target.delivery.consignmentId), fields, merge=True)
    return previous


def apply(request):
    if request.correction and not verify.is_admin(request.actor):
        raise PermissionError("Only an admin may correct a saved address.")
    targets, plan = _plan(request)
    if plan["revision"] != request.revision:
        raise Changed()
    client = get_fs_client()
    reuse = None
    if request.reuseRevision:
        if not request.correction:
            raise Changed()
        reuse = next((item for item in _nearby_options(targets, request.correction, plan["revision"],
                                                       request.allowPossibleReuse)
                      if item[2].get("reuseRevision") == request.reuseRevision), None)
        if not reuse:
            raise Changed()
    previous = firestore.transactional(_commit)(client.transaction(), client, request, targets, reuse)
    invalidate_snapshot()
    return {"pinCount": len(previous), "previous": previous}
