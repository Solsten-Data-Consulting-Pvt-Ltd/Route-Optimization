"""get_consignments_by_id must not rely on the order Firestore returns documents in.

`Client.get_all` yields snapshots in whatever order the server sends them, so a
missing consignment could be reported under another consignment's ID.
"""

import unittest
from unittest.mock import MagicMock, patch

from app.db import firestore as fs


def _snapshot(doc_id, exists=True):
    doc = MagicMock()
    doc.id = doc_id
    doc.exists = exists
    return doc


def _client(returned, by_field=None):
    client = MagicMock()
    collection = client.collection.return_value
    client.get_all.return_value = iter(returned)

    def where(_field, _op, value):
        query = MagicMock()
        match = (by_field or {}).get(value)
        query.limit.return_value.stream.return_value = [match] if match else []
        return query

    collection.where.side_effect = where
    return client


class ConsignmentLookupOrderTests(unittest.TestCase):
    def _lookup(self, ids, client):
        with patch.object(fs, "get_fs_client", return_value=client):
            docs, missing = fs.get_consignments_by_id(ids)
        return [d.id for d in docs], missing

    def test_shuffled_results_report_the_right_missing_id(self):
        client = _client([
            _snapshot("C3"), _snapshot("C1"), _snapshot("C2", exists=False),
        ])
        found, missing = self._lookup(["C1", "C2", "C3"], client)
        self.assertEqual(found, ["C1", "C3"])
        self.assertEqual(missing, ["C2"])

    def test_field_fallback_keeps_the_requested_order(self):
        client = _client(
            [_snapshot("C3"), _snapshot("C2", exists=False), _snapshot("C1")],
            by_field={"C2": _snapshot("legacy-doc")},
        )
        found, missing = self._lookup(["C1", "C2", "C3"], client)
        self.assertEqual(found, ["C1", "legacy-doc", "C3"])
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
