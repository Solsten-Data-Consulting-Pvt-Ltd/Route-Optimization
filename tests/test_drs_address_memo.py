"""Tests for the DRS address memo (same-place pin reuse within one DRS).

Uses real parcels from a Kodathi DRS (22-09-2026):
  * Likhitha C  - 2 parcels, identical printed labels, phone 8792767027
  * Kummary Srinivasulu - 3 parcels: handwritten, printed, printed with a
    "JetMax || Kidscare || Pulsecare || Spectra" brand line

No Google, BigQuery or Firestore access: Firestore is replaced by an
in-memory fake that understands set(merge=True) and ArrayUnion.
"""

import copy
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("GOOGLE_MAPS_API_KEY", "test-key")
os.environ.setdefault("BQ_PROJECT", "test-project")
os.environ.setdefault("BQ_DATASET", "test_dataset")
os.environ.setdefault("BQ_TABLE", "test_table")
os.environ.setdefault("BQ_STRUCTURED_TABLE", "test_structured_table")
os.environ.setdefault("FIRESTORE_PROJECT", "test-project")

from google.cloud import firestore
from google.cloud.firestore_v1.transforms import ArrayUnion

from app.db import drs_memo
from app.routers.geocode import geocode_preview
from app.schemas import ConfirmedLocation, GeocodePreviewRequest
from app.services import geocode_codes as codes
from app.services import save as save_mod
from app.services.address_match import (
    consignment_match_info,
    door_numbers,
    drs_match,
    is_precise,
    match_info_from_address,
    match_key,
)

# --- Real label text ---------------------------------------------------------
LIKHITHA_FULL = (
    "PMBJK14211-PRADHANMANTRI BHARTIYA JANAUSHADHI KENDRA(PMBJK14211) "
    "NO 140/1 SHOP NO 1 1ST FLOOR KODATHI GATE KPDATHI VILLAGE MAIN ROAD "
    "BENGALORE PINCODE 8792767027 BANGALORE-560035"
)
LIKHITHA_OCR = "Kodathi Village Main Road, Kodathi Gate, Bangalore, Karnataka 560035, India"
KUMMARY_HAND = ("#31, 2nd Flore Doctor Narayanaswamy layout, Opp Ayyappa Swamy Temple, "
                "Kodathi village, Sarjapura road, Banglore - 560035")
KUMMARY_PRINT = ("#31,2nd Flore Doctor Narayanaswamy Layout,Opp Ayyappa Swamy Temple,"
                 "Kodathi Village,Sarjapura Road,Banglore Banglore - 560035")
KUMMARY_BRAND = "JetMax || Kidscare || Pulsecare || Spectra " + KUMMARY_PRINT
KUMMARY_OCR = "No 31, Doctor Narayanaswamy Layout, Kodathi, Bengaluru, Karnataka 560035, India"

COMP = {"city": "Bengaluru", "locality": "Kodathi", "postal_code": "560035",
        "premise": "", "sub_premise": ""}


def receiver(full, ocr, phone=None, name="X"):
    return {"name": name, "address": ocr, "fullAddress": full,
            "phone": phone, "addressComponent": dict(COMP)}


LIKHITHA_1 = receiver(LIKHITHA_FULL, LIKHITHA_OCR, "8792767027", "LIKHITHA C")
LIKHITHA_2 = receiver(LIKHITHA_FULL, LIKHITHA_OCR, "8792767027", "LIKHITHA C")
KUMMARY_1 = receiver(KUMMARY_HAND, KUMMARY_OCR, "8088697830", "Kummary Srinivasulu")
KUMMARY_2 = receiver(KUMMARY_PRINT, KUMMARY_OCR, "8088697830", "Kummary Srinivasulu")
KUMMARY_3 = receiver(KUMMARY_BRAND, KUMMARY_OCR, None, "Kummary Srinivasulu")

info = consignment_match_info


# --- Pure matching ------------------------------------------------------------
class MatchKeyTests(unittest.TestCase):
    def test_spellings_punctuation_phone_and_pincode_are_normalised(self):
        self.assertEqual(match_key(KUMMARY_HAND), match_key(KUMMARY_PRINT))
        key = match_key(LIKHITHA_FULL)
        self.assertNotIn("8792767027", key)
        self.assertNotIn("560035", key)
        self.assertIn("140/1", key)
        self.assertIn("bengaluru", key)

    def test_door_numbers_ignore_ordinals(self):
        self.assertEqual(door_numbers(match_key(KUMMARY_HAND)), {"31"})
        self.assertEqual(door_numbers(match_key(LIKHITHA_FULL)), {"140/1", "1"})

    def test_ocr_road_level_address_is_not_precise(self):
        self.assertFalse(is_precise(match_key(LIKHITHA_OCR), ["kodathi"]))
        self.assertTrue(is_precise(match_key(LIKHITHA_FULL), ["kodathi"]))


