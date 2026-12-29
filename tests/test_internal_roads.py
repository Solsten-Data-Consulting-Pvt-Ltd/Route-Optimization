import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from app.main import app
from app.services import osrm, sorting

A = {"latitude": 12, "longitude": 77}
B = {"latitude": 13, "longitude": 78}


def route_data(distance, snaps, duration=60):
    return {"routes": [{"distance": distance, "duration": duration}],
            "waypoints": [{"distance": snap} for snap in snaps]}


def lane_data(distance=142.3, snaps=(9.3, 2.4), restricted=(True, False, True)):
    data = route_data(distance, snaps, duration=41.2)
    intersections = [{"out": 0, "classes": ["restricted"] if private else []}
                     for private in restricted]
    data["routes"][0]["legs"] = [{"steps": [
        {"mode": "driving", "intersections": intersections},
        {"mode": "driving", "intersections": [{"in": 0}]},
    ]}]
    return data


class InternalRoadTests(unittest.TestCase):
    client = TestClient(app)

    def test_delivery_uses_closer_apartment_lanes_instead_of_public_road_detour(self):
        def route(path, params, *, deadline):
            # Reproduce a delivery where the default start is 80 m south.
            if params.get("snapping") == "any":
                self.assertEqual(params["steps"], "true")
                self.assertEqual(params["alternatives"], "true")
                return lane_data()
            return route_data(470.7, (80.2, 9.7), 61.4)

        with patch.object(osrm, "_get", side_effect=route) as get:
            result = self.client.post("/internal/road-leg", json={
                "from": {"latitude": 12.9000, "longitude": 77.6500},
                "to": {"latitude": 12.9009, "longitude": 77.6502},
            })
        self.assertEqual(result.json(), {"distanceMeters": 142.3, "durationSeconds": 41.2,
                                         "snapMeters": [9.3, 2.4]})
        first, second = get.call_args_list
        self.assertEqual(first.args[0], second.args[0])
        self.assertLess(second.kwargs["deadline"], first.kwargs["deadline"])

    def test_shortest_endpoint_access_wins_even_when_another_route_is_faster(self):
        lanes = lane_data(310, restricted=(True, False))
        lanes["routes"][0]["duration"] = 20
        lanes["routes"].extend([
            lane_data(-1)["routes"][0],
            lane_data(100, restricted=(False, True, False))["routes"][0],
            lane_data(160, restricted=(False, True))["routes"][0],
        ])
        with patch.object(osrm, "_get", side_effect=[route_data(610, (65, 12)), lanes]):
            result = osrm.leg([(12, 77), (12.001, 77)], deadline=None)
        self.assertEqual(result, {"distanceMeters": 160, "durationSeconds": 41.2,
                                  "snapMeters": [9.3, 2.4]})

    def test_keep_original_if_alternative_is_unreliable_longer_or_a_shortcut(self):
        for alternative in (
            osrm.OsrmTimeout(), osrm.OsrmError(), {}, route_data(120, (2, 3)),
            lane_data(snaps=(None, 1)), lane_data(snaps=(31, 2)), lane_data(snaps=(5, 11)),
            lane_data(distance=720), lane_data(distance=-10),
            lane_data(restricted=(False, False)), lane_data(restricted=(True, False, True, False)),
        ):
            with self.subTest(alternative=alternative), patch.object(
                osrm, "_get", side_effect=[route_data(610, (80, 10)), alternative],
            ):
                self.assertEqual(osrm.leg([(12, 77), (12.001, 77)], deadline=None),
                                 {"distanceMeters": 610, "durationSeconds": 60, "snapMeters": [80, 10]})

    def test_bad_default_snap_can_be_replaced_even_if_lane_is_longer(self):
        with patch.object(osrm, "_get", side_effect=[route_data(50, (205, 10)), lane_data()]):
            self.assertEqual(osrm.leg([(12, 77), (12.001, 77)], deadline=None)["distanceMeters"], 142.3)

    def test_skip_optional_call_if_already_close_or_nearly_out_of_time(self):
        for snaps, deadline in [((10, 9), None), ((80, 10), 100.2)]:
            with patch.object(osrm.time, "monotonic", return_value=100), patch.object(
                osrm, "_get", return_value=route_data(470.7, snaps),
            ) as get:
                self.assertEqual(osrm.leg([(12, 77), (12.001, 77)], deadline)["distanceMeters"], 470.7)
                get.assert_called_once()

    def test_contract(self):
        with patch.object(osrm, "_get", return_value={
            "distances": [[0, 1270], [1460, 0]],
            "sources": [{"distance": 4}, {"distance": 7}],
            "destinations": [{"distance": 4}, {"distance": 7}],
        }) as get:
            response = self.client.post("/internal/road-table", json={"points": [A, B]})
            self.assertEqual(response.json(), {"distancesMeters": [[0, 1270], [1460, 0]], "snapMeters": [4, 7]})
            self.assertIn("77.0000000,12.0000000", get.call_args.args[0])
            self.assertNotIn("snapping", get.call_args.args[1])
        with patch.object(osrm, "_get", return_value={
            "routes": [{"distance": 1270, "duration": 196}],
            "waypoints": [{"distance": 4}, {"distance": 7}]
        }) as get:
            self.assertEqual(self.client.post("/internal/road-leg", json={"from": A, "to": B}).json(),
                             {"distanceMeters": 1270, "durationSeconds": 196, "snapMeters": [4, 7]})
            get.assert_called_once()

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
