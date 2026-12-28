import logging
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from app.db.firestore import StaleOptimization
from app.schemas import (
    ApplyDeliveryPinGroupRequest, DeliveryPinGroupRequest, EditDeliveryPinGroupRequest,
    NearbyVerifiedPinsRequest, RelocateDeliveryPinRequest, RunSortingRequest, StackDeliveryPinsRequest,
    SplitDeliveryPinRequest, ChangeDeliveryVisitRequest,
)
from app.services.delivery_pin_groups import (
    GroupingUnavailable,
    StaleGrouping,
    apply_split_pin,
    edit_delivery_pin_group,
    preview_editable_pins,
    preview_split_pins,
    read_nearby_verified_pins,
    stack_delivery_pins,
    list_delivery_visits, change_delivery_visit,
)
from app.services.sorting import run_sorting_pipeline

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/run-sorting")
def run_sorting(
    payload: RunSortingRequest = RunSortingRequest(),
    drsno: Optional[str] = Query(default=None),
):
    start_perf = time.perf_counter()
    starting_time = datetime.now(timezone.utc)

    drs_no = payload.drsno or drsno
    if not drs_no:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "drsno is required"},
        )

    logger.info("run_sorting STARTED for DRS %s at %s", drs_no, starting_time.isoformat())

    try:
        result = run_sorting_pipeline(drs_no, drs_id=payload.drsId, run_id=payload.optimizationRunId)
        ending_time = datetime.now(timezone.utc)
        duration_seconds = round(time.perf_counter() - start_perf, 3)
        logger.info("run_sorting COMPLETED for DRS %s | duration=%ss | %s", drs_no, duration_seconds, result)
        return {
            "status": "ok",
            "drsNo": drs_no,
            "starting_time": starting_time.isoformat(),
            "ending_time": ending_time.isoformat(),
            "duration_seconds": duration_seconds,
            **result,
        }
    except StaleOptimization as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except Exception as e:
        ending_time = datetime.now(timezone.utc)
        duration_seconds = round(time.perf_counter() - start_perf, 3)
        logger.exception("run_sorting FAILED for DRS %s", drs_no)
        return JSONResponse(
            status_code=500,
            content={
                "status": "error",
                "message": str(e),
                "drsNo": drs_no,
                "starting_time": starting_time.isoformat(),
                "ending_time": ending_time.isoformat(),
                "duration_seconds": duration_seconds,
            },
        )


@router.post("/delivery-pin-groups/review")
def review_delivery_pins(payload: DeliveryPinGroupRequest):
    try:
        return {"groups": preview_split_pins(payload.drsId)}
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/delivery-pin-groups/apply")
def group_delivery_pins(payload: ApplyDeliveryPinGroupRequest):
    try:
        apply_split_pin(payload.drsId, payload.reviewId, payload.pinId)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (StaleGrouping, GroupingUnavailable) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "ok"}


@router.post("/delivery-pin-groups/list")
def list_visits(payload: DeliveryPinGroupRequest):
    try:
        return {"visits": list_delivery_visits(payload.drsId)}
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/delivery-pin-groups/change")
def change_visit(payload: ChangeDeliveryVisitRequest):
    try:
        change_delivery_visit(payload)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (StaleGrouping, GroupingUnavailable) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "ok"}


@router.post("/delivery-pin-groups/editor")
def read_pin_editor(payload: DeliveryPinGroupRequest):
    try:
        return {"groups": preview_editable_pins(payload.drsId)}
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except GroupingUnavailable as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/delivery-pin-groups/nearby")
def nearby_verified_pins(payload: NearbyVerifiedPinsRequest):
    return {"pins": read_nearby_verified_pins(payload.latitude, payload.longitude, payload.radiusMeters)}


@router.post("/delivery-pin-groups/edit")
def save_pin_editor(payload: EditDeliveryPinGroupRequest):
    return _save_pin_editor(payload)


@router.post("/delivery-pin-groups/stack")
def stack_pin_editor(payload: StackDeliveryPinsRequest):
    try:
        stack_delivery_pins(payload.drsId, payload.pins, payload.destinationPinId, payload.confirmSameEntrance)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (StaleGrouping, GroupingUnavailable) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "ok"}


@router.post("/delivery-pin-groups/relocate")
def relocate_pin_editor(payload: RelocateDeliveryPinRequest):
    return _save_pin_editor(payload, source_pin_id=payload.sourcePinId, selected_pin_ids=payload.selectedPinIds,
                            confirmed=payload.confirmSameEntrance)


@router.post("/delivery-pin-groups/split")
def split_pin_editor(payload: SplitDeliveryPinRequest):
    return _save_pin_editor(payload, source_pin_id=payload.sourcePinId, parcel_ids=payload.parcelIds)


def _save_pin_editor(payload: EditDeliveryPinGroupRequest | SplitDeliveryPinRequest, *,
                     source_pin_id=None, selected_pin_ids=None, parcel_ids=None, confirmed=False):
    try:
        edit_delivery_pin_group(
            payload.drsId, payload.reviewId, pin_id=getattr(payload, "pinId", None),
            verified_id=getattr(payload, "verifiedCacheId", None),
            location=payload.location.model_dump() if payload.location else None, source_pin_id=source_pin_id,
            selected_pin_ids=selected_pin_ids, parcel_ids=parcel_ids, confirmed=confirmed,
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (StaleGrouping, GroupingUnavailable) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"status": "ok"}
