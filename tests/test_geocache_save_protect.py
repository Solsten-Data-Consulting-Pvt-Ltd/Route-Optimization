"""T1 (B1): a save must not wipe Google details or move a verified pin.

An executive-accepted save carries only lat/lng/formatted_address. Before the
fix every update branch of save_to_cache wrote all CACHED_RESULT_FIELDS, so
place_id/locality/area/types became None and a verified pin moved to the
accepted point with source "exec_accepted".
"""

import tests  # noqa: F401 - installs environment and offline service stubs
import unittest
from unittest.mock import patch

from app.db import geocache
from tests.test_geocache_groups import FakeBatch, FakeCollection

ADDR = "Shahi Exports Pvt Ltd, 12 Hosur Road, Bengaluru 560068"
GOOGLE = {
    "latitude": 12.9000, "longitude": 77.6000, "pincode": "560068",
    "place_id": "PLACE-SHAHI", "locality": "Bengaluru", "area": "Bommanahalli",
    "types": ["establishment", "point_of_interest"], "location_type": "ROOFTOP",
    "formatted_address": "Shahi Exports, Hosur Rd, Bengaluru",
}
# What save.py builds for a confirmed location.
ACCEPTED = {"latitude": 12.9010, "longitude": 77.6010, "formatted_address": "Hosur Rd"}


class SaveProtectTests(unittest.TestCase):
    def setUp(self):
        self.col = FakeCollection()
        client = type("C", (), {"batch": staticmethod(FakeBatch)})
        for p in (
            patch.object(geocache, "_collection", lambda: self.col),
            patch.object(geocache, "get_fs_client", lambda: client),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _entry(self, verified, **extra):
        doc_id = geocache.cache_key(geocache.normalize_address(ADDR))
        self.col.docs[doc_id] = {
            **GOOGLE, "address_normalized": geocache.normalize_address(ADDR),
            "verified": verified, "source": "verified" if verified else "api",
            "hit_count": 5, **extra,
        }
        return doc_id

    def test_exec_accepted_save_on_verified_entry_keeps_google_data_and_pin(self):
        doc_id = self._entry(True)
        geocache.save_to_cache(ADDR, ACCEPTED, lookup_address=ADDR, source="exec_accepted")
        doc = self.col.docs[doc_id]
        self.assertEqual(doc["place_id"], "PLACE-SHAHI")
        self.assertEqual(doc["locality"], "Bengaluru")
        self.assertEqual(doc["area"], "Bommanahalli")
        self.assertEqual(doc["types"], GOOGLE["types"])
        self.assertEqual((doc["latitude"], doc["longitude"]), (12.9000, 77.6000))
        self.assertEqual(doc["source"], "verified")
        self.assertEqual(doc["location_type"], "ROOFTOP")

    def test_exec_corrected_save_on_verified_entry_moves_pin_and_keeps_place_id(self):
        doc_id = self._entry(True)
        geocache.save_to_cache(ADDR, ACCEPTED, lookup_address=ADDR, source="exec_corrected")
        doc = self.col.docs[doc_id]
        self.assertEqual((doc["latitude"], doc["longitude"]), (12.9010, 77.6010))
        self.assertEqual(doc["source"], "exec_corrected")
        self.assertEqual(doc["place_id"], "PLACE-SHAHI")
        self.assertEqual(doc["locality"], "Bengaluru")

    def test_places_save_on_unverified_entry_still_refreshes_pin_and_metadata(self):
        doc_id = self._entry(False)
        fresh = {**GOOGLE, "latitude": 12.9020, "longitude": 77.6020, "area": "Garvebhavipalya"}
        geocache.save_to_cache(ADDR, fresh, lookup_address=ADDR)
        doc = self.col.docs[doc_id]
        self.assertEqual((doc["latitude"], doc["longitude"]), (12.9020, 77.6020))
        self.assertEqual(doc["area"], "Garvebhavipalya")
        self.assertEqual(doc["source"], "api")

    def test_none_fields_in_a_places_result_do_not_blank_stored_fields(self):
        doc_id = self._entry(False)
        sparse = {"latitude": 12.9001, "longitude": 77.6001, "place_id": None,
                  "locality": None, "types": [], "area": ""}
        geocache.save_to_cache(ADDR, sparse, lookup_address=ADDR)
        doc = self.col.docs[doc_id]
        self.assertEqual(doc["place_id"], "PLACE-SHAHI")
        self.assertEqual(doc["locality"], "Bengaluru")
        self.assertEqual(doc["types"], GOOGLE["types"])
        self.assertEqual(doc["area"], "Bommanahalli")
        self.assertEqual(doc["latitude"], 12.9001)

    def test_place_id_reuse_onto_verified_entry_keeps_its_pin_and_source(self):
        doc_id = self._entry(True, latitude=12.90001, longitude=77.60001, source="exec_corrected")
        other = "Shahi Exports Private Limited, Hosur Main Road, Bangalore 560068"
        self.assertNotEqual(geocache.normalize_address(other), geocache.normalize_address(ADDR))
        result = {**GOOGLE, "types": ["premise"], "partial_match": False}
        got = geocache.save_to_cache(other, result, lookup_address=other)
        self.assertEqual(got, doc_id)
        doc = self.col.docs[doc_id]
        self.assertEqual((doc["latitude"], doc["longitude"]), (12.90001, 77.60001))
        self.assertEqual(doc["source"], "exec_corrected")
        self.assertIn(geocache.normalize_address(other), doc["address_normalized_variants"])

    def test_memo_group_sibling_on_verified_entry_keeps_pin(self):
        doc_id = self._entry(True, drs_memo_group="D1:g", drs_memo_groups=["D1:g"])
        other = "Shahi, Hosur Road, Bommanahalli, Bengaluru 560068"
        geocache.save_to_cache(other, ACCEPTED, lookup_address=other,
                               source="exec_accepted", drs_memo_group="D1:g")
        doc = self.col.docs[doc_id]
        self.assertEqual(len(self.col.docs), 1)
        self.assertEqual((doc["latitude"], doc["longitude"]), (12.9000, 77.6000))
        self.assertEqual(doc["place_id"], "PLACE-SHAHI")
        self.assertEqual(doc["source"], "verified")

    def test_new_entry_keeps_full_payload(self):
        geocache.save_to_cache(ADDR, ACCEPTED, lookup_address=ADDR, source="exec_accepted")
        doc = next(iter(self.col.docs.values()))
        self.assertIsNone(doc["place_id"])
        self.assertEqual(doc["source"], "exec_accepted")
        self.assertFalse(doc["verified"])


if __name__ == "__main__":
    unittest.main()
