"""Scan-time Places candidates stored for doubtful pins (geocode_candidates).

No Google, BigQuery or Firestore access: every external call is patched.
"""

import tests  # noqa: F401  env vars + offline feature flags (tests/__init__.py)

import unittest
from unittest.mock import MagicMock, patch

from app.db import firestore as firestore_mod
from app.schemas import ConfirmedLocation
from app.services import geocoding
from app.services import save as save_mod
from app.services.geocoding import places_search_classified
from tests.test_address_resolution_pipeline import ADDRESS, _Doc, pin, run_save, triple
from tests.test_drs_address_memo import FakeMemoStore, drs_memo, info
from tests.test_geocode_resolution import BASE, FAR_2KM, _resp, place

ADDR = "Asha, 12 Kodathi Main Road, Bengaluru 560035"
CANDS = [
    {"name": "A", "formatted_address": "a addr", "latitude": 12.88, "longitude": 77.73,
     "pincode": "560035", "place_id": "a", "in_pincode": True},
    {"name": "B", "formatted_address": "b addr", "latitude": 12.90, "longitude": 77.73,
     "pincode": "560035", "place_id": "b", "in_pincode": True},
]


class CandidateSummaryTests(unittest.TestCase):
    def test_flag_on_attaches_every_located_candidate(self):
        with patch.object(geocoding.requests, "post",
                          return_value=_resp([place("a", *BASE, "560035"),
                                              place("b", *FAR_2KM, "560035"),
                                              place("c", 0, 0, "560102", located=False)])):
            result, _e, _c, resolution, _s = places_search_classified(ADDR, use_v2=True)
        self.assertEqual(resolution, "MULTI_CANDIDATE")
        self.assertEqual([c["place_id"] for c in result["candidates"]], ["a", "b"])
        self.assertTrue(all(c["in_pincode"] for c in result["candidates"]))
        self.assertEqual(result["candidates"][0]["latitude"], BASE[0])

    def test_flag_off_attaches_nothing(self):
        with patch.object(geocoding.requests, "post",
                          return_value=_resp([place("a", *BASE, "560035")])):
            result, _e, _c = geocoding.places_search_address(ADDR)
        self.assertNotIn("candidates", result)


class PipelineCandidateTests(unittest.TestCase):
    def _run(self, **kw):
        with patch.object(save_mod, "set_routing_candidates") as setc:
            run_save([_Doc("C1")], **kw)
        return setc.call_args.args[0]

    def test_auto_multi_candidate_stores_the_list(self):
        stored = self._run(use_v2=True,
                           classified=(pin(candidates=CANDS), None, None, "MULTI_CANDIDATE", "places"))
        self.assertEqual(stored, {"C1": CANDS})

    def test_confident_clears_the_list(self):
        stored = self._run(use_v2=True,
                           classified=(pin(candidates=CANDS), None, None, "CONFIDENT", "places"))
        self.assertEqual(stored, {"C1": None})

    def test_flag_off_never_stores(self):
        stored = self._run(use_v2=False,
                           classified=(pin(candidates=CANDS), None, None, "MULTI_CANDIDATE", "places"))
        self.assertEqual(stored, {"C1": None})

    def test_accepted_preview_pin_keeps_the_sent_list(self):
        confirmed = {"C1": ConfirmedLocation(latitude=12.88, longitude=77.73,
                                             resolution="MULTI_CANDIDATE", source="preview",
                                             candidates=CANDS + [{"latitude": "bad"}])}
        stored = self._run(use_v2=True, confirmed=confirmed)
        self.assertEqual([c["place_id"] for c in stored["C1"]], ["a", "b"])

    @patch.object(save_mod, "is_admin", lambda actor: actor == "admin-1")
    def test_corrected_pin_clears_the_list(self):
        confirmed = {"C1": ConfirmedLocation(latitude=12.88, longitude=77.73, corrected=True,
                                             overriddenBy="admin-1", source="admin",
                                             resolution="KNOWN_GOOD", candidates=CANDS)}
        stored = self._run(use_v2=True, confirmed=confirmed)
        self.assertEqual(stored, {"C1": None})


