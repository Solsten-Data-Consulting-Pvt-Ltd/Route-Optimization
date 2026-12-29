"""classify_places(), places_search_classified() and the feature-flag reader.

No Google or Firestore access: requests.post and the Firestore client are
patched.
"""

import tests  # noqa: F401  env vars + offline feature flags (tests/__init__.py)

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.db import feature_flags
from app.services import geocoding
from app.services.geocoding import classify_places, places_search_classified


def place(pid, lat, lng, pincode=None, located=True):
    p = {"id": pid, "formattedAddress": f"{pid} addr", "types": [],
         "addressComponents": ([{"types": ["postal_code"], "longText": pincode}] if pincode else [])}
    if located:
        p["location"] = {"latitude": lat, "longitude": lng}
    return p


BASE = (12.8801, 77.7302)
NEAR_100M = (12.8810, 77.7302)     # ~100 m north
NEAR_250M = (12.8801, 77.7325)     # ~250 m east
FAR_2KM = (12.8981, 77.7302)       # ~2 km north


class ClassifyPlacesTests(unittest.TestCase):
    def test_no_places_is_zero_results(self):
        self.assertEqual(classify_places([], "560035", True), (None, "ZERO_RESULTS"))

    def test_one_in_pincode_is_confident(self):
        ps = [place("a", *BASE, "560035")]
        self.assertEqual(classify_places(ps, "560035", True), (ps[0], "CONFIDENT"))

    def test_three_in_pincode_within_300m_is_confident(self):
        ps = [place("a", *BASE, "560035"), place("b", *NEAR_100M, "560035"),
              place("c", *NEAR_250M, "560035")]
        self.assertEqual(classify_places(ps, "560035", True), (ps[0], "CONFIDENT"))

    def test_two_in_pincode_2km_apart_is_multi_and_picks_first_in_pincode(self):
        ps = [place("out", *BASE, "560037"), place("a", *BASE, "560035"),
              place("b", *FAR_2KM, "560035")]
        picked, resolution = classify_places(ps, "560035", True)
        self.assertEqual((picked["id"], resolution), ("a", "MULTI_CANDIDATE"))

    def test_out_of_pincode_candidates_are_ignored_for_spread(self):
        ps = [place("a", *BASE, "560035"), place("far-out", *FAR_2KM, "560037")]
        self.assertEqual(classify_places(ps, "560035", True)[1], "CONFIDENT")

    def test_none_in_pincode_is_mismatch_with_first(self):
        ps = [place("a", *BASE, "560037"), place("b", *FAR_2KM, "560099")]
        self.assertEqual(classify_places(ps, "560035", True), (ps[0], "PINCODE_MISMATCH"))

    def test_no_pincode_in_address_uses_all_candidates(self):
        close = [place("a", *BASE, "560037"), place("b", *NEAR_100M, "560035")]
        far = [place("a", *BASE, "560037"), place("b", *FAR_2KM, "560035")]
        self.assertEqual(classify_places(close, None, True)[1], "CONFIDENT")
        self.assertEqual(classify_places(far, None, True)[1], "MULTI_CANDIDATE")

    def test_candidates_without_location_are_skipped(self):
        ps = [place("x", 0, 0, "560035", located=False), place("a", *BASE, "560035")]
        self.assertEqual(classify_places(ps, "560035", True)[0]["id"], "a")

    def test_flag_off_is_todays_pick(self):
        ps = [place("out", *BASE, "560037"), place("a", *FAR_2KM, "560035")]
        self.assertEqual(classify_places(ps, "560035", False), (ps[0], "PINCODE_MISMATCH"))
        ps = [place("a", *BASE, "560035"), place("b", *FAR_2KM, "560035")]
        self.assertEqual(classify_places(ps, "560035", False), (ps[0], "CONFIDENT"))


def _resp(places):
    r = MagicMock()
    r.raise_for_status.return_value = None
    r.json.return_value = {"places": places}
    return r