class ConsignmentMatchInfoTests(unittest.TestCase):
    def test_matches_on_cleaned_address_and_reads_receiver_phone(self):
        i = info(LIKHITHA_1)
        self.assertEqual(i["match_address"], LIKHITHA_OCR)
        self.assertEqual(i["phones"], ["8792767027"])
        self.assertEqual(i["pincode"], "560035")

    def test_phone_only_from_receiver_phone_never_from_text(self):
        r = dict(LIKHITHA_1, phone=None)
        self.assertEqual(info(r)["phones"], [])   # 8792767027 is in the text, ignored

    def test_phone_as_list_and_with_country_code(self):
        r = dict(LIKHITHA_1, phone=["+91 87927 67027", "junk"])
        self.assertEqual(info(r)["phones"], ["8792767027"])

    def test_falls_back_to_full_address_when_no_cleaned_address(self):
        r = dict(LIKHITHA_1, address="")
        self.assertEqual(info(r)["match_address"], LIKHITHA_FULL)

    def test_premise_numbers_count_as_door_numbers(self):
        r = receiver(LIKHITHA_OCR, LIKHITHA_OCR)
        r["addressComponent"]["premise"] = "140/1"
        self.assertEqual(door_numbers(info(r)["match_key"]), {"140/1"})


class DrsMatchTests(unittest.TestCase):
    def assertMatch(self, a, b, reason=None):
        got = drs_match(info(a), info(b))
        self.assertIsNotNone(got)
        if reason:
            self.assertEqual(got, reason)

    def assertNoMatch(self, a, b):
        self.assertIsNone(drs_match(info(a), info(b)))

    def test_likhitha_two_labels(self):
        self.assertMatch(LIKHITHA_1, LIKHITHA_2, "phone")

    def test_likhitha_ocr_only_vs_full_label_matches_on_phone(self):
        ocr_only = receiver("", LIKHITHA_OCR, "8792767027")
        self.assertMatch(ocr_only, LIKHITHA_1, "phone")

    def test_kummary_all_three(self):
        self.assertMatch(KUMMARY_1, KUMMARY_2)
        self.assertMatch(KUMMARY_1, KUMMARY_3, "exact")   # no phone on #3
        self.assertMatch(KUMMARY_2, KUMMARY_3, "exact")

    def test_likhitha_vs_kummary(self):
        self.assertNoMatch(LIKHITHA_1, KUMMARY_1)

    def test_same_road_level_ocr_text_different_person(self):
        a = receiver("", LIKHITHA_OCR, "8792767027")
        b = receiver("", LIKHITHA_OCR, "9845012345")
        self.assertNoMatch(a, b)

    def test_road_level_without_phone(self):
        self.assertNoMatch(receiver("", LIKHITHA_OCR), receiver("", LIKHITHA_OCR))

    def test_different_house_same_layout(self):
        decoy = receiver("", KUMMARY_OCR.replace("31", "32"))
        self.assertNoMatch(KUMMARY_3, decoy)

    def test_house_number_vs_no_house_number(self):
        decoy = receiver("", "Kodathi Village, Sarjapura Road, Bangalore 560035")
        self.assertNoMatch(KUMMARY_3, decoy)

    def test_different_pincode_blocks_even_same_phone(self):
        other = receiver(LIKHITHA_FULL.replace("560035", "560037"), LIKHITHA_OCR, "8792767027")
        other["addressComponent"]["postal_code"] = "560037"
        self.assertNoMatch(LIKHITHA_1, other)

    # --- Shahi Exports / AKR, Ambalipura DRS (dev, 2026-10-01) ---------------
    # Matching is building-level: unit / floor details are NOT compared, so the
    # same building written many ways is one place.
    SHAHI_A = ("Shahi Exports Pvt. Ltd., Ambalipura, Sarjapur Road, Bellandur Gate, "
               "Bangalore, Karnataka 560102, India")
    SHAHI_B = ("SHAHI EXPORT [P] LTD., AMBAIPURA, SARJAPUR MAIN ROAD, BELLANDUR GATE, "
               "BANGALORE, Karnataka 560102, India")

    def test_company_spelling_variants_are_same_building(self):
        self.assertMatch(receiver("", self.SHAHI_A, "9025509592"),
                         receiver("", self.SHAHI_B, "9901913551"))

    def test_unit_inside_full_address_is_ignored(self):
        a = receiver("Unit 17, 18/2A, " + self.SHAHI_A, self.SHAHI_A, None)
        b = receiver("Unit 18, 5, " + self.SHAHI_A, self.SHAHI_A, None)
        self.assertMatch(a, b, "exact")

    def test_spaced_slash_and_missing_door_number_still_match(self):
        a = receiver("", "Shahi Exports Pvt Ltd, AKR 18 / 2A, Ambalipura, Sarjapur Main Road, "
                         "Bellandur Gate, Bengaluru, Karnataka 560102, India", None)
        self.assertMatch(a, receiver("", self.SHAHI_A, None))

    def test_ocr_spelling_variants_normalise(self):
        self.assertEqual(match_key("Ambaipura Belandur Benglore"),
                         match_key("Ambalipura Bellandur Bengaluru"))

    def test_door_suffix_loose_key_leaves_ordinals_alone(self):
        from app.services.address_match import loose_key
        self.assertEqual(loose_key("17a 18/2a 2nd 140/1"), "17 18/2 2nd 140/1")

    def test_same_phone_different_door_numbers(self):
        shop = receiver("", "No 140/1, Kodathi Village Main Road, Kodathi Gate, Bangalore "
                            "560035", "8792767027")
        home = receiver("", "No 12, 3rd Cross, Kodathi Village, Bangalore 560035", "8792767027")
        self.assertNoMatch(shop, home)

    def test_same_phone_unrelated_address_same_pincode_does_not_merge(self):
        a = receiver("", "Kodathi Village Main Road, Kodathi Gate, Bangalore 560035", "8792767027")
        b = receiver("", "Prestige Tech Park, Outer Ring Road, Marathahalli, Bangalore 560035",
                     "8792767027")
        self.assertNoMatch(a, b)


