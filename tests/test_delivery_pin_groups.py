import os
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

for name in ("GOOGLE_MAPS_API_KEY", "BQ_PROJECT", "BQ_DATASET", "BQ_TABLE",
             "BQ_STRUCTURED_TABLE", "FIRESTORE_PROJECT"):
    os.environ.setdefault(name, "test")

from app.services import delivery_pin_groups as grouping
from app.services import sorting


SHAHI = "Shahi Exports Pvt Ltd, AKR 18/2A, Ambalipura, Sarjapura Road, Bellandur Gate, Bengaluru 560102"
PIN_3 = (12.9190377, 77.6704195)
PIN_13 = (12.9191324, 77.6705507)
PIN_23 = (12.9203680, 77.6708076)


def stop(seq, point, address=SHAHI, status="In_Transit", entrance="", actor=None):
    routing = {
        "consignmentId": str(seq),
        "drsId": "DRS1",
        "latitude": point[0],
        "longitude": point[1],
        "receiverAddress": address,
        "planned_sequence_order": seq,
        "locationOverridden": bool(actor),
        "overriddenBy": actor,
    }
    consignment = {"status": status, "receiver": {"address": address, "fullAddress": entrance or address}}
    return grouping._stop(routing, consignment, set())


class DeliveryPinGroupTest(unittest.TestCase):
    def test_nearby_pincode_conflict_offers_review_with_majority_suggestion(self):
        conflicting = SHAHI.replace("560102", "560103")
        common = [stop(23, PIN_3), stop(24, PIN_3)]
        other_pin = stop(22, PIN_13, conflicting)
        groups = grouping._clusters([other_pin, *common])
        self.assertEqual([[s.sequence for s in group] for group in groups], [[22, 23, 24]])
        review = grouping._review(groups[0])
        self.assertTrue(review["pincodeMismatch"])
        self.assertEqual(review["recommendedPinId"], "23")
        self.assertIsNone(grouping._automatic_pin(groups[0], {}))
        self.assertFalse(grouping._clusters([common[0], stop(26, PIN_23, conflicting)]))
        different_number = conflicting.replace("18/2A", "23/4")
        self.assertFalse(grouping._clusters([common[0], stop(26, PIN_13, different_number)]))
        different_business = conflicting.replace("Shahi Exports", "Medibgnd Enterprises")
        self.assertFalse(grouping._clusters([common[0], stop(26, PIN_13, different_business)]))
        gate_one = stop(23, PIN_3, entrance=SHAHI + " Gate 1")
        gate_two = stop(22, PIN_13, conflicting, entrance=conflicting + " Gate 2")
        self.assertFalse(grouping._clusters([gate_one, gate_two]))

    def test_conflicting_pincodes_require_two_current_independent_confirmations(self):
        conflicting = SHAHI.replace("560102", "560103")
        group = [stop(23, PIN_3), stop(24, PIN_3), stop(25, PIN_3), stop(22, PIN_13, conflicting)]
        pin_saved = "2026-12-12T04:20:00+00:00"
        for member in group[:2]:
            member.routing.update(locationOverridden=True, overriddenAt=pin_saved)

        def event(actor, *, minute=21, point=PIN_3):
            return {
                "source": "pin_confirmed", "adminId": actor,
                "timestamp": datetime(2026, 12, 12, 4, minute, tzinfo=timezone.utc),
                "toLatitude": point[0], "toLongitude": point[1],
            }
        histories = {"23": [event("a")], "24": [event("a"), event("b", minute=19), event("b", point=PIN_13)]}
        self.assertIsNone(grouping._automatic_pin(group, {}, histories))
        histories["24"].append(event("b"))
        self.assertEqual(grouping._automatic_pin(group, {}, histories), PIN_3)

    def test_unique_verified_address_wins_over_larger_unverified_pin(self):
        stops = [stop(i, PIN_3) for i in range(1, 11)] + [stop(13, PIN_13)]
        cache = {"entry": {"verified": True, "address_normalized": grouping.normalize_address(SHAHI),
                           "latitude": PIN_13[0], "longitude": PIN_13[1]}}
        self.assertEqual(grouping._automatic_pin(stops, cache), PIN_13)
        self.assertIsNone(grouping._automatic_pin(stops, {}))  # ten copied pins are not independent
        cache["other"] = {**cache["entry"], "latitude": PIN_3[0], "longitude": PIN_3[1]}
        self.assertIsNone(grouping._automatic_pin(stops, cache))

    def test_clear_majority_with_independent_confirmations(self):
        stops = [stop(3, PIN_3, actor="A"), stop(4, PIN_3, actor="B"), stop(13, PIN_13)]
        self.assertEqual(grouping._automatic_pin(stops, {}), PIN_3)

    def test_split_review_keeps_nearby_business_and_other_entrance_separate(self):
        compact = SHAHI.replace("AKR ", "AKR")
        other = SHAHI.replace("Shahi Exports Pvt Ltd", "Medibgnd Enterprises Pvt Ltd")
        stops = [stop(3, PIN_3), stop(13, PIN_13), stop(23, PIN_23, compact), stop(56, PIN_13, other)]
        groups = grouping._clusters(stops)
        self.assertEqual([[s.id for s in group] for group in groups], [["3", "13", "23"]])
        self.assertIsNone(grouping._automatic_pin(groups[0], {}))
        left = stop(3, PIN_3, entrance=SHAHI + " Gate 1")
        right = stop(13, PIN_13, entrance=SHAHI + " Gate 2")
        self.assertEqual(grouping._clusters([left, right]), [])

    def test_delivered_failed_and_skipped_parcels_are_ineligible(self):
        for status in ("Delivered", "Not_Delivered", "Skipped"):
            self.assertIsNone(stop(3, PIN_3, status=status))

    def test_selection_after_sod_persists_only_routing_plan_and_rejects_stale_review(self):
        conflicting = SHAHI.replace("560102", "560103")
        group = [stop(3, PIN_3), stop(13, PIN_13, conflicting), stop(23, PIN_3)]
        self.assertEqual(grouping._clusters(group), [group])
        review = grouping._review(group)
        refs = {s.id: "route-" + s.id for s in group}
        routing = {s.id: s.routing for s in group}
        client = Mock()
        tx = client.transaction.return_value
        with (
            patch.object(grouping, "get_fs_client", return_value=client),
            patch.object(grouping.firestore, "transactional", side_effect=lambda callback: callback),
            patch.object(grouping, "_sheet", return_value=("sheet", {"routingStatus": "IN_EXECUTION"})),
            patch.object(grouping, "_load", return_value=(refs, routing, {}, [group])),
            patch.object(grouping, "_cache_for_clusters") as cache,
        ):
            with self.assertRaises(grouping.StaleGrouping):
                grouping.apply_split_pin("DRS1", "old-review", "13")
            tx.update.assert_not_called()
            grouping.apply_split_pin("DRS1", review["id"], "13")
        cache.assert_not_called()
        self.assertEqual([call.args[0] for call in tx.update.call_args_list], [
            "route-3", "route-13", "route-23", "sheet",
        ])
        self.assertEqual(grouping._point(routing["3"]), PIN_3)
        visits = [grouping.routing_group(row) for row in routing.values()]
        self.assertEqual({grouping._point(visit) for visit in visits}, {PIN_13})
        self.assertEqual(len({visit["id"] for visit in visits}), 1)
        self.assertIn("560103", routing["13"]["receiverAddress"])
        refreshed = [
            grouping._stop(row, {"receiver": {"address": row["receiverAddress"]}}, set())
            for row in routing.values()
        ]
        self.assertEqual(len(grouping._clusters(refreshed)), 1)
        self.assertEqual(len(grouping._by_pin(refreshed)), 1)
        routing["3"]["latitude"] = PIN_23[0]
        self.assertIsNone(grouping.routing_group(routing["3"]))

    def test_optimization_routes_group_as_one_visit_and_keeps_parcel_slots(self):
        def row(cid, status, slot, visit=None):
            return SimpleNamespace(
                consignmentId=cid, sorting_id=cid, status=status, latitude=PIN_13[0],
                longitude=PIN_13[1], geohash_exact_loc="tdr1r234",
                geohash_locality_loc="tdr1r", actual_sequence_order=slot,
                delivery_group_id=visit,
            )

        rows = [row("a", "In_Transit", None, "visit"), row("locked", "Delivered", 1),
                row("separate", "In_Transit", None), row("b", "Pending", None, "visit")]
        hub = {"latitude": PIN_3[0], "longitude": PIN_3[1]}
        with patch.object(sorting, "solve_route_order", side_effect=lambda _, __, stops, **kwargs: stops) as solver:
            result = sorting.compute_groups_and_sequence(rows, "DRS1", hub)
        self.assertEqual([r.consignmentId for r in solver.call_args.args[2]], ["a", "separate"])
        self.assertEqual([(r["sorting_id"], r["planned_sequence_order"]) for r in result],
                         [("a", 2), ("b", 3), ("separate", 4)])


if __name__ == "__main__":
    unittest.main()