class PlacesSearchClassifiedTests(unittest.TestCase):
    ADDR = "Asha, 12 Kodathi Main Road, Bengaluru 560035"

    def test_formatted_pin_fills_a_missing_component_for_ranking_storage_and_review(self):
        bad = dict(place("bad", *BASE), formattedAddress="Bengaluru 560037")
        good = dict(place("good", *FAR_2KM), formattedAddress="Bengaluru 560035, India")
        with patch.object(geocoding.requests, "post", return_value=_resp([bad, good])):
            result, _, _, code, _ = places_search_classified(self.ADDR, use_v2=True)
        self.assertEqual((result["place_id"], result["pincode"], code), ("good", "560035", "CONFIDENT"))
        self.assertEqual([c["in_pincode"] for c in result["candidates"]], [False, True])
        for flag in (True, False):
            with patch.object(geocoding.requests, "post", return_value=_resp([bad])):
                result, _, _, code, _ = places_search_classified(self.ADDR, use_v2=flag)
            self.assertEqual((result["pincode"], result["pincode_match"], code),
                             ("560037", False, "PINCODE_MISMATCH"))

    def test_no_google_pin_needs_name_evidence_or_review(self):
        label = "Lotus Heights, Bengaluru 560035"
        named = dict(place("lotus", *BASE), displayName={"text": "Lotus Heights"})
        other = dict(place("other", *FAR_2KM), displayName={"text": "Daisy Court"})
        for choices, expected in (([named], "CONFIDENT"), ([other], "ZERO_RESULTS"),
                                  ([named, dict(named, id="second", location=other["location"])], "MULTI_CANDIDATE"),
                                  ([other, dict(other, id="third", location=named["location"])], "MULTI_CANDIDATE")):
            with patch.object(geocoding.requests, "post", return_value=_resp(choices)):
                result, _, _, code, _ = places_search_classified(label, use_v2=True)
            self.assertEqual(code, expected)
            if code == "ZERO_RESULTS":
                self.assertIsNone(result)
            else:
                self.assertIsNone(result["pincode"])
                self.assertIsNone(geocoding.derive_exception_flag(result))
                self.assertEqual(len(result["candidates"]), len(choices))

    def test_unrelated_place_with_only_a_google_pin_does_not_confirm_the_address(self):
        other = dict(place("other", *BASE, "560035"), displayName={"text": "Daisy Court"})
        with patch.object(geocoding.requests, "post", return_value=_resp([other])):
            result, _, _, code, _ = places_search_classified("Lotus Heights, Bengaluru", use_v2=True)
        self.assertEqual((result, code), (None, "ZERO_RESULTS"))

    def test_weak_result_without_any_pin_cannot_become_confident(self):
        for flag in (True, False):
            with patch.object(geocoding.requests, "post", return_value=_resp([place("weak", *BASE)])):
                result, _, _, code, _ = places_search_classified("12 Main Road", use_v2=flag)
            self.assertEqual((result, code), (None, "ZERO_RESULTS"))


    def test_label_pin_wins_over_reference_across_lookup_memo_and_cache(self):
        from app.services import address, address_match, cache_verify
        from app.db import geocache
        label = "Ref 560001, Lotus Heights, Bengaluru 560035"
        for extract in (address.extract_pincode, address_match.extract_pincode):
            self.assertEqual(extract(label), "560035")
            self.assertEqual(extract("Bengaluru560035, 9876543210"), "560035")
        receiver = {"address": label, "fullAddress": "Ref 560001"}
        self.assertEqual(address_match.consignment_match_info(receiver)["pincode"], "560035")
        self.assertEqual(geocache._label_pincodes(label, {}), ["560035"])
        self.assertEqual(cache_verify._pincodes({"receiverAddress": label}, {}), ["560035"])
        self.assertTrue(geocache._result_from_cache({"pincode": "560035"}, label)["pincode_match"])
        results = [place("wrong", *BASE, "560001"), place("correct", *FAR_2KM, "560035")]
        with patch.object(geocoding.requests, "post", return_value=_resp(results)):
            result, _, _, code, _ = places_search_classified(label, use_v2=True)
        self.assertEqual((result["place_id"], code), ("correct", "CONFIDENT"))

    def test_nearby_building_name_beats_first_place_on_first_and_shortened_search(self):
        results = [dict(place("wrong", *BASE, "560035"), displayName={"text": "Other Tower"}),
                   dict(place("right", *NEAR_250M, "560035"), displayName={"text": "Lotus Heights"})]
        for initial in ([], [_resp([])]):
            with patch.object(geocoding.requests, "post", side_effect=initial + [_resp(results)]):
                result, _, _, code, _ = places_search_classified(
                    "Lotus Heights, Bengaluru 560035", use_v2=True,
                    match_names=["Lotus Heights"], retry_address="Lotus Heights 560035")
            self.assertEqual((result["place_id"], code), ("right", "CONFIDENT"))

    def test_distant_first_match_is_never_picked_or_offered(self):
        places = [place("far", 28.7168636, 77.4654693, "201206"),
                  place("local", *BASE, "560002")]
        for flag in (False, True):
            with patch.object(geocoding.requests, "post", return_value=_resp(places)) as post:
                result, _, _, resolution, _ = places_search_classified("Karnataka 560070", use_v2=flag)
            self.assertEqual((result["place_id"], resolution), ("local", "PINCODE_MISMATCH"))
            if flag:
                self.assertEqual([c["place_id"] for c in result["candidates"]], ["local"])
            self.assertIn("rectangle", post.call_args.kwargs["json"]["locationRestriction"])

    def test_outside_coordinates_even_with_matching_pin_fail_on_both_attempts(self):
        outside = [place("far", 28.7168636, 77.4654693, "560035")]
        with patch.object(geocoding.requests, "post", return_value=_resp(outside)) as post:
            result, _, _, resolution, _ = places_search_classified(
                self.ADDR, use_v2=True, retry_address="Kodathi")
        self.assertEqual((result, resolution, post.call_count), (None, "ZERO_RESULTS", 2))

    def test_flag_off_sends_todays_payload_and_legacy_contract(self):
        with patch.object(geocoding.requests, "post",
                          return_value=_resp([place("a", *BASE, "560035"),
                                              place("b", *FAR_2KM, "560035")])) as post:
            result, err, code = geocoding.places_search_address(self.ADDR)
        self.assertNotIn("pageSize", post.call_args.kwargs["json"])
        self.assertEqual((result["place_id"], err, code), ("a", None, None))
        self.assertTrue(result["pincode_match"])

    def test_flag_on_asks_for_5_and_classifies(self):
        with patch.object(geocoding.requests, "post",
                          return_value=_resp([place("a", *BASE, "560035"),
                                              place("b", *FAR_2KM, "560035")])) as post:
            result, err, code, resolution, source = places_search_classified(self.ADDR, use_v2=True)
        self.assertEqual(post.call_args.kwargs["json"]["pageSize"], 5)
        self.assertEqual((result["place_id"], resolution, source), ("a", "MULTI_CANDIDATE", "places"))

    def test_zero_results_retries_once_with_short_address(self):
        with patch.object(geocoding.requests, "post",
                          side_effect=[_resp([]), _resp([place("a", *BASE, "560035")])]) as post:
            result, _e, _c, resolution, source = places_search_classified(
                self.ADDR, use_v2=True, retry_address="Kodathi, Bengaluru, 560035")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.kwargs["json"]["textQuery"], "Kodathi, Bengaluru, 560035")
        self.assertEqual((result["place_id"], resolution, source), ("a", "CONFIDENT", "places_retry"))

    def test_retry_also_empty_is_zero_results(self):
        with patch.object(geocoding.requests, "post", side_effect=[_resp([]), _resp([])]):
            out = places_search_classified(self.ADDR, use_v2=True, retry_address="Kodathi")
        self.assertEqual((out[0], out[2], out[3], out[4]),
                         (None, "ADDRESS_NOT_FOUND", "ZERO_RESULTS", None))

    def test_no_retry_with_flag_off_or_service_error(self):
        with patch.object(geocoding.requests, "post", return_value=_resp([])) as post:
            out = places_search_classified(self.ADDR, use_v2=False, retry_address="Kodathi")
        self.assertEqual((post.call_count, out[3]), (1, "ZERO_RESULTS"))
        with patch.object(geocoding.requests, "post",
                          side_effect=geocoding.requests.ConnectionError("down")) as post, \
             patch.object(geocoding.time, "sleep"):
            out = places_search_classified(self.ADDR, use_v2=True, retry_address="Kodathi")
        self.assertEqual((post.call_count, out[3]), (3, "SERVICE_ERROR"))

    def test_found_without_coordinates_is_zero_results(self):
        with patch.object(geocoding.requests, "post",
                          return_value=_resp([place("x", 0, 0, located=False)])):
            out = places_search_classified(self.ADDR, use_v2=False)
        self.assertEqual((out[1], out[3]), ("Place was found but no coordinates were returned.",
                                            "ZERO_RESULTS"))

    def test_missing_address(self):
        self.assertEqual(places_search_classified("  ")[3], "MISSING_ADDRESS")