class AcceptedRepeatTests(unittest.TestCase):
    """Real memo matching across scans. Only storage and external APIs are fakes."""

    def setUp(self):
        self.store = FakeMemoStore()
        self.enterContext(patch.object(drs_memo, "_doc", side_effect=self.store.doc))

    def save(self, cid, resolution, candidates=None, corrected=False, source="places"):
        location = ConfirmedLocation(latitude=12.88, longitude=77.73, corrected=corrected,
                                     overriddenBy="EXEC1" if corrected else None,
                                     resolution=resolution, source=source, candidates=candidates)
        with patch.object(save_mod, "set_routing_candidates") as write:
            _, rows, _ = run_save([_Doc(cid)], confirmed={cid: location},
                                  use_v2=True, real_memo=True)
        return triple(rows[cid]), write.call_args.args[0][cid]

    def test_reused_multi_candidate_remains_reviewable_in_preview_and_save(self):
        self.save("A", "MULTI_CANDIDATE", CANDS)
        recv = _Doc("B").to_dict()["receiver"]
        with patch.object(save_mod, "get_cached_geocode_with_outcome", return_value=(None, "miss")):
            preview = save_mod._geocode(ADDR, lookup_address=ADDRESS, drs_id="DRS1",
                                        match_info=info(recv), use_v2=True)
        self.assertEqual(preview[4], ("MULTI_CANDIDATE", "memo"))
        self.assertEqual(preview[0]["candidates"], CANDS)
        # Even a stale client claiming verified must not clear the original warning.
        self.assertEqual(self.save("B", "KNOWN_GOOD", source="memo"),
                         (("needs_review", "MULTI_CANDIDATE", "memo"), CANDS))

    def test_repeat_keeps_pincode_warning_and_candidates(self):
        self.save("A", "PINCODE_MISMATCH", CANDS)
        self.assertEqual(self.save("B", "CONFIDENT"),
                         (("needs_review", "PINCODE_MISMATCH", "memo"), CANDS))

    def test_accepted_found_is_not_verification(self):
        self.save("A", "CONFIDENT")
        self.assertEqual(self.save("B", "CONFIDENT"), (("success", "CONFIDENT", "memo"), None))

    def test_correction_clears_warning_for_subsequent_parcels(self):
        self.save("A", "MULTI_CANDIDATE", CANDS)
        self.save("B", "KNOWN_GOOD", corrected=True)
        self.assertEqual(self.save("C", "MULTI_CANDIDATE", CANDS),
                         (("success", "KNOWN_GOOD", "memo"), None))


class PreviewCandidateTests(unittest.TestCase):
    def test_preview_returns_candidates_only_for_doubtful_pins(self):
        with patch.object(save_mod, "_use_v2", return_value=True), \
             patch.object(save_mod, "_geocode",
                          return_value=(pin(candidates=CANDS), None, None, "miss",
                                        ("MULTI_CANDIDATE", "places"))):
            out = save_mod.preview_geocode("Asha", ADDRESS)
        self.assertEqual(out["candidates"], CANDS)
        with patch.object(save_mod, "_use_v2", return_value=True), \
             patch.object(save_mod, "_geocode",
                          return_value=(pin(candidates=CANDS), None, None, "miss",
                                        ("CONFIDENT", "places"))):
            out = save_mod.preview_geocode("Asha", ADDRESS)
        self.assertEqual(out["candidates"], [])


class FirestoreWriteTests(unittest.TestCase):
    def test_writes_merge_and_clears_with_none(self):
        client = MagicMock()
        batch = client.batch.return_value
        with patch.object(firestore_mod, "get_fs_client", return_value=client):
            count = firestore_mod.set_routing_candidates({"C1": CANDS, "C2": None})
        self.assertEqual(count, 2)
        payloads = [c.args[1] for c in batch.set.call_args_list]
        self.assertEqual(payloads, [{"geocode_candidates": CANDS}, {"geocode_candidates": None}])
        self.assertTrue(all(c.kwargs == {"merge": True} for c in batch.set.call_args_list))


if __name__ == "__main__":
    unittest.main()
