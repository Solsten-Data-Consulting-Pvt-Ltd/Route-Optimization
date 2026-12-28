"""Repeat-evidence tests for the cache-owner verification endpoints."""

import tests  # noqa: F401 - installs environment and offline service stubs
import unittest
from unittest.mock import patch

from google.cloud import firestore
from google.cloud.firestore_v1.transforms import ArrayRemove, ArrayUnion, Increment

from app.services import cache_verify


class _Snap:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data or {})


class _Ref:
    def __init__(self, docs, doc_id):
        self.docs, self.id = docs, doc_id
        self.deleted = False

    def get(self):
        return _Snap(self.docs.get(self.id))

    def update(self, fields):
        doc = self.docs.setdefault(self.id, {})
        for key, value in fields.items():
            if isinstance(value, ArrayUnion):
                doc[key] = list(dict.fromkeys((doc.get(key) or []) + list(value.values)))
            elif isinstance(value, ArrayRemove):
                doc[key] = [x for x in (doc.get(key) or []) if x not in value.values]
            elif isinstance(value, Increment):
                doc[key] = (doc.get(key) or 0) + value.value
            elif value is firestore.DELETE_FIELD:
                doc.pop(key, None)
            else:
                doc[key] = value

    def set(self, fields, merge=False):
        if not merge:
            self.docs[self.id] = dict(fields)
        else:
            self.docs.setdefault(self.id, {}).update(fields)

    def delete(self):
        self.deleted = True
        self.docs.pop(self.id, None)


class _Collection:
    def __init__(self, docs, conds=()):
        self.docs, self.conds = docs, conds

    def document(self, doc_id):
        return _Ref(self.docs, doc_id)

    def where(self, field, op, value):
        return _Collection(self.docs, self.conds + ((field, op, value),))

    def limit(self, _n):
        return self

    def stream(self):
        for doc_id, data in list(self.docs.items()):
            if all((data.get(f) == v) if op == "==" else (v in (data.get(f) or []))
                   for f, op, v in self.conds):
                snap = _Snap(data)
                snap.id = doc_id
                yield snap


class _Client:
    def __init__(self, docs):
        self._docs = docs
        docs["users"] = {"admin": {"role": "admin"}}

    def collection(self, name):
        return _Collection(self._docs.setdefault(name, {}))


def observation(drs_id, latitude=12.0, longitude=77.0, accuracy=20):
    return {
        "drs_id": drs_id,
        "latitude": latitude,
        "longitude": longitude,
        "accuracy": accuracy,
    }


class _OwnerFixture(unittest.TestCase):
    def setUp(self):
        self.entry = {"latitude": 12.0, "longitude": 77.0, "verified": False,
                      "address_normalized": "12 main road bengaluru"}
        self.routing = {"drsId": "DRS-1", "pincode": "560001"}
        self.consignment = {"receiver": {"address": "12 Main Road, Bengaluru 560001"}}
        self.client = _Client({"geocode_cache": {"cache-1": self.entry}})
        self.resolve = patch.object(
            cache_verify, "_resolve_owner",
            side_effect=lambda _cid: ("cache-1", self.entry, self.routing, self.consignment),
        )
        self.resolve.start()
        self.addCleanup(self.resolve.stop)
        self.client_patch = patch.object(cache_verify, "get_fs_client", return_value=self.client)
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        self.metadata = patch.object(cache_verify, "set_routing_cache_metadata")
        self.metadata.start()
        self.addCleanup(self.metadata.stop)


