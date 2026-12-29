"""DRS-only delivery visits. Geocodes and shared cache entries are inputs."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from itertools import combinations
import json
import math

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from rapidfuzz import fuzz

from app.db.clients import get_fs_client
from app.db.firestore import CONSIGNMENTS_COLLECTION, ROUTING_COLLECTION, check_optimization
from app.db.geocache import (
    SAME_BUILDING_RADIUS_METERS, distance_meters, nearby_verified_entries, normalize_address, safe_cache_similarity,
    search_verified_entries,
)
from app.services.address_match import (
    ATTACHED_BUILDING_NUMBER, BUILDING_NUMBER, ENTRANCE, UNIT_NUMBER,
    business_name, conflicting_site, same_business, units as _units,
    GENERIC_WORDS,
    consignment_match_info,
    door_numbers,
    drs_match,
    extract_pincode,
    loose_key,
    match_key,
    name_match_words,
    name_words_in_text,
)
from app.services.tsp import haversine_distance
from app.services.service_area import local_coordinates

PENDING = {"Pending", "In_Transit", "Out_For_Delivery"}
MAX_REVIEW_SPREAD_KM = 0.3
MAX_PINCODE_REVIEW_SPREAD_KM = 0.05
RESET_ROUTE_GEOMETRY = {
    "routeGeometry": None,
    "routeDistanceMeters": None,
    "routeDurationSeconds": None,
    "routeGeometryComputedAt": None,
    "routeGeometryStopCount": None,
}


class GroupingUnavailable(Exception):
    pass


class StaleGrouping(Exception):
    pass


def _point(row):
    lat, lon = row.get("latitude"), row.get("longitude")
    if not local_coordinates(lat, lon):
        return None
    return lat, lon


def routing_group(routing):
    """Ignore an old grouping after a parcel is reassigned or re-geocoded."""
    group = routing.get("deliveryPinGroup") or {}
    if (
        group.get("id") and group.get("drsId") == routing.get("drsId")
        and group.get("baseLatitude") == routing.get("latitude")
        and group.get("baseLongitude") == routing.get("longitude")
        and group.get("baseAddress") == routing.get("receiverAddress")
        and group.get("baseOverrideAt") == routing.get("overriddenAt")
        and _point(group)
    ):
        return group
    return None


@dataclass
class Stop:
    routing: dict
    match: dict
    business: str
    entrances: set
    site_numbers: set
    memo_ids: set
    group: dict | None
    point: tuple
    address: str
    cno: str | None = None

    @property
    def id(self):
        return self.routing["consignmentId"]

    @property
    def sequence(self):
        return self.routing.get("planned_sequence_order") or None


def _stop(routing, consignment, memo_ids):
    if (
        routing.get("is_active") is False or not _point(routing)
        or consignment.get("status", "Pending") not in PENDING
        or consignment.get("deliveryLocation") or consignment.get("released")
    ):
        return None
    receiver = dict(consignment.get("receiver") or {})
    receiver["address"] = receiver.get("address") or routing.get("receiverAddress") or ""
    stop = _address_stop(receiver, routing, memo_ids)
    if stop:
        stop.cno = consignment.get("cno") or stop.id
    return stop


def _address_stop(receiver, routing, memo_ids):
    match = consignment_match_info(receiver)
    if not match["match_key"]:
        return None
    match["match_key"] = ATTACHED_BUILDING_NUMBER.sub(r"\1 ", match["match_key"])
    address = match["match_address"]
    full_address = receiver.get("fullAddress") or address
    group = routing_group(routing)
    return Stop(
        routing, match, business_name(address), set(ENTRANCE.findall(full_address.lower())),
        door_numbers(loose_key(match["match_key"])), memo_ids, group, _point(group or routing), full_address,
    )


def _relationship(a, b, *, review_addresses=False):
    """0 for distinct, 1 for review, 2 for a clear same-place match."""
    if conflicting_site(a.address, b.address):
        return 0
    pa, pb = a.match["pincode"], b.match["pincode"]
    if review_addresses and (not pa or pa != pb):
        return 0
    if a.entrances != b.entrances and a.entrances and b.entrances:
        return 0
    na, nb = a.site_numbers, b.site_numbers
    if review_addresses:
        units_a, units_b = _units(a.address), _units(b.address)
        if units_a and units_b and units_a != units_b:
            return 0
        # "Unit 17A" and "Plot 18/2A" identify different levels of a site.
        # Compare plot numbers separately, and require consent for missing units.
        na = na - {loose_key(unit) for unit in units_a}
        nb = nb - {loose_key(unit) for unit in units_b}
    if na and nb and not (na <= nb or nb <= na):
        return 0
    # A shared street address or building number can cover unrelated tenants.
    same_business = (
        a.business == b.business
        and len(set(a.business.split()) - GENERIC_WORDS) >= 2
    )
    # Longer first clauses can include a landmark or the OCR'd building name.
    includes_business = (
        len(a.business.split()) >= 2 and len(b.business.split()) >= 2
        and (a.business.startswith(b.business + " ") or b.business.startswith(a.business + " "))
    )
    if a.group and b.group and a.group["id"] == b.group["id"] and a.point == b.point:
        return 2
    # Nearby pins for the same named business can be reviewed despite an
    # inconsistent PIN code. Explicit conflicts in gate or building number
    # still keep parcels separate.
    if pa and pb and pa != pb:
        return int(same_business and haversine_distance(*a.point, *b.point) <= MAX_PINCODE_REVIEW_SPREAD_KM)
    shared_memo = bool(a.memo_ids & b.memo_ids)
    if a.business and b.business and a.business != b.business and not includes_business and not shared_memo:
        if review_addresses:
            # OCR may have misspelled the company. Apply both cache checks
            # before even suggesting that two differently named labels belong together.
            left, right = name_match_words(a.business), name_match_words(b.business)
            if (min(len(left), len(right)) >= 2
                    and name_words_in_text(left, b.business) and name_words_in_text(right, a.business)
                    and safe_cache_similarity(normalize_address(a.match["match_address"]),
                                              normalize_address(b.match["match_address"]))):
                return 1
        return 0
    match = drs_match(a.match, b.match)
    same_site = bool(na & nb) or match == "exact" or shared_memo
    if review_addresses:
        same_site = (same_site or bool(units_a & units_b)) and units_a == units_b
    if match and same_site and (same_business or includes_business or shared_memo or match == "phone"):
        return 2 if a.entrances == b.entrances else 1
    if (
        (same_business or includes_business or shared_memo)
        and pa and pa == pb
        and (match or fuzz.token_set_ratio(a.match["match_key"], b.match["match_key"]) >= 75)
        and (review_addresses or haversine_distance(*a.point, *b.point) <= MAX_REVIEW_SPREAD_KM)
    ):
        return 1
    return 0


def _review_stop(index, address, full_address, pincode):
    receiver = {"address": address, "fullAddress": full_address,
                "addressComponents": {"postal_code": pincode}}
    stop = _address_stop(receiver, {"consignmentId": index}, set())
    if stop:
        # The geocoding address can omit the plot number from the original label.
        full_key = ATTACHED_BUILDING_NUMBER.sub(r"\1 ", match_key(stop.address))
        stop.site_numbers.update(door_numbers(loose_key(full_key)))
        stop.entrances.update(ENTRANCE.findall(address.lower()))
    return stop


def _saved_plot_numbers(text):
    # Keep trailing letters for merges. The DRS lookup can tolerate a missing
    # letter in OCR, but two known plots like 18/2A and 18/2B are distinct.
    text = UNIT_NUMBER.sub(" ", ENTRANCE.sub(" ", text))
    return door_numbers(ATTACHED_BUILDING_NUMBER.sub(r"\1 ", match_key(text)))


def _saved_pin_match(left, right):
    # Saved pins have no delivery GPS evidence. A common street or identical
    # cleaned cache key must never hide a different gate, unit or plot.
    gap = distance_meters(left.latitude, left.longitude, right.latitude, right.longitude)
    nearby = gap is not None and gap <= SAME_BUILDING_RADIUS_METERS
    company = same_business(left.address, right.address)
    shared = left.sharedSpelling and right.sharedSpelling
    incomplete = left.pincode != right.pincode
    if conflicting_site(left.address, right.address) or conflicting_site(left.normalized, right.normalized):
        return "different"
    for extract in (ENTRANCE.findall, _units, BUILDING_NUMBER.findall, _saved_plot_numbers):
        # Check the original label independently so a shared cleaned address
        # cannot mask a conflict. Also check legacy records with only a key.
        for source in ("address", "normalized"):
            a = set(extract(getattr(left, source).lower()))
            b = set(extract(getattr(right, source).lower()))
            if a and b and a != b:
                if extract != _saved_plot_numbers or not (a <= b or b <= a):
                    return "different"
            incomplete |= a != b
    # A business at one site can be described by very different landmarks.
    # This can only nominate a pair for human review, never authorize reuse.
    suggest = company and (nearby or (shared and gap is not None and gap <= 200))
    if left.pincode and right.pincode and left.pincode != right.pincode:
        return "possible" if suggest else "different"
    a, b = (_review_stop(i, label.address, label.address, label.pincode)
            for i, label in enumerate((left, right)))
    if not a or not b:
        return "possible" if left.normalized == right.normalized else "different"
    # Preserve older exact copies without postal codes. A missing detail on
    # just one label needs review, even if both normalized strings are equal.
    if extract_pincode(left.address) != extract_pincode(right.address):
        incomplete = True
    if a.match["match_key"] == b.match["match_key"]:
        return "possible" if incomplete else "strong"
    score = _relationship(a, b, review_addresses=True)
    if score == 2 and not incomplete:
        return "strong"
    if suggest or score or (left.normalized == right.normalized and not (left.pincode and right.pincode)):
        return "possible"
    return "different"


def match_saved_pin_pairs(pairs):
    return [_saved_pin_match(left, right) for left, right in pairs]


def match_review_addresses(labels):
    """Group distinct labels without reading or teaching the cache.

    The report and the save handler enforce both pairwise GPS limits separately.
    First form unambiguous strong groups, then offer weaker groups for opt-in.
    No match can bridge two incompatible buildings.
    """
    by_pincode = defaultdict(list)
    for index, label in enumerate(labels):
        stop = _review_stop(index, label.address, label.fullAddress, label.pincode)
        if not stop:
            continue
        by_pincode[label.pincode].append(stop)

    def combine(units, minimum):
        groups = []
        for unit in units:
            choices = [group for group in groups if all(
                _relationship(a, b, review_addresses=True) >= minimum for a in unit for b in group
            )]
            if len(choices) == 1:
                choices[0].extend(unit)
            else:
                groups.append(list(unit))
        return groups

    result = []
    for stops in by_pincode.values():
        strong = combine([[stop] for stop in stops], 2)
        core = {stop.id: group[0].id for group in strong for stop in group}
        for group in combine(sorted(strong, key=len, reverse=True), 1):
            if len(group) > 1:
                result.append({"members": [s.id for s in group], "strong": [core[s.id] for s in group]})
    return result


def _clusters(stops, editing=False, *, visits=False):
    """Only accept a candidate if it matches every existing member.

    A vague label must never join two conflicting addresses transitively.
    """
    # An explicit ungroup can restore the exact same coordinates. Do not
    # recombine that visit in the editor or on the next optimization.
    separate = [s for s in stops if s.group and s.group.get("separate")]
    if separate:
        return ([[s] for s in separate] if editing or visits else []) + _clusters(
            [s for s in stops if not (s.group and s.group.get("separate"))], editing, visits=visits)
    saved = defaultdict(list)
    for stop in stops:
        if stop.group:
            saved[(stop.group["id"], stop.point)].append(stop)
    clusters = [] if editing else list(saved.values())
    units = list(saved.values()) if editing else []
    units.extend([stop] for stop in sorted((s for s in stops if not s.group), key=lambda s: (
        not s.entrances, not s.site_numbers, s.sequence or math.inf, s.id,
    )))
    for unit in units:
        matches = [(index, [_relationship(stop, other) for stop in unit for other in group])
                   for index, group in enumerate(clusters)]
        choices = [(min(scores), index) for index, scores in matches if min(scores) >= (2 if visits else 1)]
        strongest = max((score for score, _ in choices), default=0)
        equally_likely = [index for score, index in choices if score == strongest]
        if len(equally_likely) != 1:
            clusters.append(unit)
        else:
            clusters[equally_likely[0]].extend(unit)

    if visits:
        return clusters

    # A parcel may have tied during address clustering. If a unique PIN-code
    # review already offers its exact pin, include it when every address fits.
    split_reviews = [
        group for group in clusters if _has_pincode_conflict(group) and len(_by_pin(group)) > 1
    ]
    for single in (group for group in clusters if len(group) == 1 and not group[0].group):
        stop = single[0]
        choices = [group for group in split_reviews
                   if _point_key(stop.point) in _by_pin(group)
                   and all(_relationship(stop, other) for other in group)]
        if len(choices) == 1:
            choices[0].append(single.pop())

    return [
        sorted(group, key=lambda s: (s.sequence or math.inf, s.id))
        for group in clusters if group and (editing or len(group) > 1)
    ]


def _point_key(point):
    return tuple(round(value, 6) for value in point)


def _by_pin(stops):
    pins = defaultdict(list)
    for stop in stops:
        pins[_point_key(stop.point)].append(stop)
    return pins


def _has_pincode_conflict(stops):
    return len({s.match["pincode"] for s in stops if s.match["pincode"]}) > 1


def _majority_on_split_pin(stops):
    pins = _by_pin(stops)
    if len(pins) < 2:
        return []
    majority = max(pins.values(), key=len)
    return majority if len(majority) * 2 > len(stops) else []


def _key(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]


def _pin_choices(stops):
    return [
        {
            "id": members[0].id,
            "latitude": members[0].point[0],
            "longitude": members[0].point[1],
            "sequenceOrder": members[0].sequence,
            "parcelCount": len(members),
            "consignmentIds": [member.id for member in members],
        }
        for members in _by_pin(stops).values()
    ]


def _review(stops):
    pins = _pin_choices(stops)
    pincode_mismatch = _has_pincode_conflict(stops)
    majority = _majority_on_split_pin(stops) if pincode_mismatch else []
    return {
        "id": _key(sorted((s.id, s.point, s.address, s.match["match_key"], s.match["pincode"],
                           sorted(s.entrances), s.group and s.group["id"]) for s in stops)),
        "label": stops[0].match["match_address"].split(",", 1)[0],
        "parcelCount": len(stops),
        "pins": pins,
        "pincodeMismatch": pincode_mismatch,
        "recommendedPinId": majority[0].id if majority else None,
    }


def _matching_verified_entries(stops, cache):
    addresses = {normalize_address(s.match["match_address"]) for s in stops}
    ids = {s.routing.get("geocode_cache_id") for s in stops}
    for cache_id, entry in cache.items():
        if not entry.get("verified") or not _point(entry):
            continue
        primary = entry.get("address_normalized")
        spellings = {primary, *(entry.get("address_normalized_variants") or [])}
        if addresses.isdisjoint(spellings):
            continue
        label = entry.get("address_raw") or primary or ""
        pincode = extract_pincode(label)
        entrances = set(ENTRANCE.findall(label.lower()))
        numbers = door_numbers(loose_key(match_key(ATTACHED_BUILDING_NUMBER.sub(r"\1 ", label))))
        if any(
            (pincode and s.match["pincode"] and pincode != s.match["pincode"])
            or entrances != s.entrances
            or (numbers and s.site_numbers and not (numbers <= s.site_numbers or s.site_numbers <= numbers))
            for s in stops
        ):
            continue
        # A fuzzy loan may have added a label as a variant to another site.
        # Its primary label needs to fit this cluster as well.
        if primary not in addresses and (
            cache_id not in ids or not any(
                business_name(label) == s.business for s in stops if s.business
            )
        ):
            continue
        yield cache_id, entry


def _verified_pins(stops, cache):
    points = (_point(entry) for _, entry in _matching_verified_entries(stops, cache))
    return list({_point_key(point): point for point in points}.values())


def _automatic_pin(stops, cache):
    if _has_pincode_conflict(stops) or not all(
        _relationship(a, b) == 2 for a, b in combinations(stops, 2)
    ):
        return None

    prior = {s.group["id"]: s.point for s in stops if s.group}
    if len(prior) == 1:
        point = next(iter(prior.values()))
        return point if all(s.point == point for s in stops) else None
    if len(prior) > 1:
        return None

    # A deliberate admin move for this run outranks automatic grouping.
    # Never choose between two different admin decisions or move an
    # unrelated entrance on a weak match (guarded above).
    admin_points = {s.point for s in stops if s.routing.get("geocode_source") == "admin"
                    and s.routing.get("locationOverridden")}
    if admin_points:
        return next(iter(admin_points)) if len(admin_points) == 1 else None

    verified = _verified_pins(stops, cache)
    if len(verified) == 1:
        return verified[0]
    if len(verified) > 1:
        return None
    if len(_by_pin(stops)) == 1:
        return stops[0].point
    return None


def _write_group(tx, refs, stops, point, *, split_id=None, separate=False):
    if not point or not local_coordinates(*point):
        raise StaleGrouping("Choose a destination inside the Bengaluru service area.")
    old_ids = {s.group["id"] for s in stops if s.group}
    group_id = split_id or (next(iter(old_ids)) if len(old_ids) == 1 else _key(sorted(s.id for s in stops)))
    for stop in stops:
        raw = stop.routing
        group = {
            "id": group_id,
            "drsId": raw["drsId"],
            "latitude": point[0],
            "longitude": point[1],
            "baseLatitude": raw["latitude"],
            "baseLongitude": raw["longitude"],
            "baseAddress": raw.get("receiverAddress"),
            "baseOverrideAt": raw.get("overriddenAt"),
        }
        if separate:
            group["separate"] = True
        if stop.group != group:
            tx.update(refs[stop.id], {"deliveryPinGroup": group})
        stop.routing["deliveryPinGroup"] = group
    return any(stop.point != point for stop in stops)


def _where(collection, field, op, value):
    return collection.where(filter=FieldFilter(field, op, value))


def _sheet(client, drs_id, tx):
    ref = client.collection("drs_sheets").document(drs_id)
    snap = ref.get(transaction=tx)
    if not snap.exists:
        raise LookupError("DRS sheet not found.")
    return ref, snap.to_dict()


def _closed(sheet):
    return sheet.get("routingStatus") == "COMPLETED" or sheet.get("status") == "completed"


def _load(client, drs_id, tx=None, *, editing=False, list_mode=False):
    refs, routing, consignments, members = {}, {}, {}, defaultdict(set)
    for doc in _where(client.collection(ROUTING_COLLECTION), "drsId", "==", drs_id).get(transaction=tx):
        row = doc.to_dict()
        if row.get("consignmentId") == doc.id:
            refs[doc.id] = doc.reference
            routing[doc.id] = row
    for doc in _where(client.collection(CONSIGNMENTS_COLLECTION), "drsId", "==", drs_id).get(transaction=tx):
        data = doc.to_dict()
        consignments[data.get("consignmentId") or doc.id] = data
    memo = client.collection("drs_address_memo").document(drs_id).get(transaction=tx)
    for memo_id, entry in (memo.to_dict() or {}).get("entries", {}).items():
        for cid in entry.get("consignment_ids") or []:
            members[cid].add(memo_id)
    stops = [_stop(row, consignments[cid], members[cid])
             for cid, row in routing.items() if cid in consignments]
    statuses = {cid: con.get("status") for cid, con in consignments.items()}
    eligible = [s for s in stops if s]
    return refs, routing, statuses, _visits(eligible) if list_mode else _clusters(eligible, editing=editing)


def _visits(stops):
    # Saved decisions take precedence. Only compare unsaved addresses at
    # the same pin, and never collapse a review-only match into one visit.
    candidates = defaultdict(list)
    for stop in stops:
        candidates[stop.point].append(stop)
    return [v for bucket in candidates.values() for v in _clusters(bucket, visits=True)]


def _visit_key(stops):
    return _key(sorted((s.id, s.point, s.address, s.match["match_key"], s.match["pincode"],
                        s.group and s.group["id"], _point(s.routing), str(s.routing.get("overriddenAt")))
                       for s in stops))


def list_delivery_visits(drs_id):
    client = get_fs_client()
    _sheet(client, drs_id, None)
    _, _, _, visits = _load(client, drs_id, list_mode=True)
    return [{"key": _visit_key(stops), "ids": [s.id for s in stops],
             "latitude": stops[0].point[0], "longitude": stops[0].point[1]} for stops in visits]


def change_delivery_visit(change):
    """Move a whole stop or one member, using only current server-owned pins."""
    client = get_fs_client()

    @firestore.transactional
    def apply(tx):
        ref, sheet = _sheet(client, change.drsId, tx)
        if change.executiveId is not None:
            today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()
            owner = sheet.get("executiveId")
            if owner is None:
                owner = sheet.get("operatorId")
            if owner != change.executiveId or (sheet.get("date") or today) < today:
                raise GroupingUnavailable("This DRS is read only.")
        if (_closed(sheet) or sheet.get("routingStatus") == "OPTIMIZING"
                or (sheet.get("locationPrep") or {}).get("pending")):
            raise GroupingUnavailable("This DRS is closed or locations are being prepared or optimized.")
        refs, routing, _, visits = _load(client, change.drsId, tx, list_mode=True)
        current = {_visit_key(v): v for v in visits}
        source, target = current.get(change.source), current.get(change.destination)
        if not source or (change.destination and (not target or target is source)):
            raise StaleGrouping("These stops changed. Review the updated list.")
        moving = [s for s in source if s.id == change.parcelId] if change.parcelId else source
        if not moving or (change.parcelId and len(source) < 2):
            raise StaleGrouping("Select a current member of this stop.")
        # Never reuse a group id that still belongs to a parcel left behind.
        if target:
            if change.confirmSameEntrance is not True:
                raise GroupingUnavailable("Confirm that all parcels share one entrance.")
            members = target + moving
            visit_id = _key(["visit", change.source, change.destination, change.parcelId])
            _write_group(tx, refs, members, target[0].point, split_id=visit_id)
        elif change.parcelId:
            stop = moving[0]
            _write_group(tx, refs, moving, _point(routing[stop.id]),
                         split_id=_key(["separate", change.source, stop.id]), separate=True)
        else:
            raise StaleGrouping("Choose a destination or one parcel to ungroup.")
        _record_pin_edit(tx, ref)

    apply(client.transaction())


def _cache_for_clusters(client, clusters, tx):
    """Read the shared cache without recording a hit or learning a spelling."""
    cache = client.collection("geocode_cache")
    stops = [s for group in clusters for s in group]
    ids = {s.routing.get("geocode_cache_id") for s in stops}
    refs = [cache.document(cid) for cid in sorted(ids - {None, ""})]
    entries = {doc.id: doc.to_dict() for doc in client.get_all(refs, transaction=tx)
               if doc.exists} if refs else {}
    addresses = sorted({normalize_address(s.match["match_address"]) for s in stops} - {""})
    for offset in range(0, len(addresses), 30):
        values = addresses[offset:offset + 30]
        for field, op in (("address_normalized", "in"), ("address_normalized_variants", "array_contains_any")):
            for doc in _where(cache, field, op, values).get(transaction=tx):
                entries[doc.id] = doc.to_dict()
    return entries


def prepare_sorting_groups(drs_id, drs_no, run_id=None):
    """Apply clear matches and return the same route pins to the sorter."""
    client = get_fs_client()

    @firestore.transactional
    def prepare(tx):
        drs_ref, sheet = _sheet(client, drs_id, tx)
        if sheet.get("drsNo") != drs_no or _closed(sheet):
            raise GroupingUnavailable("This DRS cannot be optimized.")
        check_optimization(sheet, run_id)
        refs, routing, statuses, clusters = _load(client, drs_id, tx)
        # Resolved groups don’t need another global-cache lookup.
        new = [group for group in clusters if not any(s.group for s in group)
               and not _has_pincode_conflict(group)
               and all(_relationship(a, b) == 2 for a, b in combinations(group, 2))]
        cache = _cache_for_clusters(client, new, tx)
        pins_changed = False
        for group in clusters:
            point = _automatic_pin(group, cache)
            if point:
                pins_changed = _write_group(tx, refs, group, point) or pins_changed
        if pins_changed:
            tx.update(drs_ref, RESET_ROUTE_GEOMETRY)
        return routing, statuses

    return prepare(client.transaction())


def preview_split_pins(drs_id):
    client = get_fs_client()
    _, sheet = _sheet(client, drs_id, None)
    if _closed(sheet) or sheet.get("routingStatus") == "OPTIMIZING":
        return []
    _, _, _, groups = _load(client, drs_id)
    return [_review(group) for group in groups if len(_by_pin(group)) > 1]


def apply_split_pin(drs_id, review_id, pin_id):
    """Accept only a pin from a still-current review of pending parcels."""
    client = get_fs_client()

    @firestore.transactional
    def apply(tx):
        drs_ref, sheet = _sheet(client, drs_id, tx)
        if _closed(sheet) or sheet.get("routingStatus") == "OPTIMIZING":
            raise GroupingUnavailable("This DRS is closed or being optimized.")
        refs, _, _, groups = _load(client, drs_id, tx)
        for group in groups:
            if len(_by_pin(group)) < 2 or _review(group)["id"] != review_id:
                continue
            pin = next((p for p in _pin_choices(group) if p["id"] == pin_id), None)
            if pin:
                _write_group(tx, refs, group, (pin["latitude"], pin["longitude"]))
                tx.update(drs_ref, RESET_ROUTE_GEOMETRY)
                return
        raise StaleGrouping("These pins changed. Review the current pins and try again.")

    apply(client.transaction())


def _cache_pin(cache_id, entry):
    formatted = entry.get("formatted_address") or ""
    address = entry.get("address_raw") or formatted or entry.get("address_normalized")
    pincode = extract_pincode(formatted)
    if pincode and address and not extract_pincode(address):
        address = f"{address}, {pincode}"
    return {"id": cache_id, "address": address, "latitude": entry["latitude"], "longitude": entry["longitude"]}


def search_verified_pins(query, preferred_pincode=None):
    """Show distinct destinations, preferring the label's area without hiding alternatives."""
    matches = {}
    for entry, pincode in search_verified_entries(query):
        point = _point(entry)
        address = entry.get("address_raw") or entry.get("formatted_address") or entry.get("address_normalized")
        if not point or not address:
            continue
        rank = (bool(preferred_pincode and pincode != preferred_pincode),
                not address.casefold().startswith(query.casefold()), len(address), address)
        key = _point_key(point)
        if key not in matches or rank < matches[key][0]:
            matches[key] = (rank, {"address": address, "pincode": pincode,
                                   "latitude": point[0], "longitude": point[1]})
    return [pin for _, pin in sorted(matches.values(), key=lambda match: match[0])[:6]]


