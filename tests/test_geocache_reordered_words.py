"""A label that only reorders the words of a verified spelling is a cache hit.

DHRD10281 (23 Dec 2026): nine Shahi Exports parcels missed a verified entry and
took Google's pin ~128 m away. Their words matched stored variants in another
order, which neither the exact lookup nor the fuzzy lookup (scored on
`address_normalized` only) could see.
"""

import tests  # noqa: F401 - installs environment and offline service stubs
import unittest
from unittest.mock import patch

from app.db import geocache
from tests.test_geocache_groups import FakeCollection

PIN = (12.9191324, 77.6705507)
CANONICAL = "Shahi Exports Pvt Ltd (AKR), Bellandur HDFC Bank ATM, Bengaluru, Karnataka 560103, India"
VARIANT = "Shahi Exports Pvt Ltd, Ambalipura, Bellandur Gate, Sarjapur Road, Bengaluru, Karnataka 560102, India"
LABEL = "Shahi Exports Pvt. Ltd., Ambalipura, Sarjapur Road, Bellandur Gate, Bangalore, Karnataka 560102, India"


class ReorderedWordsTests(unittest.TestCase):
    def setUp(self):
        self.col = FakeCollection()
        p = patch.object(geocache, "_collection", lambda: self.col)
        p.start()
        self.addCleanup(p.stop)
        geocache.invalidate_snapshot()
        self.addCleanup(geocache.invalidate_snapshot)

    def _entry(self, doc_id, canonical, *variants, verified=True):
        self.col.docs[doc_id] = {
            "address_raw": canonical,
            "address_normalized": geocache.normalize_address(canonical),
            "address_normalized_variants": [geocache.normalize_address(a) for a in (canonical, *variants)],
            "latitude": PIN[0], "longitude": PIN[1], "verified": verified,
            "label_pincodes": ["560102", "560103"],
        }

    def _lookup(self, address):
        return geocache.get_cached_geocode_with_outcome(address, lookup_address=address, include_cache_id=True)

    def test_reordered_variant_serves_the_verified_pin_without_saving_the_spelling(self):
        self._entry("gate", CANONICAL, VARIANT)

        result, outcome, cache_id = self._lookup(LABEL)

        self.assertEqual((outcome, cache_id), ("fuzzy_hit", "gate"))
        self.assertEqual((result["latitude"], result["longitude"]), PIN)
        self.assertTrue(result["pincode_match"])
        self.assertNotIn(geocache.normalize_address(LABEL), self.col.docs["gate"]["address_normalized_variants"])

    def test_unverified_entry_is_not_served(self):
        self._entry("guess", CANONICAL, VARIANT, verified=False)

        self.assertEqual(self._lookup(LABEL), (None, "miss"))

    def test_two_verified_owners_is_ambiguous(self):
        self._entry("gate", CANONICAL, VARIANT)
        self._entry("other", CANONICAL.replace("HDFC", "Axis"), VARIANT)

        self.assertEqual(self._lookup(LABEL), (None, "miss"))

    def test_ambiguous_reorder_cannot_be_learned_by_fuzzy_or_name_fallback(self):
        # The canonical-only fuzzy scan can see just one of the two owners.
        other = VARIANT.replace("Ambalipura, Bellandur Gate", "Bellandur Gate, Ambalipura")
        self._entry("gate", VARIANT)
        self._entry("other", CANONICAL, other)
        self.col.docs["other"]["latitude"] += 0.008
        with patch.object(geocache, "_name_lookup") as by_name:
            for _ in range(2):
                self.assertEqual(geocache.get_cached_geocode_with_outcome(
                    LABEL, lookup_address=LABEL, include_cache_id=True,
                    name_match=True, match_names=["Shahi Exports"],
                ), (None, "miss"))
            by_name.assert_not_called()
        for doc in self.col.docs.values():
            self.assertNotIn(geocache.normalize_address(LABEL), doc["address_normalized_variants"])
            self.assertNotIn("hit_count", doc)

    def test_a_missing_or_extra_word_is_not_a_reorder(self):
        self._entry("gate", CANONICAL, VARIANT)

        for label in (LABEL.replace("Bellandur Gate, ", ""), LABEL.replace("Ambalipura", "Ambalipura Village")):
            with self.subTest(label=label):
                self.assertIsNone(geocache._reordered_lookup(geocache.normalize_address(label)))

    def test_numbers_and_block_letters_stay_with_their_word(self):
        for stored, swapped in (
            ("Sai Residency, 2nd Cross, 6th Main", "Sai Residency, 6th Cross, 2nd Main"),
            ("Sai Residency, Road 2 Cross, Road 6 Main", "Sai Residency, Road 6 Cross, Road 2 Main"),
            ("Sai Residency, Sector 2, Block 5", "Sai Residency, Sector 5, Block 2"),
            ("Sai Residency, C Block, Tower A, Palm Road", "Sai Residency, A Block, Tower C, Palm Road"),
        ):
            with self.subTest(stored=stored):
                self.assertNotEqual(
                    geocache._word_order_key(geocache.normalize_address(stored)),
                    geocache._word_order_key(geocache.normalize_address(swapped)),
                )

    def test_moving_a_numbered_part_still_matches(self):
        self.assertEqual(
            geocache._word_order_key(geocache.normalize_address("Sai Residency, 2nd Cross, 6th Main, HSR Layout")),
            geocache._word_order_key(geocache.normalize_address("Sai Residency, HSR Layout, 6th Main, 2nd Cross")),
        )


if __name__ == "__main__":
    unittest.main()
