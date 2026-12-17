from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, model_validator


class GeocodePreviewRequest(BaseModel):
    receiverName: Optional[str] = None
    receiverAddress: str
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
    sourcePinId: str = Field(min_length=1, max_length=150)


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