class CacheVerificationTests(_OwnerFixture):
    def test_delivery_does_not_verify_other_cache_entries_in_the_memo_group(self):
        self.entry["drs_memo_group"] = "D1:site"
        sibling = {"latitude": 12.021, "longitude": 77.0, "verified": False,
                   "drs_memo_group": "D1:site"}
        self.client.collection("geocode_cache").document("other").set(sibling)
        result = cache_verify.confirm("C1", observation("D1"), "driver")
        self.assertTrue(result["verified"])
        self.assertFalse(self.client.collection("geocode_cache").document("other").get().to_dict()["verified"])

    def test_one_delivery_within_500_m_verifies(self):
        # ~400 m north of the pin.
        result = cache_verify.confirm("C1", observation("ignored", 12.0036, 77.0), "driver-1")
        self.assertEqual((result["visitCount"], result["verified"]), (1, True))
        self.assertTrue(self.entry["verified"])

    def test_delivery_beyond_500_m_does_not_verify(self):
        # ~600 m north of the pin.
        result = cache_verify.confirm("C1", observation("ignored", 12.0054, 77.0), "driver-1")
        self.assertEqual((result["visitCount"], result["verified"]), (0, False))
        self.assertFalse(self.entry["verified"])

    def test_one_drs_still_counts_as_one_visit(self):
        cache_verify.confirm("C1", observation("ignored"), "driver-1")
        again = cache_verify.confirm("C2", observation("ignored"), "driver-1")
        self.assertEqual(again["visitCount"], 1)
        self.assertEqual(len(self.entry["observations"]), 1)

    def test_low_accuracy_observation_is_ignored(self):
        result = cache_verify.confirm("C1", observation("ignored", accuracy=101), "driver")
        self.assertEqual((result["visitCount"], result["verified"]), (0, False))
        self.assertFalse(result["observationAccepted"])
        self.assertNotIn("observations", self.entry)

    def test_three_agreeing_away_visits_suggest_a_pin(self):
        self.entry["observations"] = [
            observation("D1", 12.004, 77.0),
            observation("D2", 12.0041, 77.0),
            observation("D3", 12.0042, 77.0),
        ]
        suggestion = cache_verify.suggested_pin(self.entry)
        self.assertEqual(suggestion["visit_count"], 3)
        self.assertGreater(suggestion["latitude"], 12.003)

    def test_suggestion_stays_tight_while_verify_radius_is_500_m(self):
        self.assertEqual(cache_verify.GEOCODE_CACHE_VERIFY_RADIUS_METERS, 500)
        self.assertEqual(cache_verify.GEOCODE_CACHE_SUGGEST_RADIUS_METERS, 150)
        # Three visits ~300 m apart do not agree on one spot.
        self.entry["observations"] = [
            observation("D1", 12.004, 77.0),
            observation("D2", 12.0067, 77.0),
            observation("D3", 12.0094, 77.0),
        ]
        self.assertIsNone(cache_verify.suggested_pin(self.entry))

    def test_correct_returns_existing_cross_drs_visit_count(self):
        self.entry["observations"] = [observation("D1"), observation("D2")]
        result = cache_verify.correct("C1", 12.1, 77.1, "admin")
        self.assertEqual(result["visitCount"], 2)
        self.assertTrue(self.entry["verified"])
        self.assertEqual((self.entry["latitude"], self.entry["longitude"]), (12.1, 77.1))

    def test_restore_puts_back_verdict_fields_and_deletes_new_one(self):
        previous = {"id": "cache-1", "created": False, "entry": {"latitude": 1.0}}
        result = cache_verify.restore(previous)
        self.assertEqual(result, {"id": "cache-1", "restored": True})
        doc = self.client._docs["geocode_cache"]["cache-1"]
        self.assertEqual(doc["latitude"], 1.0)
        self.assertNotIn("longitude", doc)          # absent before the verdict
        self.assertNotIn("verified", doc)
        self.assertEqual(doc["address_normalized"], "12 main road bengaluru")  # not a verdict field

        self.client._docs["geocode_cache"]["new-cache"] = {"latitude": 2.0}
        cache_verify.restore({"id": "new-cache", "created": True, "entry": {}})
        self.assertNotIn("new-cache", self.client._docs["geocode_cache"])

    def test_restore_accepts_a_pre_switchover_flattened_payload(self):
        self.entry["observations"] = [observation("D1")]
        cache_verify.restore({
            "id": "cache-1", "created": False,
            "latitude": 11.0, "longitude": 76.0, "verified": False,
            "source": "api", "verified_by": None,
        })
        self.assertEqual((self.entry["latitude"], self.entry["longitude"]), (11.0, 76.0))
        self.assertFalse(self.entry["verified"])
        self.assertIn("observations", self.entry)


