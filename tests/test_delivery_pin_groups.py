import os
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
    def test_old_verified_pin_outside_bengaluru_cannot_replace_local_parcels(self):
        stops = [stop(1, PIN_3), stop(2, PIN_13)]
        far = (28.7168636, 77.4654693)
        entry = dict(verified=True, latitude=far[0], longitude=far[1],
                     address_raw=SHAHI, address_normalized=grouping.normalize_address(SHAHI))
        self.assertIsNone(grouping._automatic_pin(stops, {"old": entry}))
        tx = Mock()
        with self.assertRaises(grouping.StaleGrouping):
            grouping._write_group(tx, {"1": "r1", "2": "r2"}, stops, far)
        tx.update.assert_not_called()
        row = stops[0].routing
        row["deliveryPinGroup"] = dict(id="g", drsId="DRS1", baseAddress=SHAHI,
                                       baseLatitude=PIN_3[0], baseLongitude=PIN_3[1],
                                       latitude=far[0], longitude=far[1])
        self.assertIsNone(grouping.routing_group(row))

    def test_solver_never_receives_a_distant_pending_stop(self):
        rows = [SimpleNamespace(consignmentId=str(i), latitude=lat, longitude=lon,
                                geohash_exact_loc="g", status="In_Transit")
                for i, (lat, lon) in enumerate((PIN_3, (28.71, 77.46)))]
        with patch.object(sorting, "solve_route_order") as solver:
            with self.assertRaises(sorting.StaleOptimization):
                sorting.compute_groups_and_sequence(rows, "D", {})
            solver.assert_not_called()

    def test_editor_rejects_distant_drop_before_writing(self):
        members = [stop(1, PIN_3), stop(2, PIN_13)]
        client = Mock()
        with (patch.object(grouping, "get_fs_client", return_value=client),
              patch.object(grouping.firestore, "transactional", side_effect=lambda fn: fn),
              patch.object(grouping, "_sheet", return_value=("sheet", {})),
              patch.object(grouping, "_load", return_value=({"1": "r1", "2": "r2"}, {}, {}, [members]))):
            with self.assertRaises(grouping.StaleGrouping):
                grouping.edit_delivery_pin_group("DRS1", grouping._review(members)["id"],
                                                 location={"latitude": 28.71, "longitude": 77.46})
        client.transaction.return_value.update.assert_not_called()

    def test_list_endpoint_uses_current_eligible_rows_and_rechecks_delivery_before_save(self):
        from app.routers.sorting import list_visits, change_visit
        from app.schemas import DeliveryPinGroupRequest, ChangeDeliveryVisitRequest
        from fastapi import HTTPException

        rows = [stop(1, PIN_3), stop(2, PIN_3), stop(3, PIN_13), stop(4, PIN_23)]
        parcels = {s.id: {"status": "In_Transit", "receiver": {"address": SHAHI}} for s in rows}
        parcels["4"]["released"] = True
        db = {name: Mock() for name in ("drs_sheets", "drs_address_memo", grouping.ROUTING_COLLECTION,
                                        grouping.CONSIGNMENTS_COLLECTION)}
        sheet = db["drs_sheets"].document.return_value.get.return_value
        sheet.exists = True
        sheet.to_dict.return_value = {"executiveId": "me"}
        db["drs_address_memo"].document.return_value.get.return_value.to_dict.return_value = {
            "entries": {"shared": {"consignment_ids": ["1", "2"]}}}
        for name, docs in [(grouping.ROUTING_COLLECTION, {s.id: s.routing for s in rows}),
                           (grouping.CONSIGNMENTS_COLLECTION, parcels)]:
            db[name].where.return_value.get.return_value = [
                Mock(id=cid, to_dict=Mock(return_value=data)) for cid, data in docs.items()]
        client = Mock(collection=Mock(side_effect=db.__getitem__))
        with (patch.object(grouping, "get_fs_client", return_value=client),
              patch.object(grouping.firestore, "transactional", side_effect=lambda fn: fn)):
            visits = list_visits(DeliveryPinGroupRequest(drsId="DRS1"))["visits"]
            self.assertEqual([v["ids"] for v in visits], [["1", "2"], ["3"]])
            self.assertEqual(set(visits[0]), {"key", "ids", "latitude", "longitude"})
            change = ChangeDeliveryVisitRequest(drsId="DRS1", source=visits[0]["key"],
                destination=visits[1]["key"], confirmSameEntrance=True, executiveId="me")
            parcels["2"]["status"] = "Delivered"
            with self.assertRaises(HTTPException) as caught:
                change_visit(change)
            self.assertEqual(caught.exception.status_code, 409)
            client.transaction.return_value.update.assert_not_called()

    def change(self, rows, sheet=None, **kwargs):
        from app.schemas import ChangeDeliveryVisitRequest
        payload = ChangeDeliveryVisitRequest(drsId="DRS1", **kwargs)
        refs = {s.id: s.id for s in rows}
        routing = {s.id: s.routing for s in rows}
        tx = Mock()
        with (
            patch.object(grouping, "get_fs_client", return_value=Mock(transaction=lambda: tx)),
            patch.object(grouping.firestore, "transactional", side_effect=lambda fn: fn),
            patch.object(grouping, "_sheet", return_value=("sheet", sheet or {})),
            patch.object(grouping, "_load", return_value=(refs, routing, {}, grouping._visits(rows))),
        ):
            grouping.change_delivery_visit(payload)
        for s in rows:
            s.group = grouping.routing_group(s.routing)
            s.point = grouping._point(s.group or s.routing)
        return [call.args[0] for call in tx.update.call_args_list]

    def test_list_merge_transfer_and_separate(self):
        left = [stop(i, PIN_3) for i in range(1, 11)]
        right = [stop(i, PIN_13, "Other tenant, same entrance") for i in range(11, 16)]
        rows = left + right
        key = grouping._visit_key
        self.assertEqual(sorted(map(len, grouping._visits(rows))), [5, 10])
        change = dict(source=key(right), destination=key(left), confirmSameEntrance=True)
        self.assertEqual(len(self.change(rows, **change)), 16)
        self.assertEqual(len(grouping._visits(rows)), 1)
        self.assertTrue(all(s.point == PIN_3 for s in rows))
        with self.assertRaises(grouping.StaleGrouping):
            self.change(rows, **change)
        self.change(rows, source=key(rows), parcelId="15", confirmSameEntrance=False)
        self.assertEqual(rows[-1].point, PIN_13)
        self.assertEqual(sorted(map(len, grouping._visits(rows))), [1, 14])
        self.change(rows, source=key(rows[:-1]), destination=key(rows[-1:]), parcelId="1", confirmSameEntrance=True)
        self.assertEqual(sorted(map(len, grouping._visits(rows))), [2, 13])
        self.assertEqual(rows[0].point, PIN_13)
        self.assertEqual(rows[1].point, PIN_3)

    def test_list_separate_at_identical_coordinates_survives_sorting_and_editor(self):
        rows = [stop(i, PIN_3) for i in range(3)]
        self.change(rows, source=grouping._visit_key(rows), parcelId="1", confirmSameEntrance=False)
        self.assertEqual(sorted(map(len, grouping._visits(rows))), [1, 2])
        self.assertEqual(sorted(map(len, grouping._clusters(rows, editing=True))), [1, 2])
        self.assertEqual(list(map(len, grouping._clusters(rows))), [2])

    def test_list_includes_new_scan_at_a_saved_stop_but_never_bridges_two_decisions(self):
        rows = [stop(i, PIN_3) for i in range(5)]
        for i in range(2):
            grouping._write_group(Mock(), {s.id: s.id for s in rows}, rows[i*2:i*2+2], PIN_3)
            for s in rows[i*2:i*2+2]:
                s.group = grouping.routing_group(s.routing)
        self.assertEqual(len(grouping._visits(rows[:2] + rows[4:])), 1)
        self.assertEqual(sorted(map(len, grouping._visits(rows))), [1, 2, 2])

    def test_list_guards_and_address_conflicts(self):
        rows = [stop(1, PIN_3), stop(2, PIN_3, SHAHI.replace("18/2A", "32"))]
        self.assertEqual(len(grouping._visits(rows)), 2)
        change = dict(source=grouping._visit_key(rows[:1]), destination=grouping._visit_key(rows[1:]))
        for sheet in [{"status": "completed"}, {"routingStatus": "OPTIMIZING"}, {"locationPrep": {"pending": ["A"]}},
                      {"operatorId": "me", "executiveId": "other"}, {"executiveId": "me", "date": "2000-01-01"}]:
            with self.assertRaises(grouping.GroupingUnavailable):
                self.change(rows, sheet, **change, executiveId="me", confirmSameEntrance=True)
        with self.assertRaises(grouping.GroupingUnavailable):
            self.change(rows, **change, confirmSameEntrance=False)
        with self.assertRaises(grouping.StaleGrouping):
            self.change(rows, **change, parcelId="2", confirmSameEntrance=True)

    def test_verified_search_prefers_label_area_and_excludes_invalid_or_unverified_entries(self):
        from app.routers.cache import find_verified_pins
        from app.schemas import VerifiedPinSearchRequest

        def entry(address, point, verified=True):
            return (address, dict(verified=verified, address_raw=address, latitude=point[0],
                                  longitude=point[1], verified_by="private", place_id="private"))

        rows = [entry("Lake Road 560001", PIN_13), entry("Lake Road 560001", PIN_13),
                entry("North Lake Road 560102", PIN_3), entry("Lake Road 560102", (0, 0)),
                entry("Lake Road 560102", PIN_23, False), entry("Elsewhere", PIN_23)]
        with patch("app.db.geocache._verified_entries", return_value=rows):
            result = find_verified_pins(VerifiedPinSearchRequest(query="ROAD lake", pincode="560102"))
            self.assertEqual(result["pins"], [
                {"address": "North Lake Road 560102", "pincode": "560102",
                 "latitude": PIN_3[0], "longitude": PIN_3[1]},
                {"address": "Lake Road 560001", "pincode": "560001",
                 "latitude": PIN_13[0], "longitude": PIN_13[1]},
            ])
            self.assertEqual(len(grouping.search_verified_pins("lake 560001")), 1)
            self.assertEqual(len(grouping.search_verified_pins("560102")), 1)
            self.assertEqual(grouping.search_verified_pins("..."), [])
            self.assertEqual(grouping.search_verified_pins("unknown address"), [])

    def test_address_search_limits_broad_results(self):
        rows = [(str(i), dict(verified=True, address_raw=f"Lake {i}", latitude=12.9, longitude=77.5+i/100))
                for i in range(10)]
        rows.insert(0, ("old", dict(verified=True, address_raw="Lake", latitude=28.71, longitude=77.46)))
        with patch("app.db.geocache._verified_entries", return_value=rows):
            results = grouping.search_verified_pins("lake")
            self.assertEqual(len(results), 6)
            self.assertTrue(all(pin["latitude"] == 12.9 for pin in results))

    def test_split_only_moves_the_selected_parcels_and_marks_route_as_outdated(self):
        from app.routers.sorting import split_pin_editor
        from app.schemas import SplitDeliveryPinRequest
        members = [stop(i, PIN_3) for i in (3, 4, 5)]
        refs = {s.id: s.id for s in members}
        grouping._write_group(Mock(), refs, members, PIN_3)
        members = [grouping._stop(s.routing, {"receiver": {"address": SHAHI}}, set()) for s in members]
        original = members[0].group
        client = Mock()
        tx = client.transaction.return_value
        review_id = grouping._review(members)["id"]
        with (
            patch.object(grouping, "get_fs_client", return_value=client),
            patch.object(grouping.firestore, "transactional", side_effect=lambda callback: callback),
            patch.object(grouping, "_sheet", return_value=("sheet", {"routingStatus": "IN_EXECUTION"})),
            patch.object(grouping, "_load", return_value=(refs, {}, {}, [members])),
        ):
            for ids, point in [(["4", "4"], PIN_13), (["3", "4", "5"], PIN_13),
                               (["6"], PIN_13), (["4"], PIN_3)]:
                with self.assertRaises(grouping.StaleGrouping):
                    grouping.edit_delivery_pin_group("DRS1", review_id, source_pin_id="3", parcel_ids=ids,
                                                     location=dict(zip(("latitude", "longitude"), point)))
            tx.update.assert_not_called()
            payload = SplitDeliveryPinRequest(drsId="DRS1", reviewId=review_id, sourcePinId="3",
                                              parcelIds=["4"], location=dict(zip(("latitude", "longitude"), PIN_13)))
            self.assertEqual(split_pin_editor(payload), {"status": "ok"})
        self.assertEqual([call.args[0] for call in tx.update.call_args_list], ["4", "sheet"])
        self.assertIn("pinEditsSinceOptimize", tx.update.call_args.args[1])
        self.assertEqual(grouping.routing_group(members[0].routing), original)
        self.assertEqual(grouping.routing_group(members[2].routing), original)
        moved = grouping.routing_group(members[1].routing)
        self.assertNotEqual(moved["id"], original["id"])
        self.assertEqual(grouping._point(moved), PIN_13)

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

    def test_conflicting_pincodes_use_review_even_with_a_majority(self):
        conflicting = SHAHI.replace("560102", "560103")
        group = [stop(23, PIN_3, actor="A"), stop(24, PIN_3, actor="B"), stop(22, PIN_13, conflicting)]
        self.assertEqual(grouping._review(group)["recommendedPinId"], "23")
        self.assertIsNone(grouping._automatic_pin(group, {}))

    def test_unique_verified_address_wins_over_larger_unverified_pin(self):
        stops = [stop(i, PIN_3) for i in range(1, 11)] + [stop(13, PIN_13)]
        cache = {"entry": {"verified": True, "address_normalized": grouping.normalize_address(SHAHI),
                           "latitude": PIN_13[0], "longitude": PIN_13[1]}}
        self.assertEqual(grouping._automatic_pin(stops, cache), PIN_13)
        self.assertIsNone(grouping._automatic_pin(stops, {}))  # ten copied pins are not independent
        cache["other"] = {**cache["entry"], "latitude": PIN_3[0], "longitude": PIN_3[1]}
        self.assertIsNone(grouping._automatic_pin(stops, cache))

    def test_admin_move_survives_reoptimization_with_stale_verified_address(self):
        stops = [stop(i, PIN_3, actor="ops") for i in (2, 3)] + [stop(4, PIN_13)]
        for member in stops[:2]:
            member.routing["geocode_source"] = "admin"
        cache = {"stale": {"verified": True, "address_normalized": grouping.normalize_address(SHAHI),
                           "latitude": PIN_13[0], "longitude": PIN_13[1]}}
        self.assertEqual(grouping._automatic_pin(stops, cache), PIN_3)
        tx = Mock()
        grouping._write_group(tx, {s.id: s.id for s in stops}, stops, PIN_3)
        for member in stops:
            self.assertEqual(grouping._point(grouping.routing_group(member.routing)), PIN_3)
        # Two different deliberate moves must stay separate.
        stops = [stop(2, PIN_3, actor="ops"), stop(3, PIN_13, actor="ops")]
        for member in stops:
            member.routing["geocode_source"] = "admin"
        self.assertIsNone(grouping._automatic_pin(stops, cache))

    def test_majority_stays_manual_and_shared_pin_is_automatic(self):
        stops = [stop(3, PIN_3, actor="A"), stop(4, PIN_3, actor="B"), stop(13, PIN_13)]
        self.assertIsNone(grouping._automatic_pin(stops, {}))
        self.assertEqual(grouping._automatic_pin(stops[:2], {}), PIN_3)

    def test_editor_can_reopen_and_move_a_saved_group(self):
        members = [stop(3, PIN_3), stop(13, PIN_13)]
        refs = {s.id: s.id for s in members}
        client = Mock()
        tx = client.transaction.return_value
        with (
            patch.object(grouping, "get_fs_client", return_value=client),
            patch.object(grouping.firestore, "transactional", side_effect=lambda callback: callback),
            patch.object(grouping, "_sheet", return_value=("sheet", {"routingStatus": "IN_EXECUTION"})),
            patch.object(grouping, "_load", return_value=(refs, {}, {}, [members])),
        ):
            with self.assertRaises(grouping.StaleGrouping):
                grouping.edit_delivery_pin_group("DRS1", "old", pin_id="13")
            tx.update.assert_not_called()
            grouping.edit_delivery_pin_group("DRS1", grouping._review(members)["id"], pin_id="13")
            reopened = [grouping._stop(s.routing, {"receiver": {"address": SHAHI}}, set()) for s in members]
            self.assertEqual(len(grouping._pin_choices(reopened)), 1)
            self.assertEqual(grouping._clusters(reopened, editing=True), [reopened])
            location = dict(zip(("latitude", "longitude"), PIN_23))
            with patch.object(grouping, "_load", return_value=(refs, {}, {}, [reopened])):
                grouping.edit_delivery_pin_group("DRS1", grouping._review(reopened)["id"], location=location)
        self.assertEqual({grouping._point(grouping.routing_group(s.routing)) for s in reopened}, {PIN_23})
        self.assertEqual({grouping._point(s.routing) for s in reopened}, {PIN_3, PIN_13})

    def test_editor_keeps_address_and_nearby_cache_pin_distinct(self):
        group = [stop(3, PIN_3), stop(13, PIN_13)]
        other = SHAHI.replace("Shahi Exports", "Other Company")
        entry = {"verified": True, "latitude": PIN_3[0], "longitude": PIN_3[1], "address_raw": SHAHI,
                 "address_normalized": grouping.normalize_address(SHAHI)}
        nearby = {**entry, "address_raw": other, "address_normalized": grouping.normalize_address(other)}
        with (
            patch.object(grouping, "get_fs_client"),
            patch.object(grouping, "_sheet", return_value=("sheet", {})),
            patch.object(grouping, "_load", return_value=({}, {}, {}, [group])),
            patch.object(grouping, "_cache_for_clusters", return_value={"match": entry, "nearby": nearby}),
            patch.object(grouping, "nearby_verified_entries", return_value=[(123.4, "nearby", nearby)]),
        ):
            self.assertEqual(grouping.preview_editable_pins("DRS1")[0]["verifiedPins"][0]["address"], SHAHI)
            pins = grouping.read_nearby_verified_pins(*PIN_13, 500)
            self.assertEqual([(pin["address"], pin["distanceMeters"]) for pin in pins], [(other, 123)])

    def test_relocating_one_pin_joins_the_exact_target_and_leaves_third_pin_in_place(self):
        source = [stop(3, PIN_3), stop(4, PIN_3)]
        target = [stop(13, PIN_13), stop(14, PIN_13)]
        third = stop(23, PIN_23)
        members = [*source, *target, third]
        refs = {s.id: s.id for s in members}
        client = Mock()
        tx = client.transaction.return_value
        with (
            patch.object(grouping, "get_fs_client", return_value=client),
            patch.object(grouping.firestore, "transactional", side_effect=lambda callback: callback),
            patch.object(grouping, "_sheet", return_value=("sheet", {"routingStatus": "IN_EXECUTION"})),
            patch.object(grouping, "_load", return_value=(refs, {}, {}, [members])),
        ):
            review_id = grouping._review(members)["id"]
            for invalid_source in ("missing", "13"):
                with self.assertRaises(grouping.StaleGrouping):
                    grouping.edit_delivery_pin_group("DRS1", review_id, source_pin_id=invalid_source, pin_id="13")
            tx.update.assert_not_called()
            grouping.edit_delivery_pin_group("DRS1", review_id, source_pin_id="3", pin_id="13")
        self.assertEqual([call.args[0] for call in tx.update.call_args_list], ["3", "4", "13", "14", "sheet"])
        saved_groups = [grouping.routing_group(s.routing) for s in [*source, *target]]
        self.assertEqual({grouping._point(group) for group in saved_groups}, {PIN_13})
        self.assertEqual(len({group["id"] for group in saved_groups}), 1)
        self.assertIsNone(grouping.routing_group(third.routing))

    def test_editor_returns_parcel_labels_and_separates_conflicting_units(self):
        stops = [stop(3, PIN_3, entrance=SHAHI + ", Unit 17A"),
                 stop(4, PIN_13, entrance=SHAHI + ", Unit 17B"),
                 stop(5, PIN_23, entrance=SHAHI + ", Unit 17-A")]
        stops[0].cno = "AWB-3"
        groups = grouping._clusters(stops, editing=True)
        self.assertEqual([[s.id for s in group] for group in groups], [["3", "5"], ["4"]])
        with (
            patch.object(grouping, "get_fs_client"),
            patch.object(grouping, "_sheet", return_value=("sheet", {})),
            patch.object(grouping, "_load", return_value=({}, {}, {}, groups)),
            patch.object(grouping, "_cache_for_clusters", return_value={}),
        ):
            pin = grouping.preview_editable_pins("DRS1")[0]["pins"][0]
            self.assertEqual(pin["parcels"], [{"cno": "AWB-3", "address": stops[0].address}])

    def test_manual_stack_moves_whole_pins_across_reviews_to_exact_destination(self):
        from app.routers.sorting import stack_pin_editor
        from app.schemas import StackDeliveryPinsRequest
        destination = [stop(i, PIN_3) for i in range(5, 9)]
        source = [stop(i, PIN_13, "Other tenant, same entrance") for i in (29, 30)]
        extra = stop(40, PIN_23, "Another tenant")
        untouched = stop(41, PIN_23, "Other tenant, same entrance")
        groups = [destination, [*source, untouched], [extra]]
        refs = {s.id: s.id for group in groups for s in group}
        payload = StackDeliveryPinsRequest(drsId="DRS1", destinationPinId="5", confirmSameEntrance=True,
                                           pins=[{"pinId": group[0].id, "reviewId": grouping._review(group)["id"]}
                                                 for group in groups])
        client = Mock()
        tx = client.transaction.return_value
        with (
            patch.object(grouping, "get_fs_client", return_value=client),
            patch.object(grouping.firestore, "transactional", side_effect=lambda callback: callback),
            patch.object(grouping, "_sheet", return_value=("sheet", {"routingStatus": "IN_EXECUTION"})),
            patch.object(grouping, "_load", return_value=(refs, {}, {}, groups)),
        ):
            with self.assertRaises(grouping.GroupingUnavailable):
                grouping.stack_delivery_pins("DRS1", payload.pins, "5", False)
            with self.assertRaises(grouping.StaleGrouping):
                grouping.stack_delivery_pins("DRS1", payload.pins, "41", True)
            with self.assertRaises(grouping.StaleGrouping):
                grouping.stack_delivery_pins("DRS1", payload.pins + payload.pins[:1], "5", True)
            with patch.object(grouping, "_load", return_value=(refs, {}, {}, [destination, source[:1], [extra]])):
                with self.assertRaises(grouping.StaleGrouping):
                    grouping.stack_delivery_pins("DRS1", payload.pins, "5", True)
            tx.update.assert_not_called()
            self.assertEqual(stack_pin_editor(payload), {"status": "ok"})
        members = destination + source + [extra]
        self.assertEqual({grouping._point(grouping.routing_group(s.routing)) for s in members}, {PIN_3})
        self.assertEqual(len({grouping.routing_group(s.routing)["id"] for s in members}), 1)
        self.assertIsNone(grouping.routing_group(untouched.routing))
        self.assertEqual({call.args[0] for call in tx.update.call_args_list}, {s.id for s in members} | {"sheet"})
        self.assertEqual(grouping._point(source[0].routing), PIN_13)
        client.collection.assert_not_called()

    def test_selected_pins_are_saved_together_and_skip_unselected_pins(self):
        from app.routers.sorting import relocate_pin_editor
        from app.schemas import RelocateDeliveryPinRequest
        from pydantic import ValidationError
        members = [stop(3, PIN_3), stop(4, PIN_3), stop(13, PIN_13), stop(23, PIN_23),
                   stop(24, (12.92037, 77.67082))]
        review_id = grouping._review(members)["id"]
        client = Mock()
        tx = client.transaction.return_value
        refs = {s.id: s.id for s in members}
        with (
            patch.object(grouping, "get_fs_client", return_value=client),
            patch.object(grouping.firestore, "transactional", side_effect=lambda callback: callback),
            patch.object(grouping, "_sheet", return_value=("sheet", {"routingStatus": "IN_EXECUTION"})),
            patch.object(grouping, "_load", return_value=(refs, {}, {}, [members])),
        ):
            for ids in [["3"], ["3", "3"], ["3", "13"], ["3", "23", "unknown"]]:
                with self.assertRaises(grouping.StaleGrouping):
                    grouping.edit_delivery_pin_group("DRS1", review_id, selected_pin_ids=ids, pin_id="23")
            for fields in [{}, {"sourcePinId": "3", "selectedPinIds": ["3", "23"]},
                           {"selectedPinIds": ["3", "13"]}, {"selectedPinIds": ["23", "23"]}]:
                with self.assertRaises(ValidationError):
                    RelocateDeliveryPinRequest(drsId="DRS1", reviewId=review_id, pinId="23", **fields)
            tx.update.assert_not_called()
            relocate_pin_editor(RelocateDeliveryPinRequest(drsId="DRS1", reviewId=review_id,
                                                          selectedPinIds=["3", "13", "23"], pinId="23"))
        self.assertEqual([call.args[0] for call in tx.update.call_args_list], ["3", "4", "13", "23", "sheet"])
        self.assertEqual({grouping._point(grouping.routing_group(s.routing)) for s in members[:4]}, {PIN_23})
        self.assertIsNone(grouping.routing_group(members[-1].routing))

    def test_free_drop_moves_selected_pins_only_to_a_confirmed_new_point(self):
        from app.routers.sorting import relocate_pin_editor
        from app.schemas import RelocateDeliveryPinRequest
        from pydantic import ValidationError
        members = [stop(3, PIN_3), stop(13, PIN_13), stop(23, PIN_23)]
        review_id = grouping._review(members)["id"]
        client = Mock()
        tx = client.transaction.return_value
        refs = {s.id: s.id for s in members}
        location = {"latitude": 12.91, "longitude": 77.64}
        args = dict(drsId="DRS1", reviewId=review_id, selectedPinIds=["3", "13"], location=location)
        with self.assertRaises(ValidationError):
            RelocateDeliveryPinRequest(**args)
        with (
            patch.object(grouping, "get_fs_client", return_value=client),
            patch.object(grouping.firestore, "transactional", side_effect=lambda callback: callback),
            patch.object(grouping, "_sheet", return_value=("sheet", {})),
            patch.object(grouping, "_load", return_value=(refs, {}, {}, [members])),
        ):
            with self.assertRaises(grouping.StaleGrouping):
                grouping.edit_delivery_pin_group("DRS1", review_id, selected_pin_ids=["3", "13"], location=location)
            tx.update.assert_not_called()
            relocate_pin_editor(RelocateDeliveryPinRequest(**args, confirmSameEntrance=True))
        self.assertEqual([call.args[0] for call in tx.update.call_args_list], ["3", "13", "sheet"])
        self.assertEqual({grouping._point(grouping.routing_group(s.routing)) for s in members[:2]}, {(12.91, 77.64)})
        self.assertIsNone(grouping.routing_group(members[2].routing))
        client.collection.assert_not_called()

    def test_selection_revalidates_verified_destination_before_writing(self):
        members = [stop(3, PIN_3), stop(13, PIN_13)]
        client = Mock()
        doc = client.collection.return_value.document.return_value.get.return_value
        point = dict(zip(("latitude", "longitude"), PIN_23))
        doc.to_dict.return_value = {**point, "verified": True, "address_raw": SHAHI,
                                    "address_normalized": grouping.normalize_address(SHAHI)}
        args = dict(selected_pin_ids=["3", "13"], verified_id="verified", review_id=grouping._review(members)["id"])
        with (
            patch.object(grouping, "get_fs_client", return_value=client),
            patch.object(grouping.firestore, "transactional", side_effect=lambda callback: callback),
            patch.object(grouping, "_sheet", return_value=("sheet", {})),
            patch.object(grouping, "_load", return_value=({"3": "3", "13": "13"}, {}, {}, [members])),
        ):
            with self.assertRaises(grouping.StaleGrouping):
                grouping.edit_delivery_pin_group("DRS1", location={**point, "longitude": 77}, **args)
            client.transaction.return_value.update.assert_not_called()
            grouping.edit_delivery_pin_group("DRS1", location=point, **args)
        self.assertEqual({grouping._point(grouping.routing_group(s.routing)) for s in members}, {PIN_23})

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
