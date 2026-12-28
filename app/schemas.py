from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, StrictBool, model_validator


class GeocodePreviewRequest(BaseModel):
    receiverName: Optional[str] = None
    receiverAddress: str
    # Optional evidence for same-place matching within a DRS, never sent to Places.
    receiverPhone: Optional[str] = None
    # Optional: lets the preview reuse a pin already resolved for the same
    # receiver/place in this DRS. With consignmentId the backend reads
    # receiver.phone / fullAddress from the consignment itself.
    drsId: Optional[str] = None
    consignmentId: Optional[str] = None
    # Optional OCR address components 3PL already has on the save screen
    # (premise, sub_locality/locality, city, postal_code), used for the one
    # shortened-address retry when Places finds nothing.
    addressComponents: Optional[Dict[str, Any]] = None


class ConfirmedLocation(BaseModel):
    """A point the executive has already seen on the map and accepted
    (corrected=False) or dragged/placed themselves (corrected=True)."""
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    formatted_address: Optional[str] = None
    corrected: bool = False
    overriddenBy: Optional[str] = None  # executiveId; required when corrected=True
    # Address resolution (all optional; older app builds send none of them).
    resolution: Optional[str] = None   # from the preview the executive accepted
    source: Optional[str] = None       # "preview" | "confirmed" | "admin" (admin fix)
    pincode: Optional[str] = None      # the preview's pincode, so the row isn't blank
    # The places the preview compared (only sent for a doubtful pin), so
    # admin reviews exactly what the executive was offered.
    candidates: Optional[List[Dict[str, Any]]] = None

    @model_validator(mode="after")
    def _require_overridden_by_when_corrected(self):
        if self.corrected and not (self.overriddenBy or "").strip():
            raise ValueError("overriddenBy is required when corrected is true")
        return self


class SaveConsignmentsRequest(BaseModel):
    consignmentIds: Optional[List[str]] = None
    consignmentId: Optional[str] = None
    # Keyed by consignmentId. Only sent for consignments where the app already
    # has a confirmed point; those rows skip geocoding entirely.
    confirmedLocations: Optional[Dict[str, ConfirmedLocation]] = None


class RunSortingRequest(BaseModel):
    drsno: Optional[str] = Field(default=None)
    drsId: Optional[str] = Field(default=None, max_length=150, pattern=r"^[^/]+$")
    optimizationRunId: Optional[str] = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def _require_sheet_for_run(self):
        if self.optimizationRunId and not self.drsId:
            raise ValueError("An optimization run requires drsId")
        return self


class DeliveryPinGroupRequest(BaseModel):
    drsId: str = Field(min_length=1, max_length=150, pattern=r"^[^/]+$")


class ApplyDeliveryPinGroupRequest(DeliveryPinGroupRequest):
    reviewId: str = Field(pattern=r"^[0-9a-f]{24}$")
    pinId: str = Field(min_length=1, max_length=150)