def read_nearby_verified_pins(latitude, longitude, radius_meters):
    pins = []
    for distance, cache_id, entry in nearby_verified_entries(latitude, longitude, radius_meters):
        if not _point(entry):
            continue
        pin = _cache_pin(cache_id, entry)
        if pin["address"]:
            pins.append({**pin, "distanceMeters": round(distance)})
    return pins


def preview_editable_pins(drs_id):
    client = get_fs_client()
    _, sheet = _sheet(client, drs_id, None)
    if _closed(sheet) or sheet.get("routingStatus") == "OPTIMIZING":
        raise GroupingUnavailable("This DRS is closed or being optimized.")
    _, _, _, groups = _load(client, drs_id, editing=True)
    cache = _cache_for_clusters(client, groups, None)
    reviews = []
    for group in groups:
        review = _review(group)
        by_id = {stop.id: stop for stop in group}
        for pin in review["pins"]:
            pin["parcels"] = [
                {"cno": by_id[cid].cno or cid, "address": by_id[cid].address}
                for cid in pin["consignmentIds"]
            ]
        verified = [_cache_pin(cache_id, entry) for cache_id, entry in _matching_verified_entries(group, cache)
                    if not any(conflicting_site(s.address, entry.get("address_raw") or "") for s in group)]
        majority = _majority_on_split_pin(group)
        reviews.append({
            **review,
            "address": group[0].address,
            "recommendedPinId": majority[0].id if majority else None,
            "verifiedPins": verified,
        })
    return sorted(reviews, key=lambda review: (len(review["pins"]) < 2, review["label"].casefold(), review["id"]))