class RestoreTests(_OwnerFixture):
    """T5 (B4): undo restores only what a verdict changed, as real timestamps."""

    @staticmethod
    def _through_json(previous):
        import json
        return json.loads(json.dumps(previous, default=str))   # FastAPI + 3PL round trip

    def test_confirm_then_restore_keeps_later_evidence_and_a_real_expire_at(self):
        from datetime import datetime, timedelta, timezone
        expire = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
        self.entry["expire_at"] = expire
        result = cache_verify.confirm("C1", observation("x", 12.0001, 77.0), "driver")
        self.assertTrue(self.entry["verified"])
        self.assertNotIn("expire_at", self.entry)
        self.entry["observations"].append(observation("DRS-LATER", 12.0002, 77.0))

        cache_verify.restore(self._through_json(result["previous"]))
        self.assertFalse(self.entry["verified"])
        self.assertIsInstance(self.entry["expire_at"], datetime)
        self.assertEqual(self.entry["expire_at"], expire)
        self.assertNotIn("verified_by", self.entry)
        self.assertEqual(len(self.entry["observations"]), 2)
        self.assertEqual((self.entry["latitude"], self.entry["longitude"]), (12.0, 77.0))

    def test_correct_then_restore_puts_the_pin_back(self):
        result = cache_verify.correct("C1", 12.1, 77.1, "admin")
        self.assertEqual(result["previous"]["version"], 2)
        cache_verify.restore(self._through_json(result["previous"]))
        self.assertEqual((self.entry["latitude"], self.entry["longitude"]), (12.0, 77.0))
        self.assertFalse(self.entry["verified"])

    def test_legacy_whole_entry_with_text_timestamps(self):
        from datetime import datetime
        self.entry["observations"] = [observation("D1")]
        cache_verify.restore({"id": "cache-1", "created": False, "entry": {
            "latitude": 11.0, "longitude": 76.0, "verified": True, "verified_by": "ops",
            "verified_at": "2026-12-01T10:00:00+00:00", "source": "verified",
            "created_at": "2026-11-01T10:00:00+00:00", "observations": [],
        }})
        self.assertIsInstance(self.entry["verified_at"], datetime)
        self.assertEqual(len(self.entry["observations"]), 1)     # untouched
        self.assertNotIn("created_at", self.entry)               # never written back
        self.assertEqual((self.entry["latitude"], self.entry["verified"]), (11.0, True))

    def test_created_entry_used_by_other_rows_is_unverified_not_deleted(self):
        self.client._docs["geocode_cache"]["new"] = {"latitude": 1.0, "verified": True}
        self.client._docs["consignments_routing"] = {
            "C1": {"geocode_cache_id": "new"}, "C9": {"geocode_cache_id": "new"},
        }
        cache_verify.restore({"id": "new", "created": True, "version": 2,
                              "fields": {}, "absent": [], "consignmentId": "C1"})
        doc = self.client._docs["geocode_cache"]["new"]
        self.assertFalse(doc["verified"])
        self.assertEqual(doc["unverified_reason"], "verdict_undone")

    def test_created_entry_only_used_by_its_own_consignment_is_deleted(self):
        self.client._docs["geocode_cache"]["new"] = {"latitude": 1.0, "verified": True}
        self.client._docs["consignments_routing"] = {"C1": {"geocode_cache_id": "new"}}
        cache_verify.restore({"id": "new", "created": True, "version": 2,
                              "fields": {}, "absent": [], "consignmentId": "C1"})
        self.assertNotIn("new", self.client._docs["geocode_cache"])

    def test_missing_entry_is_reported_not_recreated(self):
        result = cache_verify.restore({"id": "gone", "created": False, "version": 2,
                                       "fields": {"latitude": 1.0}, "absent": []})
        self.assertFalse(result["restored"])
        self.assertNotIn("gone", self.client._docs["geocode_cache"])