class CoarseResultTests(unittest.TestCase):
    """A pincode / city / state centre is no location: it becomes "not found"."""

    PIN_ONLY = "Karnataka 560035, India"

    def test_legacy_automatic_city_centre_cannot_replace_a_new_geocode(self):
        from app.db import drs_memo
        from app.services.address_match import consignment_match_info

        match = consignment_match_info({"address": "12 Lotus Heights, Kodathi Main Road, Bengaluru 560035"})
        entry = dict(match=match, latitude=12.97, longitude=77.59,
                     types=["locality", "political"], source=drs_memo.SOURCE_API)
        self.assertIsNone(drs_memo.find_match({"old": entry}, match))
        # Explicitly corrected positions are authoritative even with old Places metadata.
        entry["source"] = drs_memo.SOURCE_EXEC_CORRECTED
        self.assertIsNotNone(drs_memo.find_match({"old": entry}, match))

    @staticmethod
    def typed(types, pid="a", pincode="560035"):
        p = place(pid, *BASE, pincode)
        p["types"] = types
        return p

    def test_is_coarse_level(self):
        from app.services.geocoding import is_coarse_level
        self.assertTrue(is_coarse_level({"types": ["postal_code"]}))
        self.assertTrue(is_coarse_level({"types": ["locality", "political"]}))
        self.assertTrue(is_coarse_level({"types": ["administrative_area_level_1", "political"]}))
        # roads, neighbourhoods and real places are not coarse
        self.assertFalse(is_coarse_level({"types": ["route"]}))
        self.assertFalse(is_coarse_level({"types": ["neighborhood", "political"]}))
        self.assertFalse(is_coarse_level({"types": ["sublocality", "sublocality_level_1", "political"]}))
        self.assertFalse(is_coarse_level({"types": ["establishment", "point_of_interest"]}))
        self.assertFalse(is_coarse_level({"types": ["postal_code", "street_address"]}))
        self.assertFalse(is_coarse_level({"types": []}))

    def test_pincode_only_result_is_not_found_when_flag_on(self):
        with patch.object(geocoding.requests, "post",
                          return_value=_resp([self.typed(["postal_code"])])):
            out = places_search_classified(self.PIN_ONLY, use_v2=True)
        self.assertEqual((out[0], out[2], out[3], out[4]),
                         (None, "ADDRESS_NOT_FOUND", "ZERO_RESULTS", None))
        self.assertIn("pincode", out[1])

    def test_city_centre_result_is_not_found_when_flag_on(self):
        with patch.object(geocoding.requests, "post",
                          return_value=_resp([self.typed(["locality", "political"])])):
            out = places_search_classified("Bengaluru, Karnataka 560035", use_v2=True)
        self.assertEqual((out[0], out[3]), (None, "ZERO_RESULTS"))

    def test_flag_off_also_rejects_pincode_centres(self):
        for flag in (True, False):
            self.assertEqual(classify_places([self.typed(["postal_code"])], "560035", flag),
                             (None, "ZERO_RESULTS"))
        with patch.object(geocoding.requests, "post",
                          return_value=_resp([self.typed(["postal_code"])])):
            out = places_search_classified(self.PIN_ONLY, use_v2=False)
        self.assertEqual((out[0], out[3]), (None, "ZERO_RESULTS"))

    def test_unmatched_list_cannot_offer_or_route_a_city_centre(self):
        centre = self.typed(["locality", "political"], "centre")
        unrelated = dict(place("other", *FAR_2KM, "560035"), types=["premise"])
        for places in ([centre, unrelated], [unrelated, centre]):
            with patch.object(geocoding.requests, "post", return_value=_resp(places)):
                result, _, _, code, _ = places_search_classified(
                    "Lotus Heights 560035", use_v2=True, match_names=["Lotus Heights"])
            self.assertEqual((result, code), (None, "ZERO_RESULTS"))

    def test_real_named_place_survives_city_centre_filter(self):
        centre = self.typed(["postal_code"], "centre")
        named = dict(self.typed(["premise"], "right"), displayName={"text": "Lotus Heights"})
        with patch.object(geocoding.requests, "post", return_value=_resp([centre, named])):
            result, _, _, code, _ = places_search_classified(
                "Lotus Heights 560035", use_v2=True, match_names=["Lotus Heights"])
        self.assertEqual((result["place_id"], code), ("right", "CONFIDENT"))
        self.assertEqual([c["place_id"] for c in result["candidates"]], ["right"])

    def test_road_or_neighbourhood_result_still_gets_a_pin(self):
        for types in (["route"], ["neighborhood", "political"]):
            with patch.object(geocoding.requests, "post",
                              return_value=_resp([self.typed(types)])):
                out = places_search_classified("16th Cross Rd, KPC Layout, Bengaluru 560035",
                                               use_v2=True)
            self.assertIsNotNone(out[0], types)
            self.assertEqual(out[3], "CONFIDENT")

    def test_real_place_result_is_unaffected(self):
        with patch.object(geocoding.requests, "post",
                          return_value=_resp([self.typed(["establishment", "point_of_interest"])])):
            out = places_search_classified("Asha, 12 Kodathi Main Road, Bengaluru 560035",
                                           use_v2=True)
        self.assertEqual((out[0]["place_id"], out[3]), ("a", "CONFIDENT"))

    def test_coarse_answer_after_zero_results_retry_is_not_found(self):
        with patch.object(geocoding.requests, "post",
                          side_effect=[_resp([]), _resp([self.typed(["postal_code"])])]):
            out = places_search_classified("Zzz, 560035", use_v2=True,
                                           retry_address="Karnataka 560035, India")
        self.assertEqual((out[0], out[3]), (None, "ZERO_RESULTS"))