class DeliveryLocation(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy: Optional[float] = Field(default=None, ge=0)


class NearbyVerifiedPinsRequest(DeliveryLocation):
    radiusMeters: Literal[500, 1000] = 500


class VerifiedPinSearchRequest(BaseModel):
    query: str = Field(min_length=3, max_length=160)
    pincode: str | None = Field(default=None, pattern=r"^\d{6}$")


class EditDeliveryPinGroupRequest(DeliveryPinGroupRequest):
    reviewId: str = Field(pattern=r"^[0-9a-f]{24}$")
    pinId: str | None = Field(default=None, min_length=1, max_length=150)
    verifiedCacheId: str | None = Field(default=None, min_length=1, max_length=150, pattern=r"^[^/]+$")
    location: DeliveryLocation | None = None

    @model_validator(mode="after")
    def _require_one_destination(self):
        if bool(self.pinId) == bool(self.location) or (self.verifiedCacheId and not self.location):
            raise ValueError("Select an existing pin or supply a destination location")
        return self


class RelocateDeliveryPinRequest(EditDeliveryPinGroupRequest):
    confirmSameEntrance: StrictBool = False
    sourcePinId: str | None = Field(default=None, min_length=1, max_length=150)
    selectedPinIds: list[Annotated[str, Field(min_length=1, max_length=150)]] | None = Field(default=None, min_length=2)

    @model_validator(mode="after")
    def _require_selection(self):
        ids = self.selectedPinIds
        if (ids is None) == (self.sourcePinId is None):
            raise ValueError("Choose a single pin to move or a set of pins to group")
        if ids is not None:
            if len(set(ids)) != len(ids) or any(not item.strip() for item in ids):
                raise ValueError("Select distinct planned pins")
            if self.pinId and self.pinId not in ids:
                raise ValueError("Keep a selected pin")
            if self.location and not self.verifiedCacheId and not self.confirmSameEntrance:
                raise ValueError("Confirm these parcels share the new entrance")
        return self


class SplitDeliveryPinRequest(DeliveryPinGroupRequest):
    reviewId: str = Field(pattern=r"^[0-9a-f]{24}$")
    sourcePinId: str = Field(min_length=1, max_length=150)
    parcelIds: list[Annotated[str, Field(min_length=1, max_length=150)]] = Field(min_length=1)
    location: DeliveryLocation


class PlannedPinReference(BaseModel):
    reviewId: str = Field(pattern=r"^[0-9a-f]{24}$")
    pinId: str = Field(min_length=1, max_length=150)


class StackDeliveryPinsRequest(DeliveryPinGroupRequest):
    destinationPinId: str = Field(min_length=1, max_length=150)
    pins: list[PlannedPinReference] = Field(min_length=2)
    confirmSameEntrance: StrictBool


class ChangeDeliveryVisitRequest(DeliveryPinGroupRequest):
    source: str = Field(pattern=r"^[0-9a-f]{24}$")
    destination: str | None = Field(default=None, pattern=r"^[0-9a-f]{24}$")
    parcelId: str | None = Field(default=None, min_length=1, max_length=150)
    confirmSameEntrance: StrictBool
    executiveId: str | None = Field(default=None, min_length=1)


class ReviewAddress(BaseModel):
    address: str = Field(min_length=1)
    fullAddress: str
    pincode: str = Field(pattern=r"^[1-9][0-9]{5}$")


class MatchReviewAddressesRequest(BaseModel):
    addresses: list[ReviewAddress] = Field(min_length=2, max_length=500)


class SavedPinLabel(BaseModel):
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)
    sharedSpelling: bool = False
    address: str = Field(min_length=1)
    normalized: str = Field(min_length=1)
    pincode: str = ""


class DuplicatePairsRequest(BaseModel):
    pairs: list[tuple[SavedPinLabel, SavedPinLabel]] = Field(min_length=1, max_length=250)


class ReviewDelivery(DeliveryLocation):
    consignmentId: str = Field(min_length=1, max_length=150, pattern=r"^[^/]+$")


class ReviewPinsRequest(BaseModel):
    deliveries: list[ReviewDelivery] = Field(min_length=1)
    checkNearby: bool = False
    # An admin has judged that a nearby verified pin is the same place. Allows reusing it when the match is only
    # "possible"; every other safety rule (owner, postcode, different gate or building) still applies.
    allowPossibleReuse: bool = False
    correction: DeliveryLocation | None = None


class ApplyReviewPinsRequest(ReviewPinsRequest):
    reuseRevision: str | None = Field(None, pattern=r"^[a-f0-9]{64}$")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    actor: str = Field(min_length=1)


class GeocodeCacheConfirmRequest(BaseModel):
    consignmentId: str = Field(min_length=1)
    deliveryLocation: DeliveryLocation
    actor: str = Field(min_length=1)


class GeocodeCacheCorrectRequest(BaseModel):
    consignmentId: str = Field(min_length=1)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    actor: str = Field(min_length=1)


class GeocodeCacheRestoreRequest(BaseModel):
    previous: Dict[str, Any]


class RoadPoint(BaseModel, extra="forbid"):
    latitude: float = Field(strict=True, ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(strict=True, ge=-180, le=180, allow_inf_nan=False)


class RoadTableRequest(BaseModel, extra="forbid"):
    points: list[RoadPoint] = Field(max_length=300)


class RoadLegRequest(BaseModel, extra="forbid"):
    origin: RoadPoint = Field(alias="from")
    to: RoadPoint
