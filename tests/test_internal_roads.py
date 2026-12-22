import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app.main import app
from app.services import osrm, sorting

A = {"latitude": 12, "longitude": 77}
B = {"latitude": 13, "longitude": 78}


class InternalRoadTests(unittest.TestCase):
    client = TestClient(app)

    def test_contract(self):
        with patch.object(osrm, "_get", return_value={
            "distances": [[0, 1270], [1460, 0]],
            "sources": [{"distance": 4}, {"distance": 7}],
            "destinations": [{"distance": 4}, {"distance": 7}],
        }) as get:
            response = self.client.post("/internal/road-table", json={"points": [A, B]})
            self.assertEqual(response.json(), {"distancesMeters": [[0, 1270], [1460, 0]], "snapMeters": [4, 7]})
            self.assertIn("77.0000000,12.0000000", get.call_args.args[0])
        with patch.object(osrm, "_get", return_value={
            "routes": [{"distance": 1270, "duration": 196}],
            "waypoints": [{"distance": 4}, {"distance": 7}]
        }):
            self.assertEqual(self.client.post("/internal/road-leg", json={"from": A, "to": B}).json(),
                             {"distanceMeters": 1270, "durationSeconds": 196, "snapMeters": [4, 7]})

    def test_bounds_empty_duplicate_and_errors(self):
        url = "/internal/road-table"
        with patch.object(osrm, "_get") as get:
            for points in [[dict(A, latitude=91)], [dict(A, longitude=True)], [A]*301]:
                self.assertEqual(self.client.post(url, json={"points": points}).status_code, 422)
            for points in [[], [A]]:
                self.assertEqual(self.client.post(url, json={"points": points}).status_code, 200)
            get.assert_not_called()
            get.return_value = {"distances": [[0, None], [0, 0]], "sources": [{"distance": 400}, {"distance": 3}],
                                "destinations": [{"distance": 400}, {"distance": 3}]}
            self.assertEqual(self.client.post(url, json={"points": [A, A]}).json(),
                             {"distancesMeters": [[0, None], [0, 0]], "snapMeters": [400, 3]})
            for data in [{}, {"distances": [[0, -1], [1, 0]]}]:
                get.return_value = data
                self.assertEqual(self.client.post(url, json={"points": [A, B]}).status_code, 503)
            get.side_effect = TimeoutError()
            self.assertEqual(self.client.post(url, json={"points": [A, B]}).status_code, 504)

    def test_no_implicit_paid_provider(self):
        with patch.object(sorting.feature_flags, "road_distance_provider", side_effect=RuntimeError):
            self.assertEqual(sorting._road_provider(), "osrm")