def _record_pin_edit(tx, drs_ref):
    tx.update(drs_ref, {**RESET_ROUTE_GEOMETRY, "pinEditsSinceOptimize": firestore.Increment(1)})


def stack_delivery_pins(drs_id, pins, destination_id, confirmed):
    """An explicit DRS-only shared entrance can span different address suggestions."""
    requested = {pin.pinId: pin.reviewId for pin in pins}
    if len(requested) < 2 or len(requested) != len(pins) or destination_id not in requested:
        raise StaleGrouping("Choose different stops and include the destination.")
    if confirmed is not True:
        raise GroupingUnavailable("Confirm these parcels share one delivery entrance.")
    client = get_fs_client()

    @firestore.transactional
    def apply(tx):
        drs_ref, sheet = _sheet(client, drs_id, tx)
        if _closed(sheet) or sheet.get("routingStatus") == "OPTIMIZING":
            raise GroupingUnavailable("This DRS is closed or being optimized.")
        refs, _, _, groups = _load(client, drs_id, tx, editing=True)
        selected = []
        found = set()
        destination = None
        for group in groups:
            if not any(stop.id in requested for stop in group):
                continue
            review = _review(group)
            members = {stop.id: stop for stop in group}
            for pin in review["pins"]:
                key = pin["id"]
                if requested.get(key) != review["id"]:
                    continue
                found.add(key)
                selected.extend(members[cid] for cid in pin["consignmentIds"])
                if key == destination_id:
                    destination = members[key].point
        if found != set(requested) or destination is None:
            raise StaleGrouping("These stops changed. Review the current pins and try again.")
        # Never use client coordinates or treat a visually overlapping marker as a member.
        # Even coincident stops may become one visit for the first time.
        _write_group(tx, refs, selected, destination)
        _record_pin_edit(tx, drs_ref)

    apply(client.transaction())


