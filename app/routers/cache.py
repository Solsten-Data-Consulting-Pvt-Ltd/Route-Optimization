import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.schemas import (
    DuplicatePairsRequest,
    MatchReviewAddressesRequest,
    ReviewPinsRequest,
    ApplyReviewPinsRequest,
    GeocodeCacheConfirmRequest,
    GeocodeCacheCorrectRequest,
    GeocodeCacheRestoreRequest,
    VerifiedPinSearchRequest,
)
from app.services import cache_verify, review_pins
from app.services.delivery_pin_groups import match_review_addresses, match_saved_pin_pairs, search_verified_pins

logger = logging.getLogger(__name__)
router = APIRouter()


def _run(operation):
    try:
        return operation()
    except PermissionError as exc:
        return JSONResponse(status_code=403, content={"message": str(exc)})
    except review_pins.Changed:
        return JSONResponse(status_code=409, content={"message": "Saved pins changed. Refresh the preview."})
    except cache_verify.MissingSavedPin as exc:
        return JSONResponse(status_code=404, content={
            "code": "MISSING_SAVED_PIN", "consignmentIds": exc.consignment_ids,
            "message": "No saved pin is linked to these deliveries.",
        })
    except (LookupError, ValueError) as exc:
        return JSONResponse(status_code=404, content={"status": "error", "message": str(exc)})
    except Exception as exc:
        logger.exception("geocode cache operation failed")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(exc)})


@router.post("/verified-pins/search")
def find_verified_pins(payload: VerifiedPinSearchRequest):
    return {"pins": search_verified_pins(payload.query.strip(), payload.pincode)}


@router.post("/address-review/match")
def match_addresses(payload: MatchReviewAddressesRequest):
    return {"groups": match_review_addresses(payload.addresses)}


@router.post("/address-review/duplicate-pairs")
def check_duplicate_pairs(payload: DuplicatePairsRequest):
    return {"matches": match_saved_pin_pairs(payload.pairs)}


@router.post("/address-review/preview")
def preview_pins(payload: ReviewPinsRequest):
    return _run(lambda: review_pins.preview(payload))


@router.post("/address-review/apply")
def apply_pins(payload: ApplyReviewPinsRequest):
    return _run(lambda: review_pins.apply(payload))


@router.post("/geocode-cache/confirm")
def confirm(payload: GeocodeCacheConfirmRequest):
    return _run(lambda: cache_verify.confirm(
        payload.consignmentId, payload.deliveryLocation.model_dump(), payload.actor,
    ))


@router.post("/geocode-cache/correct")
def correct(payload: GeocodeCacheCorrectRequest):
    return _run(lambda: cache_verify.correct(
        payload.consignmentId, payload.latitude, payload.longitude, payload.actor,
    ))


@router.post("/geocode-cache/restore")
def restore(payload: GeocodeCacheRestoreRequest):
    return _run(lambda: cache_verify.restore(payload.previous))