# --- In-memory Firestore for the memo ----------------------------------------
def _resolve(value, existing):
    if isinstance(value, ArrayUnion):
        out = list(existing or [])
        out += [v for v in value.values if v not in out]
        return out
    if value is firestore.SERVER_TIMESTAMP:
        return "ts"
    return value


def _merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        elif isinstance(v, dict):
            dst[k] = {}
            _merge(dst[k], v)
        else:
            dst[k] = _resolve(v, dst.get(k))


class FakeMemoStore:
    def __init__(self):
        self.docs = {}
        self.reads = 0

    def doc(self, drs_id):
        store = self

        class _Ref:
            def get(self_inner):
                store.reads += 1
                data = store.docs.get(drs_id)
                return SimpleNamespace(exists=data is not None,
                                       to_dict=lambda: copy.deepcopy(data))

            def set(self_inner, payload, merge=False):
                assert merge
                _merge(store.docs.setdefault(drs_id, {}), payload)

        return _Ref()


PLACES = {
    LIKHITHA_OCR: {"latitude": 12.8801, "longitude": 77.7302, "pincode": "560035",
                   "locality": "Kodathi", "formatted_address": "Kodathi Gate", "types": []},
    KUMMARY_OCR: {"latitude": 12.8902, "longitude": 77.7105, "pincode": "560035",
                  "locality": "Kodathi", "formatted_address": "Narayanaswamy Layout", "types": []},
}


def fake_places(address):
    for key, value in PLACES.items():
        if key in address:
            return dict(value), None, None
    return None, "not found", "ZERO"


class _Doc:
    def __init__(self, cid, recv, drs="DRS-KODATHI"):
        self.id = cid
        self._data = {"consignmentId": cid, "drsNo": "D1", "drsId": drs,
                      "driverNumericId": 7, "receiver": recv}

    def to_dict(self):
        return self._data


class GeocodeOrderTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeMemoStore()
        self.patches = [
            patch.object(drs_memo, "_doc", side_effect=self.store.doc),
            patch.object(save_mod, "save_to_cache"),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def _geocode(self, recv, cid, cache=(None, "miss"), drs="DRS-KODATHI"):
        with patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=cache), \
             patch.object(save_mod, "places_search_address", side_effect=fake_places) as places:
            out = save_mod._geocode(
                f"{recv['name']}, {recv['address']}", lookup_address=recv["address"],
                drs_id=drs, match_info=info(recv), consignment_id=cid)
        return out, places.call_count

    def test_second_parcel_reuses_first_without_places(self):
        (r1, *_), calls1 = self._geocode(LIKHITHA_1, "C1")
        (r2, _, _, outcome, _cls), calls2 = self._geocode(LIKHITHA_2, "C2")
        self.assertEqual((calls1, calls2), (1, 0))
        self.assertEqual(outcome, "drs_hit")
        self.assertEqual((r2["latitude"], r2["longitude"]), (r1["latitude"], r1["longitude"]))
        entry = next(iter(self.store.docs["DRS-KODATHI"]["entries"].values()))
        self.assertEqual(entry["consignment_ids"], ["C1", "C2"])

    def test_stale_outside_correction_is_replaced_by_local_result(self):
        self._geocode(LIKHITHA_1, "C1")
        entry = next(iter(self.store.docs["DRS-KODATHI"]["entries"].values()))
        entry.update(latitude=28.7168636, longitude=77.4654693, source=drs_memo.SOURCE_EXEC_CORRECTED)
        (fresh, *_), calls = self._geocode(LIKHITHA_1, "C1")
        (reused, *_), repeats = self._geocode(LIKHITHA_2, "C2")
        self.assertEqual((calls, repeats), (1, 0))
        self.assertEqual((fresh["latitude"], reused["latitude"]), (12.8801, 12.8801))

    def test_scan_reuses_saved_correction_on_verified_miss(self):
        drs_memo.remember("D1", info(LIKHITHA_1), PLACES[LIKHITHA_OCR],
                          drs_memo.SOURCE_EXEC_CORRECTED, consignment_id="C1")
        before = copy.deepcopy(self.store.docs)
        request = GeocodePreviewRequest(
            drsId="D1", receiverAddress=LIKHITHA_OCR, addressComponents=COMP,
            receiverPhone=LIKHITHA_2["phone"],
        )
        with patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=(None, "miss")) as cache, \
             patch.object(save_mod, "places_search_address") as places:
            result = geocode_preview(request)
        self.assertEqual(result["source"], "memo_corrected")
        self.assertEqual(result["latitude"], PLACES[LIKHITHA_OCR]["latitude"])
        cache.assert_called_once()
        places.assert_not_called()
        save_mod.save_to_cache.assert_not_called()
        self.assertEqual(self.store.docs, before)

    def test_scan_reuses_same_drs_only_and_does_not_save_unaccepted_pins(self):
        self._geocode(KUMMARY_1, "C1", drs="D1")
        save_mod.save_to_cache.reset_mock()
        before = copy.deepcopy(self.store.docs)
        with patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=(None, "miss")), \
             patch.object(save_mod, "places_search_address", side_effect=fake_places) as places:
            same = save_mod.preview_geocode("X", KUMMARY_OCR, drs_id="D1")
            places.assert_not_called()
            other = save_mod.preview_geocode("X", KUMMARY_OCR, drs_id="D2")
        self.assertEqual((same["source"], other["source"]), ("memo", "places"))
        places.assert_called_once_with(KUMMARY_OCR)
        save_mod.save_to_cache.assert_not_called()
        self.assertEqual(self.store.docs, before)

    def test_verified_cache_preview_does_not_create_memo_entry(self):
        with patch.object(save_mod, "get_cached_geocode_with_outcome",
                          return_value=(dict(PLACES[KUMMARY_OCR]), "exact_hit")):
            result = save_mod.preview_geocode("X", KUMMARY_OCR, drs_id="D1")
        self.assertEqual(result["source"], "cache_exact")
        self.assertEqual(self.store.docs, {})

    # --- a reused pin keeps the "Several matches" warning of the first parcel -----
    CANDIDATES = [
        {"latitude": 12.88, "longitude": 77.73, "in_pincode": True, "name": "Phase 1",
         "formatted_address": "Kodathi A", "pincode": "560035", "place_id": "p1"},
        {"latitude": 12.89, "longitude": 77.74, "in_pincode": True, "name": "Phase 2",
         "formatted_address": "Kodathi B", "pincode": "560035", "place_id": "p2"},
    ]

    def _geocode_v2(self, recv, cid, resolution):
        result = dict(PLACES[LIKHITHA_OCR], candidates=[dict(c) for c in self.CANDIDATES])
        classified = (result, None, None, resolution, codes.SOURCE_PLACES)
        with patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=(None, "miss")), \
             patch.object(save_mod, "places_search_classified", return_value=classified) as places:
            out = save_mod._geocode(
                f"{recv['name']}, {recv['address']}", lookup_address=recv["address"],
                drs_id="DRS-KODATHI", match_info=info(recv), consignment_id=cid, use_v2=True)
        return out, places.call_count

    def test_reused_pin_keeps_several_matches_warning(self):
        (_, *_r1), calls1 = self._geocode_v2(LIKHITHA_1, "C1", codes.MULTI_CANDIDATE)
        (r2, _, _, outcome, cls), calls2 = self._geocode_v2(LIKHITHA_2, "C2", codes.MULTI_CANDIDATE)
        self.assertEqual((calls1, calls2, outcome), (1, 0, "drs_hit"))
        self.assertEqual(cls, (codes.MULTI_CANDIDATE, codes.SOURCE_MEMO))
        self.assertEqual([c["place_id"] for c in r2["candidates"]], ["p1", "p2"])

    def test_reused_pin_without_doubt_stays_confident(self):
        self._geocode_v2(LIKHITHA_1, "C1", codes.CONFIDENT)
        (r2, _, _, outcome, cls), _ = self._geocode_v2(LIKHITHA_2, "C2", codes.CONFIDENT)
        self.assertEqual((outcome, cls), ("drs_hit", (codes.CONFIDENT, codes.SOURCE_MEMO)))
        self.assertNotIn("candidates", r2)

    def test_executive_confirmed_pin_clears_the_inherited_warning(self):
        self._geocode_v2(LIKHITHA_1, "C1", codes.MULTI_CANDIDATE)
        drs_memo.remember("DRS-KODATHI", info(LIKHITHA_1), {"latitude": 12.9, "longitude": 77.7},
                          drs_memo.SOURCE_EXEC_CORRECTED, consignment_id="C1")
        (r2, _, _, outcome, cls), _ = self._geocode_v2(LIKHITHA_2, "C2", codes.MULTI_CANDIDATE)
        self.assertEqual((outcome, r2["latitude"], cls[0]), ("drs_hit", 12.9, codes.KNOWN_GOOD))

    def test_verified_cache_beats_memo_api_pin(self):
        self._geocode(LIKHITHA_1, "C1")
        verified = {"latitude": 13.0, "longitude": 77.6, "types": []}
        (r, _, _, outcome, _cls), calls = self._geocode(LIKHITHA_2, "C2", cache=(verified, "exact_hit"))
        self.assertEqual((outcome, calls, r["latitude"]), ("exact_hit", 0, 13.0))

    def test_verified_cache_replaces_earlier_executive_memo(self):
        drs_memo.remember("DRS-KODATHI", info(LIKHITHA_1), {"latitude": 12.9, "longitude": 77.7},
                          drs_memo.SOURCE_EXEC_CORRECTED, consignment_id="C1")
        verified = {"latitude": 13.0, "longitude": 77.6, "types": []}
        (r, _, _, outcome, _cls), _ = self._geocode(LIKHITHA_2, "C2", cache=(verified, "exact_hit"))
        self.assertEqual((outcome, r["latitude"]), ("exact_hit", 13.0))
        entry = next(iter(self.store.docs["DRS-KODATHI"]["entries"].values()))
        self.assertEqual((entry["latitude"], entry["source"]), (13.0, "global_cache"))

    def test_api_pin_never_overwrites_executive_correction(self):
        i = info(LIKHITHA_1)
        drs_memo.remember("DRS-KODATHI", i, {"latitude": 12.9, "longitude": 77.7},
                          drs_memo.SOURCE_EXEC_CORRECTED)
        drs_memo.remember("DRS-KODATHI", i, {"latitude": 13.0, "longitude": 77.6},
                          drs_memo.SOURCE_API, consignment_id="C9")
        entry = self.store.docs["DRS-KODATHI"]["entries"][i["entry_id"]]
        self.assertEqual((entry["latitude"], entry["source"]), (12.9, "exec_corrected"))
        self.assertEqual(entry["consignment_ids"], ["C9"])

    def test_memo_is_per_drs(self):
        self._geocode(LIKHITHA_1, "C1", drs="DRS-A")
        _, calls = self._geocode(LIKHITHA_2, "C2", drs="DRS-B")
        self.assertEqual(calls, 1)

    def test_no_drs_behaves_as_before(self):
        with patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=(None, "miss")), \
             patch.object(save_mod, "places_search_address", side_effect=fake_places) as places:
            out = save_mod._geocode(LIKHITHA_OCR, lookup_address=LIKHITHA_OCR)
        self.assertEqual((out[3], places.call_count, self.store.reads), ("miss", 1, 0))

    def test_memo_failure_falls_back_to_places(self):
        with patch.object(drs_memo, "load_entries", side_effect=RuntimeError("down")), \
             patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=(None, "miss")), \
             patch.object(save_mod, "places_search_address", side_effect=fake_places) as places:
            out = save_mod._geocode(LIKHITHA_OCR, lookup_address=LIKHITHA_OCR,
                                    drs_id="D", match_info=info(LIKHITHA_1))
        self.assertEqual((out[0]["latitude"], places.call_count), (12.8801, 1))

    def test_new_spelling_gets_grouped_cache_entry(self):
        variant = dict(KUMMARY_3, address="Opp Ayyappa Swamy Temple, " + KUMMARY_OCR)
        self._geocode(KUMMARY_1, "C1")
        save_mod.save_to_cache.reset_mock()
        self._geocode(variant, "C2")
        kwargs = save_mod.save_to_cache.call_args.kwargs
        self.assertEqual(kwargs["source"], "drs_memo")
        self.assertTrue(kwargs["drs_memo_group"].startswith("DRS-KODATHI:"))

    # --- verified-cache hits must not fragment the DRS memo ------------------
    def test_cache_hit_joins_existing_same_place_memo_entry(self):
        verified = {"latitude": 13.0, "longitude": 77.6, "types": []}
        self._geocode(KUMMARY_1, "C1", cache=(verified, "exact_hit"))
        (_r, _, _, outcome, _cls), calls = self._geocode(
            KUMMARY_3, "C2", cache=(verified, "fuzzy_hit"))
        entries = self.store.docs["DRS-KODATHI"]["entries"]
        self.assertEqual((outcome, calls), ("fuzzy_hit", 0))
        self.assertEqual(len(entries), 1)                       # one place, one entry
        self.assertEqual(next(iter(entries.values()))["consignment_ids"], ["C1", "C2"])

    def test_new_spelling_of_cache_backed_place_adds_no_duplicate_cache_doc(self):
        verified = {"latitude": 13.0, "longitude": 77.6, "types": []}
        self._geocode(KUMMARY_1, "C1", cache=(verified, "exact_hit"))
        save_mod.save_to_cache.reset_mock()
        variant = dict(KUMMARY_3, address="Opp Ayyappa Swamy Temple, " + KUMMARY_OCR)
        (_r, _, _, outcome, _cls), _ = self._geocode(variant, "C2")   # cache miss -> memo
        self.assertEqual(outcome, "drs_hit")
        save_mod.save_to_cache.assert_not_called()


