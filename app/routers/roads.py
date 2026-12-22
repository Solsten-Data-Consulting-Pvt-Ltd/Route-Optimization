"""Internal calls authenticated by Cloud Run IAM (private invoker only)."""
import threading
import time

from fastapi import APIRouter, HTTPException

from app.schemas import RoadLegRequest, RoadTableRequest
from app.services import osrm

router = APIRouter(prefix="/internal", include_in_schema=False)
_slots = threading.BoundedSemaphore(4)


def _run(operation):
    if not _slots.acquire(blocking=False):
        raise HTTPException(503, "Routing busy")
    try:
        deadline = time.monotonic() + 12
        result = operation(deadline)
        if time.monotonic() > deadline:
            raise TimeoutError
        return result
    except TimeoutError:
        raise HTTPException(504, "Routing timed out") from None
    except osrm.OsrmError:
        raise HTTPException(503, "Routing unavailable") from None
    finally:
        _slots.release()


@router.post("/road-table")
def road_table(body: RoadTableRequest):
    points = [(p.latitude, p.longitude) for p in body.points]
    if len(points) < 2:
        return {"distancesMeters": [[0]] if points else [], "snapMeters": [None] * len(points)}
    distances, snaps, _ = _run(lambda deadline: osrm.table(points, deadline=deadline))
    return {"distancesMeters": distances, "snapMeters": snaps}


@router.post("/road-leg")
def road_leg(body: RoadLegRequest):
    points = [(p.latitude, p.longitude) for p in (body.origin, body.to)]
    return _run(lambda deadline: osrm.leg(points, deadline))
