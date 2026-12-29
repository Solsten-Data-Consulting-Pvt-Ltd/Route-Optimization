"""Sorting pipeline — port of the hermes-sort Cloud Function."""

import logging
from collections import defaultdict
from types import SimpleNamespace

import pygeohash as pgh

from app.config import MAX_ROWS_PER_UPDATE
from app.db import feature_flags
from app.db.routing_runs import record_routing_run

from app.db.bigquery import (
    deactivate_duplicate_routing_rows,
    fetch_active_rows_for_drs,
    fetch_assigned_rows_for_drs,
    write_group_assignments,
)
from app.db.firestore import (
    StaleOptimization,
    get_completion_times,
    get_drs_starting_point,
    require_current_optimization,
    upsert_routing_from_sorting,
)
from app.services.tsp import solve_route_order
from app.services.delivery_pin_groups import prepare_sorting_groups, routing_group
from app.services.service_area import local_coordinates

logger = logging.getLogger(__name__)

LOCKED_STATUSES = {"Delivered", "Not_Delivered"}  # driver already visited these — do not renumber


def _road_distance_enabled():
    try:
        return feature_flags.road_distance_routing()
    except Exception:
        logger.exception("roadDistanceRouting flag check failed; using straight lines")
        return False


def _road_provider():
    try:
        return feature_flags.road_distance_provider()
    except Exception:
        logger.exception("roadDistanceProvider flag check failed; using osrm")
        return "osrm"


def _road_matrix(start_lat, start_lon, stops, stats_out):
    """Road-distance table over [start] + stops, or None to use straight
    lines. Never raises: any failure means straight lines, as before.

    Provider (featureFlags/roadDistanceProvider): "google" explicitly as
    before; "shadow" builds the Google table as before and only logs how far
    OSRM is from it; "osrm" (default) takes every pair from our OSRM server, with no
    Google call. If OSRM cannot be used at all the DRS is planned on straight
    lines and an alert goes to the project's Google Chat space."""
    provider = _road_provider()
    try:
        points = [(float(start_lat), float(start_lon))] + [
            (float(r.latitude), float(r.longitude)) for r in stops]
        if provider not in ("google", "shadow"):
            from app.services import alerts, osrm

            try:
                matrix, stats = osrm.build_distance_matrix_osrm(points)
            except Exception as e:
                logger.exception("OSRM road matrix failed; using straight lines")
                stats_out.update({"provider": "osrm", "osrm_errors": 1, "points": len(points),
                                  "distance_source": "straight_line"})
                alerts.send_alert(
                    "osrm_matrix_failed",
                    f"OSRM could not answer while optimizing a DRS ({e}). "
                    "That DRS was planned on straight-line distances. Check the OSRM server.")
                return None
        else:
            from app.services.road_matrix import build_distance_matrix

            road = {} if provider == "shadow" else None
            matrix, stats = build_distance_matrix(points, road_out=road)
            stats["provider"] = provider
            if provider == "shadow":
                from app.services import osrm

                stats.update(osrm.shadow_stats(points, road))
        stats_out.update(stats)
        stats_out["distance_source"] = "road" if stats["road_pairs"] else "straight_line"
        return matrix if stats["road_pairs"] else None
    except Exception:
        logger.exception("Road distance matrix failed; using straight lines")
        stats_out["distance_source"] = "straight_line"
        return None


def pick_restart_point(rows, completed_at):
    """Where a re-optimize after the driver has started should plan from: the
    pin of the stop he finished most recently (Delivered / Not_Delivered,
    latest completion time). None when nothing is finished yet, or no
    finished stop has both a pin and a known time - then the hub is used,
    as before. Ties on time break by consignment id (repeatable)."""
    best = None
    for r in rows:
        if getattr(r, "status", None) not in LOCKED_STATUSES:
            continue
        when = completed_at.get(r.consignmentId)
        if when is None or r.latitude is None or r.longitude is None:
            continue
        key = (when, str(r.consignmentId))
        if best is None or key > best[0]:
            best = (key, r)
    if best is None:
        return None
    r = best[1]
    return {"latitude": float(r.latitude), "longitude": float(r.longitude),
            "consignmentId": r.consignmentId}


def _restart_point_for(rows, drs_no):
    """Reads completion times for the finished stops and picks the restart
    point. Never raises: any failure means the hub, as before."""
    done_ids = [r.consignmentId for r in rows if getattr(r, "status", None) in LOCKED_STATUSES]
    if not done_ids:
        return None
    try:
        return pick_restart_point(rows, get_completion_times(done_ids))
    except Exception:
        logger.exception("Could not read completion times for DRS %s; planning from the hub", drs_no)
        return None


