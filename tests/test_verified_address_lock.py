"""In-memory scan, edit, bulk save and admin regression tests."""
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

import tests  # installs offline project configuration
from app.db import geocache, drs_memo
from app.services import save, cache_verify
from app.schemas import ConfirmedLocation
from tests.test_geocache_groups import FakeCollection
from tests.test_drs_address_memo import FakeMemoStore
from tests.test_address_resolution_pipeline import _Doc

ADDRESS = "Shahi Exports Pvt Ltd, Ambalipura, Sarjapura Road, Bellandur Gate, Bengaluru 560102"
OLD = (12.91913, 77.67055)
MOVED = (12.89985, 77.66748)


def submitted(point=MOVED, corrected=True, **kwargs):
    return ConfirmedLocation(latitude=point[0], longitude=point[1], corrected=corrected,
                             overriddenBy=kwargs.pop("actor", "exec"), **kwargs)


def point(data):
    return data["latitude"], data["longitude"]


class VerifiedLockTests(unittest.TestCase):
    def test_preview_then_accept_rechecks_only_once_and_ignores_stale_memo(self):
        self.entry.update(pincode="560102", address_raw=ADDRESS)
        before = self.entry.copy()
        label = ADDRESS.replace("Sarjapura Road", "Sarjapura Main Road").replace("560102", "560103")
        match = save.consignment_match_info({"address": label})
        drs_memo.remember("DRS1", match, self.entry, drs_memo.SOURCE_GLOBAL_CACHE, cache_id="verified")
        fresh = dict(latitude=MOVED[0], longitude=MOVED[1], pincode="560103", types=["premise"])
        with patch.object(save, "places_search_classified",
                          return_value=(fresh, None, None, "CONFIDENT", "places")) as lookup:
            preview = save.preview_geocode("", label, drs_id="DRS1")
            self.assertEqual(point(preview), MOVED)
            _, rows = self._save({"A": submitted(point=point(preview), corrected=False, source=preview["source"],
                                                  resolution=preview["resolution"], pincode=preview["pincode"])}, label)
        lookup.assert_called_once()
        self.assertEqual(point(rows[0]), MOVED)
        self.assertEqual(self.entry, before)
        self.assertEqual(point(next(iter(self.memo.docs["DRS1"]["entries"].values()))), OLD)

    def test_matching_fuzzy_owner_remains_protected_from_an_executive_move(self):
        self.entry.update(pincode="560102", address_raw=ADDRESS)
        label = ADDRESS.replace("Sarjapura Road", "Sarjapura Main Road")
        with patch.object(save, "places_search_classified") as lookup:
            _, rows = self._save({"A": submitted()}, label)
        lookup.assert_not_called()
        self.assertEqual(point(rows[0]), OLD)
        self.assertEqual(rows[0]["geocode_source"], "cache_fuzzy")
        self.assertEqual(point(self.entry), OLD)
        self.assertFalse(rows[0]["locationOverridden"])

    def test_conflicting_fuzzy_preview_cannot_teach_or_move_its_verified_owner(self):
        self.entry.update(pincode="560102", address_raw=ADDRESS, place_id="same-id")
        before = self.entry.copy()
        label = ADDRESS.replace("Sarjapura Road", "Sarjapura Main Road").replace("560102", "560103")
        fresh = dict(latitude=OLD[0] + .0001, longitude=OLD[1], pincode="560103",
                     types=["premise"], place_id="same-id")
        with patch.object(save, "places_search_classified",
                          return_value=(fresh, None, None, "CONFIDENT", "places")) as lookup:
            _, rows = self._save({"A": submitted(point=OLD, corrected=False, source="cache_fuzzy",
                                                  resolution="KNOWN_GOOD", pincode="560102")}, label)
        lookup.assert_called_once()
        self.assertEqual(point(rows[0]), point(fresh))
        self.assertEqual(rows[0]["geocode_source"], "places")
        self.assertEqual(self.entry, before)
        owner = self.set_routing_cache_metadata.call_args.args[0]["A"]["cache_id"]
        self.assertNotEqual(owner, "verified")
        self.assertFalse(self.cache.docs[owner]["verified"])

    def test_fuzzy_conflict_never_falls_back_to_the_old_pin_on_lookup_failure(self):
        self.entry.update(pincode="560102", address_raw=ADDRESS)
        label = ADDRESS.replace("Sarjapura Road", "Sarjapura Main Road").replace("560102", "560103")
        with patch.object(save, "places_search_classified",
                          return_value=(None, "Offline", "GEOCODING_API_ERROR", "SERVICE_ERROR", None)):
            result, rows = self._save({"A": None}, label)
        self.assertEqual(result["failed"], 1)
        self.assertIsNone(rows[0]["latitude"])
        self.assertEqual(len(self.cache.docs), 1)
        self.assertEqual(point(self.entry), OLD)

    def setUp(self):
        self.memo = FakeMemoStore()
        self.cache, self.users, self.routing = FakeCollection(), FakeCollection(), FakeCollection()
        self.users.docs.update({"exec": {"role": "executive"}, "ops": {"role": "admin"}})
        self.db = Mock()
        self.db.collection.side_effect = {"users": self.users, "consignments_routing": self.routing,
                                          "geocode_cache": self.cache}.__getitem__
        geocache.invalidate_snapshot()
        self.addCleanup(geocache.invalidate_snapshot)
        for module in (geocache, cache_verify):
            self.enterContext(patch.object(module, "get_fs_client", return_value=self.db))
        self.enterContext(patch.object(drs_memo, "_doc", side_effect=self.memo.doc))
        self.enterContext(patch.object(save, "_use_v2", return_value=True))
        self.enterContext(patch.object(save, "_use_name_match", return_value=False))
        for name in ("merge_routing_rows", "deactivate_stale_routing_rows",
                     "upsert_consignments_routing", "write_drs_cache_metrics",
                     "set_routing_cache_metadata", "set_routing_candidates"):
            setattr(self, name, self.enterContext(patch.object(save, name)))
        self.enterContext(patch.object(save, "fetch_rows_by_consignment_drs_pairs", return_value=[]))
        self.entry = {"address_normalized": geocache.normalize_address(ADDRESS),
                      "latitude": OLD[0], "longitude": OLD[1], "verified": True, "source": "verified"}
        self.cache.docs["verified"] = self.entry

    def _save(self, locations, address=ADDRESS):
        docs = [_Doc(k, address=address) for k in locations]
        with patch.object(save, "get_consignments_by_id", return_value=(docs, [])):
            result = save.save_consignments_pipeline(list(locations), locations)
        return result, self.merge_routing_rows.call_args.args[0]

    def test_bulk_legacy_correction_stale_preview_and_forged_admin(self):
        locations = {"A": submitted(), "B": submitted(corrected=False, source="cache_exact"),
                     "C": submitted(source="admin"), "D": submitted(point=OLD),
                     "E": submitted(point=(OLD[0] + .000001, OLD[1]))}
        with self.assertLogs(save.logger, level="WARNING") as logs:
            result, rows = self._save(locations)
        self.assertEqual(result["saved"], 5)
        for row in rows:
            self.assertEqual(point(row), OLD)
            self.assertFalse(row["locationOverridden"])
            self.assertIsNone(row["overriddenBy"])
            self.assertEqual(row["geocode_source"], "cache_exact")
        events = {json.loads(rec.getMessage())["consignmentId"]: json.loads(rec.getMessage())
                  for rec in logs.records}
        self.assertEqual(set(events), {"A", "B", "C", "E"})
        self.assertEqual(events["A"]["actorId"], "exec")
        self.assertEqual(events["A"]["requested"], list(MOVED))
        self.assertEqual(events["A"]["retained"], list(OLD))
        self.assertIn("time", events["A"])
        self.assertEqual(len(self.cache.docs), 1)
        self.assertEqual(point(self.entry), OLD)
        memo = list(self.memo.docs["DRS1"]["entries"].values())
        self.assertEqual([point(entry) for entry in memo], [OLD])

    def test_admin_can_correct_and_history_retains_prior_coordinates(self):
        _, rows = self._save({"A": submitted(source="admin", actor="ops")})
        self.assertEqual(point(rows[0]), MOVED)
        self.assertEqual(rows[0]["geocode_source"], "admin")
        self.assertEqual(point(self.entry), OLD)  # only explicit admin verification writes it
        with patch.object(cache_verify, "_resolve_owner", return_value=("verified", self.entry.copy(), {}, {})), \
             patch.object(cache_verify, "set_routing_cache_metadata"), \
             self.assertLogs(cache_verify.__name__, level="INFO") as audit:
            cache_verify.correct("A", *MOVED, "ops")
        self.assertEqual(point(self.entry), MOVED)
        self.assertEqual(self.entry["verified_by"], "ops")
        self.assertEqual(json.loads(audit.records[-1].getMessage())["previous"], list(OLD))

    def test_direct_correction_requires_admin_before_resolving_any_owner(self):
        for uid in ("exec", "missing"):
            with self.assertRaises(PermissionError):
                cache_verify.correct("A", *MOVED, uid)
        self.assertEqual(point(self.entry), OLD)

    def test_verified_duplicates_reuse_canonical_pin_on_preview_and_save(self):
        # A short business label is also stored as an alias of longer spellings.
        normalized = self.entry["address_normalized"]
        for i, delta in enumerate((1.8e-15, .0000158, 0, .0000158)):
            self.cache.docs[f"alias-{i}"] = dict(
                self.entry, latitude=OLD[0] + delta,
                address_normalized=f"{normalized} ward {i}",
                address_normalized_variants=[normalized])
        before = {k: point(v) for k, v in self.cache.docs.items()}
        with patch.object(save, "places_search_classified") as places:
            preview = save.preview_geocode("", ADDRESS)
            self.assertEqual(preview["resolution"], "KNOWN_GOOD")
            self.assertEqual(point(preview), OLD)
            result, rows = self._save({"scan": None, "accepted": submitted(corrected=False)})
        places.assert_not_called()
        self.assertEqual(result["saved"], 2)
        for row in rows:
            self.assertEqual(row["geocode_source"], "cache_exact")
            self.assertEqual(point(row), OLD)
        self.assertEqual(before, {k: point(v) for k, v in self.cache.docs.items()})

    def test_verified_alias_only_choice_is_stable_across_read_order(self):
        normalized = self.entry["address_normalized"]
        self.entry.update(address_normalized=normalized + " east",
                          address_normalized_variants=[normalized])
        self.cache.docs["alias"] = dict(self.entry, latitude=OLD[0] + .00001)
        for _ in range(2):
            self.assertEqual(geocache._verified_exact(normalized)[0], "alias")
            self.cache.docs = dict(reversed(self.cache.docs.items()))

    def test_nearby_pins_cannot_resolve_weak_or_fuzzy_matches(self):
        self.cache.docs["other"] = dict(self.entry, latitude=OLD[0] + .00001)
        with self.assertRaises(geocache.VerifiedPinConflict):
            geocache._fuzzy_lookup(self.entry["address_normalized"], strict=True)
        for entry in self.cache.docs.values():
            entry["address_normalized"] = "sarjapura road bengaluru"
        with self.assertRaises(geocache.VerifiedPinConflict):
            geocache._verified_exact("sarjapura road bengaluru")

    def test_verified_pin_tolerance_cannot_chain_across_a_building(self):
        # Both are 1.2 m from the first pin, but 2.4 m from each other.
        for sign in (-1, 1):
            self.cache.docs[str(sign)] = dict(self.entry, latitude=OLD[0] + sign * .000011)
        with self.assertRaises(geocache.VerifiedPinConflict):
            geocache._verified_exact(self.entry["address_normalized"])

    def test_nearby_different_gates_still_require_review(self):
        self.entry["address_raw"] = "Gate 1, " + ADDRESS
        self.cache.docs["other"] = dict(self.entry, latitude=OLD[0] + .00001,
                                         address_raw="Gate 2, " + ADDRESS)
        with self.assertRaises(geocache.VerifiedPinConflict):
            geocache._verified_exact(self.entry["address_normalized"])

    def test_conflicting_verified_alias_stops_for_admin_without_learning(self):
        self.cache.docs["other"] = dict(self.entry, latitude=MOVED[0], longitude=MOVED[1],
            address_normalized="another spelling", address_normalized_variants=[self.entry["address_normalized"]])
        result, rows = self._save({"A": submitted()})
        self.assertEqual(result["failed"], 1)
        self.assertEqual(rows[0]["geocode_resolution"], "MULTI_CANDIDATE")
        self.assertIn("Admin review", rows[0]["geocode_error"])
        self.assertIsNone(rows[0]["latitude"])
        self.assertFalse(self.memo.docs)
        self.assertEqual(point(self.entry), OLD)

    def test_alias_and_reordered_label_use_live_pin(self):
        alias = ADDRESS.replace("Ambalipura", "Gate 12 Ambalipura")
        self.entry["address_normalized_variants"] = [geocache.normalize_address(alias)]
        _, rows = self._save({"A": submitted()}, alias)
        self.assertEqual(point(rows[0]), OLD)
        geocache._verified_entries()
        self.entry["latitude"] = 12.918
        label = ADDRESS.replace("Ambalipura, Sarjapura Road", "Sarjapura Road, Ambalipura")
        _, rows = self._save({"B": submitted()}, label)
        self.assertEqual(rows[0]["latitude"], 12.918)
        self.assertEqual(rows[0]["geocode_source"], "cache_fuzzy")

    def test_new_and_unverified_corrections_remain_editable(self):
        self.cache.docs.clear()
        for coords in [MOVED, OLD]:
            result, rows = self._save({"A": submitted(point=coords)})
            self.assertEqual(result["failed"], 0)
            self.assertEqual(point(rows[0]), coords)
            entry = next(iter(self.cache.docs.values()))
            self.assertFalse(entry["verified"])
            self.assertEqual(point(entry), coords)

    def test_previous_merged_owner_protects_only_the_same_drs_and_label(self):
        self.entry["merged_from"] = ["removed"]
        address = "Shahi Exports, AKR"
        self.routing.docs["A"] = {"drsId": "DRS1", "receiverAddress": address,
                                  "geocode_cache_id": "removed"}
        _, rows = self._save({"A": submitted()}, address)
        self.assertEqual(point(rows[0]), OLD)
        normalized = geocache.normalize_address(address)
        self.assertIsNone(geocache._linked_verified_owner(normalized, "A", "DRS2"))
        self.assertIsNone(geocache._linked_verified_owner("other address", "A", "DRS1"))

    def test_ordinary_scan_cannot_fall_back_to_places_on_a_conflict(self):
        self.cache.docs["other"] = dict(self.entry, latitude=MOVED[0])
        with patch.object(save, "places_search_classified") as places:
            result, rows = self._save({"A": None})
        self.assertEqual(result["failed"], 1)
        self.assertIsNone(rows[0]["latitude"])
        choices = self.set_routing_candidates.call_args.args[0]["A"]
        self.assertEqual({point(c) for c in choices}, {OLD, (MOVED[0], OLD[1])})
        self.assertTrue(all("address_raw" not in c for c in choices))
        places.assert_not_called()

    def test_verified_memo_wins_even_if_the_next_label_misses_the_cache(self):
        self._save({"A": submitted(point=OLD)})
        with patch.object(save, "get_cached_geocode_with_outcome", return_value=(None, "miss")):
            _, rows = self._save({"B": submitted()})
        self.assertEqual(point(rows[0]), OLD)
        self.assertFalse(rows[0]["locationOverridden"])
        self.assertEqual(rows[0]["geocode_source"], "memo")
        self.assertEqual(point(self.entry), OLD)

    def test_save_does_not_assume_miss_when_lookup_fails(self):
        with patch.object(geocache, "_verified_exact", side_effect=RuntimeError("offline")), \
             self.assertRaisesRegex(RuntimeError, "offline"):
            self._save({"A": submitted()})
        self.merge_routing_rows.assert_not_called()
        self.assertFalse(self.memo.docs)

    def test_cache_refresh_is_conditional_on_unverified_read_version(self):
        snap, ref = Mock(update_time=datetime.now(timezone.utc)), Mock()
        geocache._refresh(snap, ref, {"latitude": MOVED[0]})
        self.assertEqual(ref.update.call_args.kwargs["option"]._last_update_time, snap.update_time)
