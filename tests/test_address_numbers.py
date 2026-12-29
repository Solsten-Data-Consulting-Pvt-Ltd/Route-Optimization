"""A different block, main or cross is a different place.

DHRD10292 (28 Dec 2026): "3rd Block East, 16th A Main" and "2nd Block, 7th
Main, 10th Cross" were both given the pin of "4th Block, 10th Main / 34th A
Cross" because the words are similar, and the spelling was then saved so every
later lookup was an "exact" hit.
"""

import tests  # noqa: F401 - installs environment and offline service stubs
import unittest
from unittest.mock import patch

from app.db import geocache
from app.services import cache_verify
from app.services.address_match import (
    conflicting_numbers, drs_match, match_info_from_address, numbered_parts,
)
from tests.test_geocache_groups import FakeBatch, FakeCollection

OWNER = "4th Block Jayanagar, 34th A Cross 10th Main Road, Bengaluru, Karnataka 560011, India"
STOP_9 = "Apt, Jayanagar 3rd Block East, 16th A Main Road, Bengaluru, Karnataka 560011, India"
STOP_10 = "KRISHNA, Jayanagar 2nd Block, 7th Main Road, 10th Cross, Bangalore, Karnataka 560011, India"
PIN = (12.9250864, 77.5848927)


class ComparisonTests(unittest.TestCase):
    def test_different_places_conflict(self):
        for left, right in (
            (STOP_9, OWNER),
            (STOP_10, OWNER),
            ("4th Block, 10th Main, 7th Cross", "4th Block, 7th Main, 10th Cross"),
            ("3rd Block, 16th Main, 40th Cross", "4th Block, 16th Main, 40th Cross"),
            ("7th Block, 32nd Cross", "7th Block, 32nd B Cross"),
            ("3rd Block East, 5th Main", "3rd Block West, 5th Main"),
            ("4th T Block, 9th Main", "4th Block, 9th Main"),
            ("A Block, Shubh Enclave", "B Block, Shubh Enclave"),
            ("BTM 2nd Stage", "BTM 1st Stage"),
            ("HSR Sector 2", "HSR Sector 7"),
            # Each names a street the other lacks.
            ("4th Block, 33rd Cross Road", "4th Block, 9th Main Road"),
        ):
            with self.subTest(left=left, right=right):
                self.assertTrue(conflicting_numbers(left, right))
                self.assertTrue(conflicting_numbers(right, left))

    def test_spellings_of_one_place_do_not_conflict(self):
        for left, right in (
            ("16th A Main Road", "16A Main Rd"),
            ("16th 'A' Main", "16th A Main"),
            ("34th A Cross, 10th Main", "10th Main, 34th A Cross Road"),
            ("Jayanagar 4th Block", "Jayanagar, Block 4"),
            ("Banashankari II Stage", "Banashankari 2nd Stage"),
            ("5thblock, 4th cross", "5th Block 4th Crs"),
            ("HSR Layout Sector 2", "HSR Layout, 2nd Sector"),
            ("3rd Block East, 5th Main", "3rd Block, 5th Main"),
            # A lettered apartment block is not the area's numbered block.
            ("Raheja Residency, A Block", "Raheja Residency, 3rd Block"),
            # Extra detail on one side only.
            ("Rainbow Drive, Sarjapura Main Road", "Rainbow Drive, Sarjapura Main Road, 4th Cross"),
            ("1st and 2nd Cross, 5th Main", "2nd Cross, 5th Main"),
        ):
            with self.subTest(left=left, right=right):
                self.assertFalse(conflicting_numbers(left, right))
                self.assertFalse(conflicting_numbers(right, left))

    def test_door_numbers_and_road_widths_are_not_streets(self):
        self.assertEqual(numbered_parts("No 12, Main Road, Bengaluru 560011"), {})
        self.assertEqual(numbered_parts("123 Main Road"), {})
        self.assertEqual(numbered_parts("#12 main road"), {})
        self.assertEqual(numbered_parts("80 Feet Road, 100 Feet Ring Road"), {})
        self.assertEqual(set(numbered_parts("6th Block 80 Feet Road")), {"block"})
        self.assertEqual(numbered_parts("HSR Sector 2 Main Road"), {"sector": frozenset({("2", "", "")})})

    def test_drs_memo_does_not_join_swapped_numbers(self):
        a = match_info_from_address("Jayanagar 4th Block, 10th Main, 7th Cross, Bangalore 560011")
        b = match_info_from_address("Jayanagar 4th Block, 7th Main, 10th Cross, Bangalore 560011")
        self.assertIsNone(drs_match(a, b))