def compute_groups_and_sequence(rows, drs_no, start_meta, use_road=False, stats_out=None,
                                restart_point=None):
    """Solves the route order with OR-Tools, then assigns:
      - geohash_group_id: rows are still clustered by locality geohash
      - planned_sequence_order: the row's position in the overall solved route
      - planned_inside_cluster_sequence: position within its own cluster

    Consignments already visited by the driver (status "Delivered" or
    "Not_Delivered") are not re-optimized; they hold on to the sequence slot
    they already occupy, and the pending stops (In_Transit / Out_For_Delivery /
    not yet attempted) are laid out into whatever slots remain.

    actual_* fields are initialized to match planned_* — they represent what
    actually happened on the ground and are expected to diverge over time
    (e.g. a driver skips a stop), but start out identical to the plan.
    """
    total_slots = len(rows)

    delivered_rows = [r for r in rows if getattr(r, "status", None) in LOCKED_STATUSES]
    pending_rows = [r for r in rows if getattr(r, "status", None) not in LOCKED_STATUSES]

    occupied_slots = set()
    for r in delivered_rows:
        slot = getattr(r, "actual_sequence_order", None)
        if slot:
            occupied_slots.add(slot)
        else:
            logger.warning(
                "Locked consignment %s has no existing sequence order; "
                "it will not hold a fixed slot.", r.consignmentId
            )

    usable_pending = [
        r for r in pending_rows
        if r.latitude is not None and r.longitude is not None and r.geohash_exact_loc
    ]
    skipped = len(pending_rows) - len(usable_pending)
    if skipped:
        logger.warning(
            "Skipping %d pending row(s) missing lat/lon/geohash for DRS %s.", skipped, drs_no
        )

    if not usable_pending:
        return []

    # Validate the actual solver input, after any delivery group substitution.
    # Never compute or persist a partial order for a sheet with a distant pin.
    if any(not local_coordinates(r.latitude, r.longitude) for r in usable_pending):
        raise StaleOptimization("A delivery pin is outside the Bengaluru service area.")

    start_lat = start_meta.get("latitude") if start_meta else None
    start_lon = start_meta.get("longitude") if start_meta else None
    start_addr = start_meta.get("starting_address") if start_meta else "UNKNOWN"

    if not start_lat or not start_lon:
        logger.warning(
            "DRS %s has no starting coordinates in drs_starting_point. Using first stop as hub.",
            drs_no,
        )
        start_lat = usable_pending[0].latitude
        start_lon = usable_pending[0].longitude
        start_addr = start_addr or "UNKNOWN"

    # Re-optimize after the driver has started: plan the remaining stops from
    # the stop he finished last, not from the hub (otherwise stops near the
    # hub jump ahead of where he already is - DHRD10238, 18 Nov). The stored
    # starting_* fields below stay the DRS's hub.
    solve_lat, solve_lon = start_lat, start_lon
    if restart_point:
        solve_lat, solve_lon = restart_point["latitude"], restart_point["longitude"]
        logger.info("DRS %s: planning remaining stops from last completed stop %s",
                    drs_no, restart_point.get("consignmentId"))
    if stats_out is not None:
        stats_out["planned_from"] = (
            f"last_completed:{restart_point.get('consignmentId')}" if restart_point else "hub")

    # Solve one node per confirmed delivery visit, then give each parcel
    # its own numbered slot in the normal driver workflow.
    visits = {}
    for row in usable_pending:
        group_id = getattr(row, "delivery_group_id", None)
        key = (group_id, row.latitude, row.longitude) if group_id else row.consignmentId
        visits.setdefault(key, []).append(row)
    visit_members = {members[0].consignmentId: members for members in visits.values()}
    waypoints = [members[0] for members in visits.values()]

    # Road distances (featureFlags/roadDistanceRouting): the 11 -> 12 -> 13
    # case, where 12 looks close in a straight line but is far by road.
    matrix = None
    if use_road:
        matrix = _road_matrix(solve_lat, solve_lon, waypoints,
                              stats_out if stats_out is not None else {})
    ordered_visits = solve_route_order(solve_lat, solve_lon, waypoints, distance_matrix_m=matrix)
    ordered_pending = [row for visit in ordered_visits for row in visit_members[visit.consignmentId]]

    # Slots not held by a delivered parcel, in ascending order.
    remaining_slots = [s for s in range(1, total_slots + 1) if s not in occupied_slots]

    if len(remaining_slots) != len(ordered_pending):
        logger.warning(
            "DRS %s: %d remaining slot(s) but %d pending row(s) to place — "
            "numbering may not land exactly on 1..%d.",
            drs_no, len(remaining_slots), len(ordered_pending), total_slots,
        )

    inside_cluster_counts = defaultdict(int)
    updates = []

    for slot, row in zip(remaining_slots, ordered_pending):
        group_id = f"{drs_no}_{row.geohash_locality_loc}"
        inside_cluster_counts[group_id] += 1
        cluster_seq = inside_cluster_counts[group_id]

        updates.append({
            "sorting_id": row.sorting_id,
            "expected_updated_at": getattr(row, "updated_at", None),
            "geohash_group_id": group_id,
            "starting_address": str(start_addr or "UNKNOWN"),
            "starting_latitude": float(start_lat),
            "starting_longitude": float(start_lon),
            "planned_inside_cluster_sequence": cluster_seq,
            "planned_sequence_order": slot,
            "actual_inside_cluster_sequence": cluster_seq,
            "actual_sequence_order": slot,
        })

    return updates


