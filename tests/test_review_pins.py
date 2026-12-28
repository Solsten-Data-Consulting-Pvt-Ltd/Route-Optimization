"""Offline checks for matching, preview and the cache transaction."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests  # install test config before importing the service
from app.schemas import ApplyReviewPinsRequest, ReviewAddress, ReviewPinsRequest
from app.services import cache_verify, review_pins
from app.services.delivery_pin_groups import match_review_addresses, match_saved_pin_pairs
from app.schemas import DuplicatePairsRequest, SavedPinLabel
from app.db.geocache import normalize_address


def label(part, postcode="560102"):
    address = f"Shahi Exports Pvt Ltd, {part}, Sarjapur Road, Bellandur Gate, Ambalipura, Bengaluru {postcode}"
    return ReviewAddress(address=address, fullAddress=address, pincode=postcode)


class MatchingTest(unittest.TestCase):
    def test_unit_variations_and_a_possible_same_entrance(self):
        labels = [label("UNIT-17A-AKR"), label("Unit 17A, AKR 18/2A"),
                  label("Unit - 17A, AKR18/2A"), label("18/2A, Near Meghana Restaurant")]
        result = match_review_addresses(labels)
        self.assertEqual(result, [{"members": [0, 1, 2, 3], "strong": [0, 0, 0, 3]}])

    def test_site_gate_unit_and_postcode_conflicts(self):
        base = label("Unit 17A, 18/2A, Gate 1")
        for alternative in (label("Unit 17A, 19/2A, Gate 1"), label("Unit 17A, 18/2A, Gate 2"),
                            label("Unit 17B, 18/2A, Gate 1"), label("Unit 17A, 18/2A, Gate 1", "560103")):
            self.assertEqual(match_review_addresses([base, alternative]), [])

    def test_cache_spelling_match_requires_confirmation_and_rejects_a_different_company(self):
        original = label("Unit 17A, 18/2A")
        def variant(name):
            address = original.address.replace("Shahi", name)
            return ReviewAddress(address=address, fullAddress=address, pincode="560102")
        self.assertEqual(match_review_addresses([original, variant("Shahii")]),
                         [{"members": [0, 1], "strong": [0, 1]}])
        self.assertEqual(match_review_addresses([original, variant("Another")]), [])

    def test_missing_gate_cannot_bridge_two_distinct_gates(self):
        groups = match_review_addresses([label("18/2A, Gate 1"), label("18/2A"), label("18/2A, Gate 2")])
        self.assertTrue(all(len(group["members"]) < 3 for group in groups))


class SavedPinMatchingTest(unittest.TestCase):
    @staticmethod
    def pin(part, normalized=None, pincode="560102"):
        raw = label(part, pincode).address
        return SavedPinLabel(address=raw, normalized=normalized or normalize_address(raw), pincode=pincode)

    def test_shahi_strong_possible_and_conflicts(self):
        base = self.pin("Unit 17A, AKR 18/2A")
        request = DuplicatePairsRequest(pairs=[
            (base, self.pin("UNIT - 17A, AKR18/2A")),
            (base, self.pin("Unit 17-A, AKR 18/2A")),
            (base, self.pin("18/2A, Near Meghana Restaurant")),
            (base, self.pin("Unit 17B, AKR 18/2A")),
            (base, self.pin("Unit 17A, AKR 19/2A")),
            (base, self.pin("Unit 17A, AKR 18/2B")),
            (base, self.pin("Unit 17A, AKR 18/2A", pincode="560103")),
        ])
        self.assertEqual(match_saved_pin_pairs(request.pairs),
                         ["strong", "strong", "possible", "different", "different", "different", "different"])

    def test_cleaned_text_cannot_override_conflicting_raw_labels(self):
        for left, right in [("Gate-1", "Gate 2"), ("Unit 17-A", "Unit 17B"),
                            ("Unit 17 A", "Unit 17 B"), ("Unit A1", "Unit A2"),
                            ("Building A", "Building B"), ("18/2A", "19/2A")]:
            pair = [self.pin(part, "shahi exports") for part in (left, right)]
            self.assertEqual(match_saved_pin_pairs([pair]), ["different"])

    def test_shared_coordinates_are_review_evidence_only(self):
        def pin(text, lat=12.91, code="560102"):
            return SavedPinLabel(address=text, normalized=normalize_address(text), pincode=code,
                                 latitude=lat, longitude=77.67)
        atm = pin("Shahi Exports Pvt Ltd, AKR, HDFC Bank ATM, Bellandur")
        other = pin("Shahi Export Pvt Ltd, A Ambedpura, Ake Building, Belurdur Gate")
        self.assertEqual(match_saved_pin_pairs([(atm, other)]), ["possible"])
        self.assertEqual(match_saved_pin_pairs([(atm, other.model_copy(update={"pincode": "560103"}))]), ["possible"])
        self.assertEqual(match_saved_pin_pairs([(atm, pin("Another Company, AKR, HDFC Bank ATM"))]), ["different"])
        for detail in ("Gate", "Unit", "Plot"):
            pair = [pin("Shahi Exports Pvt Ltd, " + detail + " " + n) for n in ("1A", "1B")]
            self.assertEqual(match_saved_pin_pairs([pair]), ["different"])

    def test_legacy_labels_and_missing_gate(self):
        old = SavedPinLabel(address="12 MG Road Bengaluru", normalized="12 mg road bengaluru")
        self.assertEqual(match_saved_pin_pairs([(old, old)]), ["strong"])
        pair = [self.pin(part, "shahi exports") for part in ("18/2A, Gate 1", "18/2A")]
        self.assertEqual(match_saved_pin_pairs([pair]), ["possible"])


class VerifiedPinReuseTest(unittest.TestCase):
    def setUp(self):
        auth = patch.object(review_pins.verify, "is_admin", lambda actor: actor == "admin")
        auth.start()
        self.addCleanup(auth.stop)
        self.request = ReviewPinsRequest(
            deliveries=[dict(consignmentId="one", latitude=12.95, longitude=77.6)],
            correction=dict(latitude=12.95, longitude=77.6), checkNearby=True,
        )
        self.address = "Shahi Exports Pvt Ltd, Unit 17A, Sarjapur Road, Bengaluru 560102"
        self.target = review_pins.Target(self.request.deliveries[0], {"drsId": "sheet"},
            {"receiver": {"address": self.address}}, "new", None)
        raw = "Shahi Exports Private Limited, Unit 17A, Sarjapur Main Road, Bengaluru 560102"
        self.saved = {"address_raw": raw, "address_normalized": normalize_address(raw),
                      "latitude": 12.9501, "longitude": 77.6, "verified": True}
        for name, value in [("nearby_verified_entries", [(11, "keeper", self.saved)]),
                            ("_load_records", ({}, {})), ("_target", self.target)]:
            mock = patch.object(review_pins, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def test_reuse_links_only_the_new_spelling_and_undo_removes_only_that_spelling(self):
        plan = review_pins.preview(self.request)
        option, = plan["nearbyMatches"]
        self.assertEqual(option["distanceMeters"], 11)
        payload = ApplyReviewPinsRequest(**self.request.model_dump(), revision=plan["revision"],
                                         actor="admin", reuseRevision=option["reuseRevision"])
        tx, client, cache = Mock(), Mock(), Mock()
        cache.document.side_effect = lambda key: ("geocode_cache", key)
        client.collection.side_effect = lambda name: cache if name == "geocode_cache" else SimpleNamespace(
            document=lambda key: (name, key))
        client.transaction.return_value = tx
        stream = cache.where.return_value.limit.return_value.stream
        stream.return_value = []
        current = {(review_pins.ROUTING_COLLECTION, "one"): self.target.routing,
                   (review_pins.CONSIGNMENTS_COLLECTION, "one"): self.target.consignment,
                   ("geocode_cache", "new"): None, ("geocode_cache", "keeper"): self.saved}
        with patch.object(review_pins, "get_fs_client", return_value=client), \
             patch.object(review_pins, "_read_documents", return_value=current), \
             patch.object(review_pins.firestore, "transactional", side_effect=lambda fn: fn):
            result = review_pins.apply(payload)
            alias = normalize_address(self.address)
            self.assertEqual(result["previous"], [{"id": "keeper", "linkedVariants": [alias]}])
            tx.create.assert_not_called()
            tx.set.assert_not_called()
            tx.update.assert_called_once()
            ref, update = tx.update.call_args.args
            self.assertEqual(ref, ("geocode_cache", "keeper"))
            self.assertEqual(set(update), {"address_normalized_variants", "updated_at"})
            self.assertEqual(update["address_normalized_variants"].values, [alias])
            tx.reset_mock()
            stream.return_value = [Mock()]
            with self.assertRaises(review_pins.Changed):
                review_pins.apply(payload)
            stream.return_value = []
            self.saved["latitude"] += 0.0001
            with self.assertRaises(review_pins.Changed):
                review_pins.apply(payload)
            tx.update.assert_not_called()
        with patch.object(cache_verify, "get_fs_client") as db:
            ref = db.return_value.collection.return_value.document.return_value
            cache_verify.restore(result["previous"][0])
            undo = ref.update.call_args.args[0]
            self.assertEqual(set(undo), {"address_normalized_variants", "updated_at"})
            self.assertIsInstance(undo["address_normalized_variants"], review_pins.firestore.ArrayRemove)
            self.assertEqual(undo["address_normalized_variants"].values, [alias])

    def test_owned_or_different_postcode_never_links_and_conflicting_unit_is_hidden(self):
        self.target.entry = {"verified": True}
        option, = review_pins.preview(self.request)["nearbyMatches"]
        self.assertNotIn("reuseRevision", option)
        self.target.entry = None
        receiver = self.target.consignment["receiver"]
        receiver["address"] = self.address.replace("560102", "560103")
        option, = review_pins.preview(self.request)["nearbyMatches"]
        self.assertNotIn("reuseRevision", option)
        receiver["address"] = self.address.replace("17A", "17B")
        self.assertEqual(review_pins.preview(self.request)["nearbyMatches"], [])

    def test_admin_can_allow_a_possible_match_and_every_other_rule_still_blocks(self):
        # A weak label match: no business name on the delivery, so only an admin can vouch for it.
        self.target.consignment["receiver"]["address"] = "Unit 17A, Sarjapur Road, Bengaluru 560102"
        allow = self.request.model_copy(update={"allowPossibleReuse": True})
        with patch.object(review_pins, "match_saved_pin_pairs", return_value=["possible"]):
            option, = review_pins.preview(self.request)["nearbyMatches"]
            self.assertEqual(option["reuseBlockedBy"], "weak_match")
            self.assertNotIn("reuseRevision", option)
            plan = review_pins.preview(allow)
            option, = plan["nearbyMatches"]
            self.assertIn("reuseRevision", option)
            self.assertNotIn("reuseBlockedBy", option)
            # The same revision is accepted only with the same permission.
            self.assertEqual(
                [item[2].get("reuseRevision") for item in
                 review_pins._nearby_options([self.target], allow.correction, plan["revision"], True)],
                [option["reuseRevision"]])
            self.assertNotIn("reuseRevision", next(review_pins._nearby_options(
                [self.target], allow.correction, plan["revision"], False))[2])
            # Permission never overrides an existing owner, a missing postcode or another building.
            self.target.entry = {"verified": True}
            option, = review_pins.preview(allow)["nearbyMatches"]
            self.assertEqual(option["reuseBlockedBy"], "has_history")
            self.target.entry = None
            self.target.consignment["receiver"]["address"] = "Unit 17A, Sarjapur Road, Bengaluru 560103"
            option, = review_pins.preview(allow)["nearbyMatches"]
            self.assertEqual(option["reuseBlockedBy"], "pincode")
            self.target.consignment["receiver"]["address"] = self.address
            with patch.object(review_pins.verify, "_names_other_building", return_value=True):
                option, = review_pins.preview(allow)["nearbyMatches"]
            self.assertEqual(option["reuseBlockedBy"], "other_building")


class PinPreviewTest(unittest.TestCase):
    def setUp(self):
        auth = patch.object(review_pins.verify, "is_admin", lambda actor: actor == "admin")
        auth.start()
        self.addCleanup(auth.stop)
        self.request = ReviewPinsRequest(
            deliveries=[dict(consignmentId=str(i), latitude=12.95, longitude=77.6) for i in range(3)],
            correction=dict(latitude=12.95, longitude=77.6),
        )
        self.records = {}
        for i in range(3):
            self.records[str(i)] = ("one" if i < 2 else "two", {"latitude": 12.91, "longitude": 77.6},
                                    {"drsId": "sheet"}, {"receiver": {"address": "Shahi Exports, 560102"}})
        def load(deliveries):
            data = {d.consignmentId: self.records[d.consignmentId] for d in deliveries}
            return ({cid: ({**route, "geocode_cache_id": key}, cons) for cid, (key, _, route, cons) in data.items()},
                    {key: (key, entry) for key, entry, _, _ in data.values()})
        self.patch = patch.object(review_pins, "_load_records", side_effect=load)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_shared_owner_written_once_and_distinct_pin_receives_same_point(self):
        targets, plan = review_pins._plan(self.request)
        self.assertEqual(plan["pinCount"], 2)
        payload = ApplyReviewPinsRequest(**self.request.model_dump(), revision=plan["revision"], actor="admin")
        tx, client = Mock(), Mock()
        client.collection.side_effect = lambda name: SimpleNamespace(document=lambda key: (name, key))
        def snapshot(ref):
            name, key = ref
            data = {"geocode_cache": self.records["0"][1], review_pins.ROUTING_COLLECTION: {
                        **self.records["0"][2], "geocode_cache_id": "one" if key in ("0", "1") else "two"},
                    review_pins.CONSIGNMENTS_COLLECTION: self.records["0"][3]}[name]
            return SimpleNamespace(reference=ref, to_dict=lambda: data)
        client.get_all.side_effect = lambda refs, transaction: [snapshot(ref) for ref in refs]
        previous = review_pins._commit(tx, client, payload, targets)
        self.assertEqual([p["id"] for p in previous], ["one", "two"])
        self.assertEqual(tx.update.call_count, 2)
        tx.set.assert_not_called()
        self.assertEqual([call.args[1]["latitude"] for call in tx.update.call_args_list], [12.95, 12.95])
        tx.reset_mock()
        client.get_all.side_effect = lambda refs, transaction: []
        with self.assertRaises(review_pins.Changed):
            review_pins._commit(tx, client, payload, targets)
        tx.update.assert_not_called()

    def test_missing_links_identify_only_unlinked_deliveries(self):
        import json
        from app.routers.cache import preview_pins
        request = self.request.model_copy(update={"correction": None})
        def resolve(cid, *args, **kwargs):
            if cid == "1":
                return self.records[cid]
            return None, None, {}, {}
        with patch.object(cache_verify, "_owner_for_records", side_effect=resolve):
            response = preview_pins(request)
        self.assertEqual(response.status_code, 404)
        result = json.loads(response.body)
        self.assertEqual(result["code"], "MISSING_SAVED_PIN")
        self.assertEqual(result["consignmentIds"], ["0", "2"])

    def test_145_deliveries_share_one_pin_across_read_batches(self):
        self.patch.stop()
        request = ReviewPinsRequest(
            deliveries=[dict(consignmentId=str(i), latitude=12.95, longitude=77.6) for i in range(145)],
            correction=dict(latitude=12.95, longitude=77.6),
        )
        tx, client = Mock(), Mock()
        client.collection.side_effect = lambda name: SimpleNamespace(document=lambda key: (name, key))
        data = {"geocode_cache": self.records["0"][1],
                review_pins.ROUTING_COLLECTION: {"geocode_cache_id": "shared"},
                review_pins.CONSIGNMENTS_COLLECTION: self.records["0"][3]}

        def read(refs, transaction):
            self.assertLessEqual(len(refs), 100)
            return [SimpleNamespace(reference=ref, to_dict=lambda ref=ref: data[ref[0]]) for ref in reversed(refs)]

        client.get_all.side_effect = read
        with patch.object(review_pins, "get_fs_client", return_value=client):
            targets, plan = review_pins._plan(request)
        self.assertEqual(plan["pinCount"], 1)
        self.assertEqual([len(call.args[0]) for call in client.get_all.call_args_list], [100, 100, 90, 1])
        payload = ApplyReviewPinsRequest(**request.model_dump(), revision=plan["revision"], actor="admin")
        previous = review_pins._commit(tx, client, payload, targets)
        self.assertEqual([p["id"] for p in previous], ["shared"])
        tx.update.assert_called_once()
        tx.set.assert_not_called()

    def test_changed_owner_rejected_before_any_write(self):
        revision = review_pins.preview(self.request)["revision"]
        self.records["1"] = ("different", *self.records["1"][1:])
        payload = ApplyReviewPinsRequest(**self.request.model_dump(), revision=revision, actor="admin")
        with self.assertRaises(review_pins.Changed):
            review_pins.apply(payload)

    def test_borrowed_hit_gets_own_pin_without_detaching_during_preview(self):
        self.records["2"][2]["geocode_source"] = cache_verify.SOURCE_CACHE_FUZZY
        self.records["2"][1]["address_normalized"] = "shahi exports bellandur road"
        with patch.object(review_pins, "get_cache_entry", return_value=None), \
             patch.object(review_pins, "find_cache_entry", return_value=None), \
             patch.object(cache_verify, "_detach_foreign_owner") as detach:
            targets, plan = review_pins._plan(self.request)
            self.assertEqual(targets[2].borrowed_from, "two")
            self.assertEqual(plan["newPins"], 1)
            self.assertNotEqual(targets[2].cache_id, "two")
            detach.assert_not_called()