class _Coll:
    def __init__(self, docs=None, error=None):
        self.docs, self.error, self.calls = docs or {}, error, 0

    def stream(self):
        self.calls += 1
        if self.error:
            raise self.error
        return [SimpleNamespace(id=k, to_dict=lambda v=v: v) for k, v in self.docs.items()]


class FeatureFlagTests(unittest.TestCase):
    def _with(self, coll):
        feature_flags.reset_cache()
        self.addCleanup(feature_flags.reset_cache)
        return patch.object(feature_flags, "get_fs_client",
                            return_value=SimpleNamespace(collection=lambda _n: coll))

    def test_enabled_true_only(self):
        coll = _Coll({"geocodeResolutionV2": {"enabled": True}, "other": {"enabled": "yes"}})
        with self._with(coll):
            self.assertTrue(feature_flags.geocode_resolution_v2())
            self.assertFalse(feature_flags.is_enabled("other"))
            self.assertFalse(feature_flags.is_enabled("missing"))

    def test_read_error_counts_as_off(self):
        with self._with(_Coll(error=RuntimeError("firestore down"))):
            self.assertFalse(feature_flags.geocode_resolution_v2())

    def test_values_cached_for_ttl(self):
        coll = _Coll({"geocodeResolutionV2": {"enabled": True}})
        with self._with(coll):
            feature_flags.is_enabled("geocodeResolutionV2")
            feature_flags.is_enabled("geocodeResolutionV2")
        self.assertEqual(coll.calls, 1)


if __name__ == "__main__":
    unittest.main()