class _Client:
    def __init__(self, collection):
        self._collection = collection

    def batch(self):
        return FakeBatch()

    def collection(self, _name):
        return self._collection


class CacheFlowTests(unittest.TestCase):
    def setUp(self):
        self.col = FakeCollection()
        client = _Client(self.col)
        for target, name, value in (
            (geocache, "_collection", lambda: self.col),
            (geocache, "get_fs_client", lambda: client),
            (cache_verify, "get_fs_client", lambda: client),
        ):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        geocache.invalidate_snapshot()
        self.addCleanup(geocache.invalidate_snapshot)
        # The production entry, including the two spellings it had absorbed.
        self.col.docs["owner"] = {
            "address_raw": OWNER, "address_normalized": geocache.normalize_address(OWNER),
            "address_normalized_variants": [geocache.normalize_address(a) for a in (OWNER, STOP_9, STOP_10)],
            "latitude": PIN[0], "longitude": PIN[1], "verified": True, "source": "verified",
            "pincode": "560041", "label_pincodes": ["560011", "560041"], "hit_count": 3,
            "formatted_address": "10th Main Rd & 34th A Cross Rd, 4th Block",
        }

    def _lookup(self, address, **kwargs):
        return geocache.get_cached_geocode_with_outcome(address, lookup_address=address, **kwargs)

    def test_saved_wrong_spelling_is_not_served(self):
        for address in (STOP_9, STOP_10):
            for strict in (False, True):
                with self.subTest(address=address, strict=strict):
                    self.assertEqual(self._lookup(address, strict=strict), (None, "miss"))

    def test_the_owners_own_address_is_still_served(self):
        result, outcome = self._lookup(OWNER, strict=True)
        self.assertEqual((outcome, result["latitude"]), ("exact_hit", PIN[0]))

    def test_similarity_match_is_not_saved_as_a_spelling(self):
        near = OWNER.replace("Road,", "Road, Near Park,")
        saved = list(self.col.docs["owner"]["address_normalized_variants"])
        for _ in range(2):
            self.assertEqual(self._lookup(near)[1], "fuzzy_hit")
        self.assertEqual(self.col.docs["owner"]["address_normalized_variants"], saved)

    def test_later_save_does_not_rewrite_a_verified_entrys_details(self):
        geocache.save_to_cache(OWNER, {"latitude": 12.93, "longitude": 77.58, "pincode": "560070",
                                       "formatted_address": "Somewhere else"},
                               lookup_address=OWNER, source="exec_corrected")
        owner = self.col.docs["owner"]
        self.assertEqual((owner["latitude"], owner["longitude"]), PIN)
        self.assertEqual(owner["pincode"], "560041")
        self.assertEqual(owner["formatted_address"], "10th Main Rd & 34th A Cross Rd, 4th Block")

    def test_correcting_a_wrongly_served_parcel_leaves_the_owner_alone(self):
        for source in ("cache_exact", "cache_fuzzy"):
            with self.subTest(source=source):
                self.col.docs = {"owner": self.col.docs["owner"]}
                routing = {"drsId": "D1", "geocode_cache_id": "owner", "geocode_source": source}
                before = list(self.col.docs["owner"]["address_normalized_variants"])
                with patch.object(cache_verify, "is_admin", return_value=True), \
                        patch.object(cache_verify, "_routing", return_value=routing), \
                        patch.object(cache_verify, "_consignment",
                                     return_value={"receiver": {"address": STOP_9}}), \
                        patch.object(cache_verify, "set_routing_cache_metadata"), \
                        patch.object(cache_verify.drs_memo, "load_entries", return_value={}):
                    result = cache_verify.correct("C9", 12.9300, 77.5900, "admin")

                owner = self.col.docs["owner"]
                self.assertNotEqual(result["id"], "owner")
                self.assertEqual((owner["latitude"], owner["longitude"]), PIN)
                # Cleaning saved spellings is a person's decision, not a side effect.
                self.assertEqual(owner["address_normalized_variants"], before)
                own = self.col.docs[result["id"]]
                self.assertEqual((own["latitude"], own["longitude"]), (12.9300, 77.5900))
                served, outcome = self._lookup(STOP_9, strict=True)
                self.assertEqual((outcome, served["latitude"]), ("exact_hit", 12.9300))


if __name__ == "__main__":
    unittest.main()