def _rows_with_delivery_groups(rows, routing, statuses):
    result = []
    for row in rows:
        data = dict(row.items())
        cid = row.consignmentId
        current_status = statuses.get(cid)
        if current_status:
            data["status"] = current_status
        group = routing_group(routing.get(cid) or {})
        if group:
            lat, lon = group["latitude"], group["longitude"]
            data.update(
                latitude=lat,
                longitude=lon,
                delivery_group_id=group["id"],
                geohash_exact_loc=pgh.encode(lat, lon, precision=8),
                geohash_locality_loc=pgh.encode(lat, lon, precision=5),
            )
        result.append(SimpleNamespace(**data))
    return result


def run_sorting_pipeline(drs_no, drs_id=None, run_id=None):
    start_meta = get_drs_starting_point(drs_no)
    # Heal a DRS that already has duplicate rows for one consignment (they each
    # claim a stop number). Best-effort: the fetch below ignores duplicates too.
    try:
        deactivate_duplicate_routing_rows(drs_no=drs_no)
    except Exception:
        logger.exception("Failed to deactivate duplicate routing rows for DRS %s", drs_no)
    rows = fetch_active_rows_for_drs(drs_no)

    if not rows:
        return {
            "optimized_count": 0,
            "message": f"No active consignments found in BQ for DRS {drs_no}.",
        }

    # Older callers pass only a DRS number. Use the saved sheet ID to
    # enforce ownership for them too, without changing their grouping mode.
    sheet_ids = {row.drsId for row in rows if getattr(row, "drsId", None)}
    if drs_id:
        sheet_ids.add(drs_id)
    if len(sheet_ids) > 1:
        raise StaleOptimization("Routing rows belong to different sheets.")
    sheet_id = next(iter(sheet_ids), None)
    if drs_id:
        routing, statuses = prepare_sorting_groups(drs_id, drs_no, run_id)
        rows = _rows_with_delivery_groups(rows, routing, statuses)

    use_road = _road_distance_enabled()
    road_stats = {}
    restart_point = _restart_point_for(rows, drs_no)
    updates = compute_groups_and_sequence(rows, drs_no, start_meta or {},
                                          use_road=use_road, stats_out=road_stats,
                                          restart_point=restart_point)

    if run_id:
        # An inner join can omit a newly scanned parcel. Never copy a partial
        # order onto an active route while the delivery export catches up.
        solved = {u["sorting_id"] for u in updates}
        expected = {r.sorting_id for r in rows if getattr(r, "status", None) not in LOCKED_STATUSES}
        if solved != expected or {r.consignmentId for r in rows} != set(statuses):
            return {"optimized_count": 0, "message": "Some stops are missing. Retry optimization."}

    if updates:
        for i in range(0, len(updates), MAX_ROWS_PER_UPDATE):
            if sheet_id:
                require_current_optimization(sheet_id, run_id)
            write_group_assignments(updates[i:i + MAX_ROWS_PER_UPDATE])
        assigned = fetch_assigned_rows_for_drs(drs_no)
        if run_id:
            assigned = [row for row in assigned if row.is_active and row.sorting_id in solved]
            if {r.sorting_id for r in assigned} != solved:
                raise StaleOptimization("Routing assignments changed before synchronization.")
        upsert_routing_from_sorting(
            assigned, drs_id=sheet_id, run_id=run_id,
            solved_ids={update["sorting_id"] for update in updates},
        )

    result = {"optimized_count": len(updates),
              "planned_from": road_stats.get("planned_from", "hub")}
    if use_road:
        result["distance_source"] = road_stats.get("distance_source", "straight_line")
        result["road_distance"] = {k: road_stats[k] for k in (
            "mode", "points", "road_pairs", "estimated_pairs", "detour_factor",
            "from_cache", "from_api", "api_elements", "api_errors", "rate_limited",
            "provider", "osrm_errors", "snap_outliers")
            if k in road_stats}
    # Cost/cache log, one doc per run (app/db/routing_runs.py). Never raises.
    record_routing_run(drs_no, result, road_stats)
    return result
