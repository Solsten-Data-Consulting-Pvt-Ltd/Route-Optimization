"""Sorting results must belong to the current DRS optimization."""

from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import tests  # noqa: F401  offline environment
from app.db import bigquery as bq, firestore as fs
from app.routers import sorting as router
from app.schemas import RunSortingRequest
from app.services import sorting


class OptimizationOwnership(unittest.TestCase):
    def test_missing_run_id_is_only_accepted_on_legacy_sheets(self):
        fs.check_optimization({"routingStatus": "OPTIMIZING"}, None)
        with self.assertRaises(fs.StaleOptimization):
            fs.check_optimization({"routingStatus": "OPTIMIZING", "optimizationRunId": "new"}, None)
        with self.assertRaises(ValueError):
            RunSortingRequest(drsno="D1", optimizationRunId="new")

    def test_route_returns_conflict_for_a_replaced_run(self):
        body = RunSortingRequest(drsno="D1", drsId="sheet", optimizationRunId="old")
        with patch.object(router, "run_sorting_pipeline", side_effect=fs.StaleOptimization("replaced")):
            with self.assertRaises(router.HTTPException) as caught:
                router.run_sorting(body)
        self.assertEqual(caught.exception.status_code, 409)

    def test_router_forwards_run_id(self):
        body = RunSortingRequest(drsno="D1", drsId="sheet", optimizationRunId="run1")
        with patch.object(router, "run_sorting_pipeline", return_value={"optimized_count": 2}) as run:
            router.run_sorting(body)
        run.assert_called_once_with("D1", drs_id="sheet", run_id="run1")

    def test_late_solver_does_not_write_either_store(self):
        row = SimpleNamespace(sorting_id="id", consignmentId="C1", updated_at=datetime.now(timezone.utc))
        with (
            patch.object(sorting, "get_drs_starting_point", return_value={}),
            patch.object(sorting, "deactivate_duplicate_routing_rows"),
            patch.object(sorting, "fetch_active_rows_for_drs", return_value=[row]),
            patch.object(sorting, "prepare_sorting_groups", return_value=({}, {"C1": "In_Transit"})) as prepare,
            patch.object(sorting, "_rows_with_delivery_groups", return_value=[row]),
            patch.object(sorting, "_restart_point_for", return_value=None),
            patch.object(sorting, "compute_groups_and_sequence", return_value=[{"sorting_id": "id"}]),
            patch.object(sorting, "write_group_assignments") as write,
            patch.object(sorting, "upsert_routing_from_sorting") as sync,
            patch.object(fs, "get_fs_client") as client,
        ):
            sheet = client.return_value.collection.return_value.document.return_value
            sheet.get.return_value.to_dict.return_value = {
                "optimizationRunId": "new", "routingStatus": "OPTIMIZING", "drsNo": "D1",
            }
            with self.assertRaises(fs.StaleOptimization):
                sorting.run_sorting_pipeline("D1", drs_id="sheet", run_id="old")
            prepare.return_value = ({}, {"C1": "In_Transit", "C2": "In_Transit"})
            result = sorting.run_sorting_pipeline("D1", drs_id="sheet", run_id="new")
            self.assertEqual(result["optimized_count"], 0)
            write.assert_not_called()
            sync.assert_not_called()

    def test_firestore_rechecks_ownership_inside_the_write_transaction(self):
        row = SimpleNamespace(consignmentId="C1", drsId="sheet", sorting_id="id")
        with (
            patch.object(fs, "get_fs_client") as client,
            patch.object(fs.firestore, "transactional", side_effect=lambda callback: callback),
            patch.object(fs, "_base_routing_doc", return_value={"planned_sequence_order": 2}),
        ):
            db = client.return_value
            tx = db.transaction.return_value
            ref = db.collection.return_value.document.return_value
            sheet = {"optimizationRunId": "one", "routingStatus": "OPTIMIZING"}
            ref.get.return_value.to_dict.return_value = sheet
            fs.upsert_routing_from_sorting([row], drs_id="sheet", run_id="one", solved_ids={"id"})
            self.assertEqual(tx.set.call_args.args[1]["optimizationRunId"], "one")
            ref.get.assert_called_with(transaction=tx)
            tx.set.assert_called_once()
            for state in [
                {"optimizationRunId": "two", "routingStatus": "OPTIMIZING"},
                {"optimizationRunId": "one", "routingStatus": "OPTIMIZATION_FAILED"},
            ]:
                ref.get.return_value.to_dict.return_value = state
                with self.assertRaises(fs.StaleOptimization):
                    fs.upsert_routing_from_sorting([row], drs_id="sheet", run_id="one")
            tx.set.assert_called_once()

    def test_bigquery_rejects_rows_changed_during_solving(self):
        update = dict(sorting_id="id", geohash_group_id="group", starting_address="Hub",
                      starting_latitude=12.1, starting_longitude=77.2, planned_sequence_order=2,
                      planned_inside_cluster_sequence=1, actual_sequence_order=2,
                      actual_inside_cluster_sequence=1, expected_updated_at=datetime.now(timezone.utc))
        db = Mock()
        db.query.return_value.num_dml_affected_rows = 0
        with patch.object(bq, "get_bq_client", return_value=db):
            with self.assertRaisesRegex(RuntimeError, "changed"):
                bq.write_group_assignments([update])
        sql = db.query.call_args.args[0]
        self.assertIn("IS NOT DISTINCT FROM", sql)
        self.assertIn("COUNT(*) OVER () = ARRAY_LENGTH(@plans)", sql)
        params = db.query.call_args.kwargs["job_config"].to_api_repr()
        self.assertIn("expected_updated_at", str(params))
        db.query.return_value.num_dml_affected_rows = 1
        with patch.object(bq, "get_bq_client", return_value=db):
            bq.write_group_assignments([update])
