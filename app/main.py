import logging

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware

from app.routers import api_router
from app.services import alerts, osrm

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(title="Route Optimization", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(api_router)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/osrm")
def health_osrm(response: Response, notify: bool = False):
    """Daily OSRM check (Cloud Scheduler, 07:00 IST). 200 = ok (or OSRM off),
    503 = failed - and a failure also goes to the Google Chat space. With
    ?notify=true an OK result is posted to the space too, so a missing
    morning message means the check itself did not run."""
    sample = None
    try:
        from app import config
        from app.db.firestore import sample_recent_routing_points

        sample = sample_recent_routing_points(config.OSRM_HEALTH_SAMPLE_POINTS,
                                              config.OSRM_HEALTH_SAMPLE_POOL)
    except Exception:
        # No sample (Firestore hiccup, empty collection): the fixed-route check still runs.
        logging.getLogger(__name__).exception("OSRM health check: could not pick sample stops")
    result = osrm.health_check(sample_points=sample)
    if result["status"] == "failed":
        response.status_code = 503
        alerts.send_alert("osrm_health_failed",
                          f"OSRM health check FAILED: {result['detail']}. "
                          "Fix before DRS creation starts.", force=True)
    elif result["status"] == "ok" and notify:
        alerts.send_alert("osrm_health_ok",
                          f"OSRM health check OK (test route {result['test_route_m']} m, "
                          f"{result['ms']} ms).", force=True)
    return result


@app.post("/internal/cache-audit")
def internal_cache_audit():
    """Weekly geocode-cache audit (Cloud Scheduler, Monday 09:10 IST). Reads
    geocode_cache once and posts the summary to the Google Chat space; an
    alert when spellings are shared, area-only addresses are verified,
    exec-sourced entries without Google data grew, or the delivery p90 is
    above 200 m. Read-only apart from its own geocode_cache_audits/<date>."""
    from app.services import cache_audit

    return cache_audit.run_weekly()