def edit_delivery_pin_group(drs_id, review_id, *, pin_id=None, verified_id=None, location=None,
                            source_pin_id=None, selected_pin_ids=None, parcel_ids=None, confirmed=False):
    client = get_fs_client()

    @firestore.transactional
    def apply(tx):
        drs_ref, sheet = _sheet(client, drs_id, tx)
        if _closed(sheet) or sheet.get("routingStatus") == "OPTIMIZING":
            raise GroupingUnavailable("This DRS is closed or being optimized.")
        refs, _, _, groups = _load(client, drs_id, tx, editing=True)
        group = next((group for group in groups if _review(group)["id"] == review_id), None)
        if group is None:
            raise StaleGrouping("These parcels changed. Select the current pins and try again.")
        choices = {pin["id"]: pin for pin in _pin_choices(group)}
        target = choices.get(pin_id)
        selected = group
        split_id = None
        if parcel_ids is not None:
            source = choices.get(source_pin_id)
            ids = set(parcel_ids)
            point = _point(location or {})
            if (not source or not ids or len(ids) != len(parcel_ids) or not ids < set(source["consignmentIds"])
                    or selected_pin_ids is not None or pin_id or verified_id or not point
                    or _point_key(point) in _by_pin(group)):
                raise StaleGrouping("Choose part of one stop and a new location for those parcels.")
            selected = [stop for stop in group if stop.id in ids]
            split_id = _key(["split", review_id, sorted(ids)])
        elif selected_pin_ids is not None:
            # Bind every source and the destination to the current review in this transaction.
            chosen = set(selected_pin_ids)
            if (source_pin_id is not None or len(chosen) < 2 or len(chosen) != len(selected_pin_ids)
                    or not chosen.issubset(choices) or (pin_id and pin_id not in chosen)
                    or (not pin_id and not verified_id and confirmed is not True)):
                raise StaleGrouping("Select compatible pins and confirm their destination.")
            ids = {cid for key in chosen for cid in choices[key]["consignmentIds"]}
            selected = [stop for stop in group if stop.id in ids]
        elif source_pin_id is not None:
            source = choices.get(source_pin_id)
            if source is None or source_pin_id == pin_id:
                raise StaleGrouping("Choose a current source pin and a different destination.")
            ids = set(source["consignmentIds"])
            if target:
                ids.update(target["consignmentIds"])
            selected = [stop for stop in group if stop.id in ids]
        if pin_id:
            point = _point(target) if target else None
        elif verified_id:
            doc = client.collection("geocode_cache").document(verified_id).get(transaction=tx)
            entries = {verified_id: doc.to_dict()} if doc.exists else {}
            match = next(_matching_verified_entries(selected, entries), None)
            point = _point(match[1]) if match else None
            if (not match or point != _point(location or {})
                    or any(conflicting_site(s.address, match[1].get("address_raw") or "") for s in selected)):
                raise StaleGrouping("The verified pin changed. Review the current pin and try again.")
        else:
            point = _point(location or {})
        if point is None:
            raise StaleGrouping("Choose a valid destination for these parcels.")
        if _write_group(tx, refs, selected, point, split_id=split_id):
            _record_pin_edit(tx, drs_ref)

    apply(client.transaction())