class BorrowedOwnerTests(unittest.TestCase):
    """T6 (B3, B10): a fuzzy-served parcel's correction and evidence belong to
    its own address, not to the entry that lent it a pin."""

    TOWER_C = "tower c godrej park retreat chikkakkannahalli carmelaram bengaluru karnataka india"
    TOWER_A_ADDR = "Tower A, Godrej Park Retreat, Chikkakkannahalli, Carmelaram, Bengaluru 562125"

    def setUp(self):
        self.tower_a = cache_verify.normalize_address(self.TOWER_A_ADDR)
        self.docs = {"geocode_cache": {"towerc": {
            "address_normalized": self.TOWER_C,
            "address_normalized_variants": [self.TOWER_C, self.tower_a],  # fuzzy hit recorded it
            "latitude": 12.9000, "longitude": 77.7000, "verified": True, "source": "verified",
        }}}
        self.client = _Client(self.docs)
        self.routing = {"drsId": "DRS-7", "geocode_cache_id": "towerc",
                        "geocode_source": "cache_fuzzy", "pincode": "562125"}
        self.consignment = {"receiver": {"address": self.TOWER_A_ADDR}}
        self.metadata = []
        cache = self.docs["geocode_cache"]

        def save(address, result, lookup_address=None, source="api"):
            norm = cache_verify.normalize_address(lookup_address or address)
            cache["own"] = {"address_normalized": norm, "address_normalized_variants": [norm],
                            "latitude": result["latitude"], "longitude": result["longitude"],
                            "verified": False, "source": source}
            return "own"

        for name, kwargs in (
            ("get_fs_client", {"return_value": self.client}),
            ("_routing", {"return_value": self.routing}),
            ("_consignment", {"return_value": self.consignment}),
            ("invalidate_snapshot", {}),
            ("save_to_cache", {"side_effect": save}),
            ("set_routing_cache_metadata", {"side_effect": self.metadata.append}),
            ("get_cache_entry", {"side_effect": lambda cid: (cid, dict(cache[cid])) if cid in cache else None}),
            ("find_cache_entry", {"side_effect": lambda n: next(
                ((cid, dict(d)) for cid, d in cache.items()
                 if n in (d.get("address_normalized_variants") or [])), None)}),
            ("find_merged_keeper", {"side_effect": lambda old: next(
                ((cid, dict(d)) for cid, d in cache.items()
                 if old in (d.get("merged_from") or [])), None)}),
        ):
            p = patch.object(cache_verify, name, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(cache_verify.drs_memo, "load_entries", return_value={})
        p.start()
        self.addCleanup(p.stop)

    def test_correct_moves_the_parcels_own_entry_not_the_served_one(self):
        result = cache_verify.correct("C-A", 12.9050, 77.7050, "admin")
        towerc = self.docs["geocode_cache"]["towerc"]
        own = self.docs["geocode_cache"]["own"]
        self.assertEqual((towerc["latitude"], towerc["longitude"]), (12.9000, 77.7000))
        self.assertNotIn(self.tower_a, towerc["address_normalized_variants"])
        self.assertEqual(result["id"], "own")
        self.assertEqual((own["latitude"], own["longitude"]), (12.9050, 77.7050))
        self.assertTrue(own["verified"])
        self.assertTrue(result["previous"]["created"])
        self.assertEqual(self.metadata[-1]["C-A"]["cache_id"], "own")
        self.assertTrue(self.metadata[-1]["C-A"]["owned"])

    def test_existing_own_entry_is_moved_and_its_old_pin_kept_for_undo(self):
        own = cache_verify.normalize_address(self.TOWER_A_ADDR)
        self.docs["geocode_cache"]["mine"] = {
            "address_normalized": own, "address_normalized_variants": [own],
            "latitude": 12.9100, "longitude": 77.7100, "verified": False,
        }
        result = cache_verify.correct("C-A", 12.9050, 77.7050, "admin")
        self.assertEqual(result["id"], "mine")
        self.assertFalse(result["previous"]["created"])
        self.assertEqual(result["previous"]["fields"]["latitude"], 12.9100)
        self.assertEqual(self.docs["geocode_cache"]["mine"]["latitude"], 12.9050)
        self.assertEqual(self.docs["geocode_cache"]["towerc"]["latitude"], 12.9000)

    def test_a_second_correction_after_owning_is_not_borrowed_again(self):
        cache_verify.correct("C-A", 12.9050, 77.7050, "admin")
        self.routing.update({"geocode_cache_id": "own", "geocode_cache_owned": True})
        result = cache_verify.correct("C-A", 12.9060, 77.7060, "admin")
        self.assertEqual(result["id"], "own")
        self.assertFalse(result["previous"]["created"])
        self.assertEqual(self.docs["geocode_cache"]["own"]["latitude"], 12.9060)

    def test_far_delivery_adds_no_evidence_to_the_borrowed_entry(self):
        result = cache_verify.confirm(
            "C-A", {"latitude": 12.9027, "longitude": 77.7000, "accuracy": 10}, "driver")  # ~300 m
        self.assertFalse(result["observationAccepted"])
        self.assertNotIn("observations", self.docs["geocode_cache"]["towerc"])

    def test_near_delivery_is_still_evidence_for_the_borrowed_entry(self):
        result = cache_verify.confirm(
            "C-A", {"latitude": 12.9009, "longitude": 77.7000, "accuracy": 10}, "driver")  # ~100 m
        self.assertTrue(result["observationAccepted"])
        self.assertEqual(len(self.docs["geocode_cache"]["towerc"]["observations"]), 1)

    def test_exact_served_parcel_is_not_borrowed(self):
        self.routing["geocode_source"] = "cache_exact"
        cache_verify.correct("C-A", 12.9050, 77.7050, "admin")
        self.assertEqual(self.docs["geocode_cache"]["towerc"]["latitude"], 12.9050)

    def test_a_merged_away_id_resolves_to_its_keeper(self):
        cache = self.docs["geocode_cache"]
        cache["keeper"] = cache.pop("towerc")
        cache["keeper"]["merged_from"] = ["towerc"]
        cache["keeper"]["address_normalized_variants"] = [self.TOWER_C]
        self.routing["geocode_source"] = "cache_exact"
        owner = cache_verify._resolve_owner("C-A")
        self.assertEqual(owner[0], "keeper")


class VerifyRulesTests(_OwnerFixture):
    """T2 (B5): what a delivery may do to a verdict."""

    def _verified(self, **extra):
        from datetime import datetime, timezone
        self.entry.update({
            "verified": True, "verified_by": "exec-ravi", "source": "exec_corrected",
            "verified_at": datetime(2026, 12, 1, tzinfo=timezone.utc), **extra,
        })

    def test_area_only_entry_keeps_the_observation_but_is_not_verified(self):
        self.entry["address_normalized"] = "valliamma layout bengaluru karnataka india"
        result = cache_verify.confirm("C1", observation("x", 12.00009, 77.0), "driver")  # ~10 m
        self.assertFalse(result["verified"])
        self.assertFalse(self.entry["verified"])
        self.assertEqual(len(self.entry["observations"]), 1)
        self.assertTrue(result["observationAccepted"])

    def test_precise_entry_and_delivery_at_300_m_verifies(self):
        result = cache_verify.confirm("C1", observation("x", 12.0027, 77.0), "driver")  # ~300 m
        self.assertTrue(result["verified"])
        self.assertEqual(self.entry["source"], "verified")

    def test_one_far_run_on_a_person_placed_pin_keeps_it_verified_and_its_history(self):
        self._verified()
        result = cache_verify.confirm("C1", observation("x", 12.0243, 77.0), "driver")  # ~2.7 km
        self.assertTrue(result["verified"])
        self.assertTrue(self.entry["verified"])
        self.assertEqual(self.entry["source"], "exec_corrected")
        self.assertEqual(self.entry["verified_by"], "exec-ravi")
        self.assertNotIn("unverified_reason", self.entry)

    def test_near_delivery_on_verified_entry_counts_instead_of_overwriting(self):
        self._verified()
        cache_verify.confirm("C1", observation("x", 12.0001, 77.0), "driver-9")
        self.assertEqual(self.entry["verified_by"], "exec-ravi")
        self.assertEqual(self.entry["source"], "exec_corrected")
        self.assertEqual(self.entry["confirm_count"], 1)
        self.assertIn("last_confirmed_at", self.entry)

    def test_two_separate_far_runs_send_it_back_to_review_without_moving_the_pin(self):
        from datetime import datetime, timedelta, timezone
        self._verified(observations=[{
            "drs_id": "DRS-0", "latitude": 12.0100, "longitude": 77.0, "accuracy": 10,
            "observed_at": "2026-12-03T10:00:00+00:00",
        }])
        result = cache_verify.confirm("C1", observation("x", 12.0101, 77.0), "driver")  # 2nd run, ~1.1 km
        self.assertFalse(result["verified"])
        self.assertEqual(result["unverifiedReason"], "deliveries_far_from_pin")
        self.assertFalse(self.entry["verified"])
        self.assertEqual(self.entry["unverified_reason"], "deliveries_far_from_pin")
        self.assertEqual((self.entry["latitude"], self.entry["longitude"]), (12.0, 77.0))
        left = self.entry["expire_at"] - datetime.now(timezone.utc)
        self.assertTrue(timedelta(days=13, hours=23) < left <= timedelta(days=14))

    def test_far_runs_before_the_verification_do_not_count(self):
        self._verified(observations=[{
            "drs_id": "DRS-0", "latitude": 12.0100, "longitude": 77.0, "accuracy": 10,
            "observed_at": "2026-11-20T10:00:00+00:00",   # before verified_at
        }])
        result = cache_verify.confirm("C1", observation("x", 12.0101, 77.0), "driver")
        self.assertTrue(result["verified"])
        self.assertTrue(self.entry["verified"])

    def test_two_far_parcels_in_the_same_drs_are_one_run(self):
        self._verified()
        cache_verify.confirm("C1", observation("x", 12.0101, 77.0), "driver")
        result = cache_verify.confirm("C2", observation("x", 12.0102, 77.0), "driver")
        self.assertTrue(result["verified"])
        self.assertTrue(self.entry["verified"])
        self.assertEqual(len(self.entry["observations"]), 1)


if __name__ == "__main__":
    unittest.main()


class ForeignOwnerTests(unittest.TestCase):
    """A fuzzy hit once linked Purva Skydale to the RBD Still Water entry
    (prod 2026-11-25); a correction then overwrote RBD's pin."""

    RBD = "rbd still water apartments silver country road haralur road bengaluru karnataka india"
    SKYDALE_ADDR = "Tower, Purva Skydale Apartments, Harlur, Silver County Road, Bangalore, Karnataka 560068, India"

    def setUp(self):
        self.skydale = cache_verify.normalize_address(self.SKYDALE_ADDR)
        self.docs = {"geocode_cache": {"rbd": {
            "address_normalized": self.RBD,
            "address_normalized_variants": [self.RBD, self.skydale],
            "latitude": 12.8980267, "longitude": 77.6653239, "verified": True,
        }}}
        self.client = _Client(self.docs)
        self.consignment = {"receiver": {"address": self.SKYDALE_ADDR}}
        self.routing = {"drsId": "DRS-2", "geocode_cache_id": "rbd"}
        for target, value in (
            ("get_fs_client", self.client),
        ):
            p = patch.object(cache_verify, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        for name, value in (
            ("_routing", self.routing), ("_consignment", self.consignment),
        ):
            p = patch.object(cache_verify, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(cache_verify, "get_cache_entry",
                         side_effect=lambda cid: (cid, dict(self.docs["geocode_cache"][cid]))
                         if cid in self.docs["geocode_cache"] else None)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(cache_verify, "find_cache_entry",
                         side_effect=lambda n: next(
                             ((cid, dict(d)) for cid, d in self.docs["geocode_cache"].items()
                              if n in (d.get("address_normalized_variants") or [])), None))
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(cache_verify, "invalidate_snapshot")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(cache_verify.drs_memo, "load_entries", return_value={})
        p.start()
        self.addCleanup(p.stop)

    def test_other_building_entry_is_not_the_owner_and_loses_the_stray_spelling(self):
        # ArrayRemove is not modelled by the fake _Ref, so check the call instead.
        removed = []
        real_update = _Ref.update

        def update(ref, fields):
            from google.cloud.firestore_v1.transforms import ArrayRemove
            value = fields.get("address_normalized_variants")
            if isinstance(value, ArrayRemove):
                removed.extend(value.values)
                return
            real_update(ref, fields)

        with patch.object(_Ref, "update", update):
            owner = cache_verify._resolve_owner("HRD62119876")
        self.assertIsNone(owner[0])
        self.assertEqual(set(removed), {self.skydale})
        self.assertEqual(self.docs["geocode_cache"]["rbd"]["latitude"], 12.8980267)

    def test_same_building_spelling_variant_is_still_the_owner(self):
        self.consignment["receiver"]["address"] = (
            "RBD Still Water Apartments, Silver County Road, Haralur Road, Bengaluru, Karnataka 560102"
        )
        owner = cache_verify._resolve_owner("RKT10770703")
        self.assertEqual(owner[0], "rbd")