class PipelineScenarioTests(unittest.TestCase):
    """The five real parcels saved in scan order through the full pipeline."""

    def test_five_parcels_two_places_calls(self):
        store = FakeMemoStore()
        docs = [_Doc("L1", LIKHITHA_1), _Doc("K1", KUMMARY_1), _Doc("L2", LIKHITHA_2),
                _Doc("K2", KUMMARY_2), _Doc("K3", KUMMARY_3)]
        with patch.object(drs_memo, "_doc", side_effect=store.doc), \
             patch.object(save_mod, "get_consignments_by_id", return_value=(docs, [])), \
             patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=(None, "miss")), \
             patch.object(save_mod, "places_search_address", side_effect=fake_places) as places, \
             patch.object(save_mod, "save_to_cache"), \
             patch.object(save_mod, "merge_routing_rows") as merge, \
             patch.object(save_mod, "fetch_rows_by_consignment_drs_pairs", return_value=[]), \
             patch.object(save_mod, "deactivate_stale_routing_rows"), \
             patch.object(save_mod, "upsert_consignments_routing"), \
             patch.object(save_mod, "write_drs_cache_metrics"):
            result = save_mod.save_consignments_pipeline([d.id for d in docs])

        self.assertEqual(places.call_count, 2)
        rows = {r["consignmentId"]: r for r in merge.call_args.args[0]}
        pin = lambda c: (rows[c]["latitude"], rows[c]["longitude"])
        self.assertEqual(pin("L1"), pin("L2"))
        self.assertEqual(pin("K1"), pin("K2"))
        self.assertEqual(pin("K1"), pin("K3"))
        self.assertNotEqual(pin("L1"), pin("K1"))
        m = result["cache_metrics"][0]
        self.assertEqual((m["drsHits"], m["misses"], m["apiCalls"]), (3, 2, 2))

    def test_verified_pin_blocks_correction_for_both_siblings(self):
        store = FakeMemoStore()
        docs = [_Doc("L1", LIKHITHA_1), _Doc("L2", LIKHITHA_2)]
        conf = {"L1": ConfirmedLocation(latitude=12.75, longitude=77.5,
                                        corrected=True, overriddenBy="EXEC1")}
        with patch.object(drs_memo, "_doc", side_effect=store.doc), \
             patch.object(save_mod, "get_consignments_by_id", return_value=(docs, [])), \
             patch.object(save_mod, "get_cached_geocode_with_outcome",
                          return_value=({"latitude": 13.0, "longitude": 77.6, "types": []}, "exact_hit")), \
             patch.object(save_mod, "places_search_address", side_effect=fake_places) as places, \
             patch.object(save_mod, "save_to_cache"), \
             patch.object(save_mod, "merge_routing_rows") as merge, \
             patch.object(save_mod, "fetch_rows_by_consignment_drs_pairs", return_value=[]), \
             patch.object(save_mod, "deactivate_stale_routing_rows"), \
             patch.object(save_mod, "upsert_consignments_routing"), \
             patch.object(save_mod, "write_drs_cache_metrics"):
            save_mod.save_consignments_pipeline(["L1", "L2"], confirmed_locations=conf)
        rows = {r["consignmentId"]: r for r in merge.call_args.args[0]}
        self.assertEqual(rows["L1"]["latitude"], 13.0)
        self.assertEqual(rows["L2"]["latitude"], 13.0)
        self.assertFalse(rows["L1"]["locationOverridden"])
        entries = next(iter(store.docs.values()))["entries"]
        self.assertEqual([entry["latitude"] for entry in entries.values()], [13.0])
        self.assertEqual(places.call_count, 0)


    @patch.object(save_mod, "is_admin", lambda actor: actor == "ADMIN1")
    def test_second_admin_correction_of_same_place_replaces_the_first(self):
        # Regression: a dragged pin tied with the existing exec_corrected memo
        # entry and the OLD pin was reused, so the new pin never got saved.
        store = FakeMemoStore()
        merged = []
        for lat, lng in ((12.75, 77.5), (13.1, 77.8)):
            docs = [_Doc("L1", LIKHITHA_1)]
            conf = {"L1": ConfirmedLocation(latitude=lat, longitude=lng,
                                            corrected=True, overriddenBy="ADMIN1", source="admin")}
            with patch.object(drs_memo, "_doc", side_effect=store.doc), \
                 patch.object(save_mod, "get_consignments_by_id", return_value=(docs, [])), \
                 patch.object(save_mod, "get_cached_geocode_with_outcome",
                              return_value=({"latitude": 13.0, "longitude": 77.6, "types": []}, "exact_hit")), \
                 patch.object(save_mod, "places_search_address", side_effect=fake_places), \
                 patch.object(save_mod, "save_to_cache"), \
                 patch.object(save_mod, "merge_routing_rows") as merge, \
                 patch.object(save_mod, "fetch_rows_by_consignment_drs_pairs", return_value=[]), \
                 patch.object(save_mod, "deactivate_stale_routing_rows"), \
                 patch.object(save_mod, "upsert_consignments_routing"), \
                 patch.object(save_mod, "write_drs_cache_metrics"):
                save_mod.save_consignments_pipeline(["L1"], confirmed_locations=conf)
            merged.append({r["consignmentId"]: r for r in merge.call_args.args[0]}["L1"])
        self.assertEqual((merged[0]["latitude"], merged[0]["longitude"]), (12.75, 77.5))
        self.assertEqual((merged[1]["latitude"], merged[1]["longitude"]), (13.1, 77.8))

    def _save_accepted(self, store, cid, recv, lat, lng, source):
        """One save run where the executive accepted a previewed pin."""
        docs = [_Doc(cid, recv)]
        conf = {cid: ConfirmedLocation(latitude=lat, longitude=lng, corrected=False,
                                       source=source, resolution=codes.KNOWN_GOOD)}
        with patch.object(drs_memo, "_doc", side_effect=store.doc), \
             patch.object(save_mod, "get_consignments_by_id", return_value=(docs, [])), \
             patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=(None, "miss")), \
             patch.object(save_mod, "places_search_address", side_effect=fake_places), \
             patch.object(save_mod, "save_to_cache") as cache_save, \
             patch.object(save_mod, "merge_routing_rows") as merge, \
             patch.object(save_mod, "fetch_rows_by_consignment_drs_pairs", return_value=[]), \
             patch.object(save_mod, "deactivate_stale_routing_rows"), \
             patch.object(save_mod, "upsert_consignments_routing"), \
             patch.object(save_mod, "write_drs_cache_metrics"):
            save_mod.save_consignments_pipeline([cid], confirmed_locations=conf)
        row = {r["consignmentId"]: r for r in merge.call_args.args[0]}[cid]
        return (row["latitude"], row["longitude"]), cache_save

    def test_accepted_cache_pin_beats_an_earlier_accepted_google_pin(self):
        # Regression (DHRD10269): the first parcel of a place was a Google pin,
        # accepted. Later parcels accepted the verified cache pin, but the
        # save kept the first (tied) pin, so they all moved off the cache pin.
        store = FakeMemoStore()
        google, cache = (12.9417, 77.6234), (12.9411, 77.6249)
        self._save_accepted(store, "L1", LIKHITHA_1, *google, source=codes.SOURCE_PLACES)
        second, _ = self._save_accepted(store, "L2", LIKHITHA_2, *cache,
                                        source=codes.SOURCE_CACHE_EXACT)
        third, _ = self._save_accepted(store, "L3", LIKHITHA_2, *google,
                                       source=codes.SOURCE_PLACES)
        self.assertEqual(second, cache)
        self.assertEqual(third, cache)

    def test_accepted_cache_pin_does_not_beat_a_correction(self):
        store = FakeMemoStore()
        docs = [_Doc("L1", LIKHITHA_1)]
        conf = {"L1": ConfirmedLocation(latitude=12.75, longitude=77.5, corrected=True,
                                        overriddenBy="EXEC1")}
        with patch.object(drs_memo, "_doc", side_effect=store.doc), \
             patch.object(save_mod, "get_consignments_by_id", return_value=(docs, [])), \
             patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=(None, "miss")), \
             patch.object(save_mod, "places_search_address", side_effect=fake_places), \
             patch.object(save_mod, "save_to_cache"), \
             patch.object(save_mod, "merge_routing_rows"), \
             patch.object(save_mod, "fetch_rows_by_consignment_drs_pairs", return_value=[]), \
             patch.object(save_mod, "deactivate_stale_routing_rows"), \
             patch.object(save_mod, "upsert_consignments_routing"), \
             patch.object(save_mod, "write_drs_cache_metrics"):
            save_mod.save_consignments_pipeline(["L1"], confirmed_locations=conf)
        pin, _ = self._save_accepted(store, "L2", LIKHITHA_2, 12.9411, 77.6249,
                                     source=codes.SOURCE_CACHE_EXACT)
        self.assertEqual(pin, (12.75, 77.5))

    def test_cache_gets_the_plain_accepted_source(self):
        # The memo ranks an accepted cache pin separately, but the global
        # cache keeps its existing "exec_accepted" source.
        store = FakeMemoStore()
        _, cache_save = self._save_accepted(store, "L1", LIKHITHA_1, 12.9411, 77.6249,
                                            source=codes.SOURCE_CACHE_EXACT)
        self.assertTrue(cache_save.called)
        for call in cache_save.call_args_list:
            self.assertEqual(call.kwargs.get("source"), drs_memo.SOURCE_EXEC_ACCEPTED)


class PreviewContextTests(unittest.TestCase):
    def test_consignment_id_supplies_phone_and_drs(self):
        with patch.object(save_mod, "get_consignments_by_id",
                          return_value=([_Doc("L1", LIKHITHA_1)], [])):
            drs, i = save_mod._preview_match_context(LIKHITHA_OCR, None, "L1")
        self.assertEqual((drs, i["phones"]), ("DRS-KODATHI", ["8792767027"]))

    def test_drs_only_uses_scanned_text(self):
        drs, i = save_mod._preview_match_context(KUMMARY_HAND, "D9", None)
        self.assertEqual((drs, i["match_key"]), ("D9", match_info_from_address(KUMMARY_HAND)["match_key"]))

    def test_neither_skips_memo(self):
        self.assertEqual(save_mod._preview_match_context(KUMMARY_HAND, None, None), (None, None))


if __name__ == "__main__":
    unittest.main()
