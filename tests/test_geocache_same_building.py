"""T3 (B12): a new spelling of a known building joins that building's entry.

Labels that start with a department name ("INWARD DEPT, Ujjivan ...") matched
no entry by text, variant, memo group or place id, so Ujjivan ended up with
five entries (prod, 8 Dec 2026).
"""

import tests  # noqa: F401 - installs environment and offline service stubs
import unittest
from unittest.mock import patch

from app.db import geocache
from app.services.address import address_match_names
from tests.test_geocache_groups import FakeBatch, FakeCollection

OPERATIONS = ("OPERATIONS DEPARTMENT, UJJIVAN SMALL FINANCE BANK, BMTC Building, Koramangala 6th Block, "
              "80 Feet Road, Bengaluru, Karnataka 560095, India")
INWARD = ("INWARD DEPT, Ujjivan Small Finance Bank, BMTC Building, Koramangala - 6th Block, No.36, "
          "80 Feet Road, Bengaluru, Karnataka 560095, India")
GOLD_LOAN = ("Gold Loan (File), UJJIVAN SMALL FINANCE BANK, BMTC Building, Koramangala 6th Block, "
             "No 36, 80 Feet Road, Bengaluru, Karnataka 560095, India")
PIN = (12.9411391, 77.6229000)
TEN_M_NORTH = 0.00009      # ~10 m of latitude
FOUR_HUNDRED_M_NORTH = 0.0036


