"""T8: the weekly geocode-cache audit and when it alerts."""

import tests  # noqa: F401 - installs environment and offline service stubs
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from app.services import cache_audit


def entry(text, verified=True, lat=12.9, lng=77.6, **extra):
    return {"address_normalized": text, "address_normalized_variants": [text],
            "latitude": lat, "longitude": lng, "verified": verified, "source": "verified",
            "place_id": "P", "locality": "Bengaluru", **extra}


CLEAN = [("a", entry("12 main road jayanagar bengaluru")),
         ("b", entry("prestige ferns residency haralur road bengaluru", lat=12.95))]


class _Doc:
    def __init__(self, doc_id, data):
        self.id, self._data = doc_id, data

    def to_dict(self):
        return dict(self._data)


class _Col:
    def __init__(self, docs):
        self.docs = docs

    def stream(self):
        return iter([_Doc(i, d) for i, d in self.docs.items()])

    def document(self, doc_id):
        col = self

        class _Ref:
            def set(self, data):
                col.docs[doc_id] = data
        return _Ref()


class _Client:
    def __init__(self, store):
        self.store = store

    def collection(self, name):
        return _Col(self.store.setdefault(name, {}))


class AuditChecksTests(unittest.TestCase):
    def test_delivery_support_is_address_specific_and_separate_from_missing_history(self):
        def visit(drs_id, lat):
            return {"drs_id": drs_id, "latitude": lat, "longitude": 77.6}

        entries = [
            ("wrong", entry("factory gate", observations=[visit("D1", 12.92), visit("D1", 12.92)])),
            ("nearby", entry("unrelated address", observations=[visit("D2", 12.901)])),
            ("blank", entry("no evidence", observations=[visit("D3", 0) | {"longitude": 0}])),
            ("mixed", entry("second gate", observations=[visit("D4", 12.92), visit("D5", 12.902)])),
            ("draft", entry("unverified", verified=False, observations=[visit("D6", 12.92)])),
        ]
        result = cache_audit.audit(entries)
        self.assertEqual(result["verified_without_nearby_visit"]["count"], 1)
        self.assertEqual(result["verified_without_nearby_visit"]["list"][0]["id"], "wrong")
        self.assertEqual(result["verified_without_nearby_visit"]["list"][0]["visits"], 1)
        self.assertEqual(result["verified_without_visit_history"]["ids"], ["blank"])
        rows = cache_audit.review_rows(result, dict(entries))
        self.assertIn("250 m", next(row["reasons"] for row in rows if row["id"] == "wrong"))
        self.assertTrue(any("250 m" in reason for reason in cache_audit.alert_reasons(cache_audit.headline(result))))

    def test_verified_area_only_entry_is_counted(self):
        r = cache_audit.audit(CLEAN + [("c", entry("valliamma layout bengaluru karnataka india"))])
        self.assertEqual(r["verified_road_level"]["ids"], ["c"])
        self.assertIn("verified road-level", cache_audit.summary(r))

    def test_unverified_area_only_entry_is_not_counted(self):
        r = cache_audit.audit(CLEAN + [("c", entry("valliamma layout bengaluru", verified=False))])
        self.assertEqual(r["verified_road_level"]["count"], 0)

    def test_clean_cache_raises_no_alert(self):
        current = cache_audit.headline(cache_audit.audit(CLEAN))
        self.assertEqual(cache_audit.alert_reasons(current, dict(current)), [])

    def test_each_alert_condition(self):
        base = cache_audit.headline(cache_audit.audit(CLEAN))
        for change, expected in (
            ({"spellings_shared": 1}, "several entries"),
            ({"verified_road_level": 2}, "area-only"),
            ({"delivery_p90_m": 250}, "p90"),
        ):
            reasons = cache_audit.alert_reasons({**base, **change}, base)
            self.assertTrue(any(expected in x for x in reasons), (change, reasons))
        grown = cache_audit.alert_reasons({**base, "exec_without_metadata": 34},
                                          {**base, "exec_without_metadata": 33})
        self.assertTrue(any("grew 33 -> 34" in x for x in grown))
        self.assertEqual(cache_audit.alert_reasons({**base, "exec_without_metadata": 33},
                                                   {**base, "exec_without_metadata": 33}), [])


class WeeklyRunTests(unittest.TestCase):
    NOW = datetime(2026, 12, 14, 3, 40, tzinfo=timezone.utc)   # Monday 09:10 IST

    def test_stores_the_run_and_compares_with_last_week(self):
        store = {
            "geocode_cache": dict(CLEAN + [("x", entry("shahi pvt ltd", source="exec_accepted",
                                                        place_id=None, locality=None))]),
            cache_audit.AUDIT_HISTORY_COLLECTION: {
                "2026-12-07": {"headline": {"exec_without_metadata": 0}},
                "2026-11-30": {"headline": {"exec_without_metadata": 5}},
            },
        }
        sent = []
        result = cache_audit.run_weekly(fs_client=_Client(store), now=self.NOW,
                                        send=lambda key, text, force=False: sent.append((key, text)))
        self.assertEqual(result["status"], "alert")
        self.assertTrue(any("grew 0 -> 1" in r for r in result["reasons"]))
        self.assertIn("2026-12-14", store[cache_audit.AUDIT_HISTORY_COLLECTION])
        self.assertEqual(sent[0][0], "cache_audit_alert")
        self.assertIn("NEEDS A LOOK", sent[0][1])

    def test_ok_week_posts_ok(self):
        store = {"geocode_cache": dict(CLEAN)}
        sent = []
        result = cache_audit.run_weekly(fs_client=_Client(store), now=self.NOW,
                                        send=lambda key, text, force=False: sent.append(key))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(sent, ["cache_audit_ok"])

    def test_endpoint_runs_the_audit(self):
        from fastapi.testclient import TestClient
        from app.main import app
        with patch.object(cache_audit, "run_weekly", return_value={"status": "ok", "reasons": []}):
            response = TestClient(app).post("/internal/cache-audit")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")


if __name__ == "__main__":
    unittest.main()