class SameBuildingTests(unittest.TestCase):
    def setUp(self):
        self.col = FakeCollection()
        client = type("C", (), {"batch": staticmethod(FakeBatch)})
        for p in (
            patch.object(geocache, "_collection", lambda: self.col),
            patch.object(geocache, "get_fs_client", lambda: client),
        ):
            p.start()
            self.addCleanup(p.stop)
        geocache.invalidate_snapshot()
        self.addCleanup(geocache.invalidate_snapshot)

    def _verified(self, doc_id, address, latitude=PIN[0], longitude=PIN[1], **extra):
        self.col.docs[doc_id] = {
            "address_raw": address, "address_normalized": geocache.normalize_address(address),
            "address_normalized_variants": [geocache.normalize_address(address)],
            "latitude": latitude, "longitude": longitude, "verified": True, "source": "verified",
            "place_id": f"PLACE-{doc_id}", "label_pincodes": ["560095"], **extra,
        }

    def _save(self, address, d_lat=TEN_M_NORTH, names=None, place_id="PLACE-NEW"):
        result = {"latitude": PIN[0] + d_lat, "longitude": PIN[1], "place_id": place_id,
                  "types": ["establishment"], "pincode": "560095"}
        return geocache.save_to_cache(
            address, result, lookup_address=address,
            match_names=address_match_names(None, address) if names is None else names,
        )

    def test_protect_explicit_entrances_units_and_plots_across_matching_paths(self):
        for old, new in (("Gate 1", "Gate 2"), ("Unit 17A", "Unit 17B"), ("Plot 18/2A", "Plot 18/2B")):
            with self.subTest(old=old):
                self.col.docs.clear()
                geocache.invalidate_snapshot()
                left, right = ("Shahi Exports Pvt Ltd, " + part + ", Main Road Bengaluru 560095" for part in (old, new))
                self._verified("original", left)
                normalized = geocache.normalize_address(right)
                self.assertIsNone(geocache._fuzzy_lookup(normalized))
                self.assertIsNone(geocache._name_lookup(["Shahi Exports"], "560095", normalized=normalized))
                self.assertNotEqual(self._save(right, place_id="PLACE-original"), "original")
                self.assertIsNone(geocache._same_building_nearby(["Shahi Exports"], None,
                    {"latitude": PIN[0], "longitude": PIN[1]}, "560095", normalized))
                self.assertNotIn(normalized, self.col.docs["original"]["address_normalized_variants"])

    def test_ambiguous_spelling_and_place_id_do_not_pick_an_arbitrary_keeper(self):
        label = "Shahi Exports Pvt Ltd, Unit 17A, Sarjapur Road, Bengaluru 560095"
        alias = geocache.normalize_address(label.replace("Road", "Main Road"))
        for key in ("a", "b"):
            self._verified(key, label, address_normalized_variants=[alias], place_id="shared")
        self.assertIsNone(geocache._exact_lookup(alias))
        self.assertIsNone(geocache._fuzzy_lookup(alias))
        self.assertIsNone(geocache.find_cache_entry_by_place_id_near("shared", {
            "latitude": PIN[0], "longitude": PIN[1], "types": ["establishment"],
        }, normalized=alias))

    def test_fuzzy_hit_with_conflicting_postcode_does_not_learn_spelling(self):
        label = "Shahi Exports Pvt Ltd, Unit 17A, Sarjapur Road, Bengaluru 560095"
        self._verified("a", label)
        incoming = label.replace("Road", "Main Road").replace("560095", "560102")
        result, outcome = geocache.get_cached_geocode_with_outcome(incoming)
        self.assertEqual((result, outcome), (None, "recheck"))
        self.assertNotIn("hit_count", self.col.docs["a"])
        self.assertNotIn(geocache.normalize_address(incoming), self.col.docs["a"]["address_normalized_variants"])

    def test_manual_correction_does_not_auto_link_to_a_nearby_verified_owner(self):
        label = "Shahi Exports Pvt Ltd, Unit 17A, Sarjapur Road, Bengaluru 560095"
        self._verified("a", label)
        result = {"latitude": PIN[0], "longitude": PIN[1], "pincode": "560095"}
        created = geocache.save_to_cache(label.replace("Road", "Main Road"), result, source="verified")
        self.assertNotEqual(created, "a")
        self.assertEqual(len(self.col.docs), 2)

    def test_business_unit_and_postcode_reuse_only_one_verified_owner(self):
        left = "Shahi Exports Private Limited, Unit 17A, Sarjapur Road Bengaluru 560095"
        right = "Mr. Richard, Shahi Export Pvt Ltd, Unit 17-A, Sarjapur Road Bengaluru 560095"
        self._verified("original", left)
        self.assertEqual(self._save(right, names=[]), "original")
        self.assertEqual(len(self.col.docs), 1)
        self.assertIn(geocache.normalize_address(right), self.col.docs["original"]["address_normalized_variants"])
        self._verified("other", left)
        geocache.invalidate_snapshot()
        self.assertNotIn(self._save(left.replace("Private Limited", "Ltd"), names=[]), ("original", "other"))

    def test_department_spelling_joins_the_verified_entry_10_m_away(self):
        self._verified("ops", OPERATIONS)
        got = self._save(INWARD)
        self.assertEqual(got, "ops")
        self.assertEqual(list(self.col.docs), ["ops"])
        doc = self.col.docs["ops"]
        self.assertIn(geocache.normalize_address(INWARD), doc["address_normalized_variants"])
        self.assertEqual((doc["latitude"], doc["longitude"]), PIN)      # pin unchanged
        self.assertEqual(doc["place_id"], "PLACE-ops")                  # details unchanged

    def test_gold_loan_desk_also_joins(self):
        self._verified("ops", OPERATIONS)
        self.assertEqual(self._save(GOLD_LOAN), "ops")

    def test_same_name_400_m_away_creates_a_new_entry(self):
        self._verified("ops", OPERATIONS)
        got = self._save(INWARD, d_lat=FOUR_HUNDRED_M_NORTH)
        self.assertNotEqual(got, "ops")
        self.assertEqual(len(self.col.docs), 2)

    def test_a_one_word_name_never_attaches(self):
        self._verified("ops", OPERATIONS)
        label = "Ujjivan, 80 Feet Road, Koramangala, Bengaluru 560095"
        self.assertNotEqual(self._save(label, names=["Ujjivan"]), "ops")
        self.assertEqual(len(self.col.docs), 2)

    def test_unverified_entries_are_not_joined(self):
        self._verified("ops", OPERATIONS, verified=False)
        self.assertNotEqual(self._save(INWARD), "ops")

    def test_owners_court_east_does_not_join_west(self):
        west = "Owners Court West, 5th Cross, Kammanahalli, Bengaluru 560084"
        east = "Owners Court East, 5th Cross, Kammanahalli, Bengaluru 560084"
        self._verified("west", west, label_pincodes=["560084"])
        self.assertNotEqual(self._save(east), "west")
        self.assertEqual(len(self.col.docs), 2)

    def test_pincode_disagreement_does_not_join(self):
        self._verified("ops", OPERATIONS)
        other_pin = INWARD.replace("560095", "560034")
        self.assertNotEqual(self._save(other_pin), "ops")

    def test_different_businesses_in_one_building_stay_apart(self):
        kotak = "Kotak Mahindra Bank, Bren Mercury, Kaikondrahalli, Sarjapur Road, Bengaluru 560035"
        sakra = "Sakra Clinic, Bren Mercury, Kaikondrahalli, Sarjapur Road, Bengaluru 560035"
        au_bank = "AU Small Finance Bank, Bren Mercury, Kaikondrahalli, Sarjapur Road, Bengaluru 560035"
        self._verified("kotak", kotak, label_pincodes=["560035"])
        self.assertNotEqual(self._save(sakra, place_id="PLACE-SAKRA"), "kotak")
        self.assertNotEqual(self._save(au_bank, place_id="PLACE-AU"), "kotak")   # "finance" is a unit word, AU is not
        self.assertEqual(len(self.col.docs), 3)

    def test_two_qualifying_entries_create_a_new_one(self):
        self._verified("ops", OPERATIONS)
        self._verified("ops2", OPERATIONS.replace("OPERATIONS DEPARTMENT", "Accounts Dept"))
        got = self._save(INWARD)
        self.assertNotIn(got, ("ops", "ops2"))
        self.assertEqual(len(self.col.docs), 3)


if __name__ == "__main__":
    unittest.main()
