"""Geocode cache audit: duplicates, stale data and weak verdicts (read-only).

Moved from scratch/cache_audit.py (8 Dec 2026, T8). `audit(entries)` is a pure
function over (doc_id, dict) pairs; `run_weekly()` reads geocode_cache once,
stores the headline counts in `geocode_cache_audits/<date>` and posts the
summary to the alert chat (POST /internal/cache-audit, Cloud Scheduler weekly).
scratch/cache_audit.py stays the local CLI and imports from here.
"""

import logging
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from app.db.geocache import distance_meters, normalize_address
from app.services.address_match import door_numbers, is_precise, loose_key, match_key

logger = logging.getLogger(__name__)

NEAR_METERS = 50
FAR_OBS_METERS = 150
ADDRESS_SUPPORT_METERS = 250
EXEC_SOURCES = {"exec_accepted", "exec_corrected", "executive_accepted", "executive_corrected"}
TIMESTAMP_FIELDS = ("created_at", "updated_at", "verified_at", "expire_at", "last_hit_at",
                    "unverified_at", "last_confirmed_at")


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _gap(a, b):
    return distance_meters(a.get("latitude"), a.get("longitude"), b.get("latitude"), b.get("longitude"))


def _usable_point(point):
    lat, lng = point.get("latitude"), point.get("longitude")
    return (_num(lat) and _num(lng) and abs(lat) <= 90 and abs(lng) <= 180
            and (lat != 0 or lng != 0))


def _pincode(d):
    if d.get("pincode"):
        return str(d["pincode"])
    found = re.findall(r"\b\d{6}\b", str(d.get("address_raw") or ""))
    return found[-1] if found else None


def audit(entries, now=None):
    """entries: list of (doc_id, dict). Pure function, no I/O."""
    now = now or datetime.now(timezone.utc)
    r = {"total": len(entries)}
    r["verified"] = sum(1 for _, d in entries if d.get("verified") is True)
    r["unverified"] = r["total"] - r["verified"]
    r["by_source"] = dict(Counter(str(d.get("source")) for _, d in entries))

    # 1. TTL: unverified entries more than a day past expire_at -> TTL policy not running.
    stale, string_ts = [], defaultdict(list)
    for i, d in entries:
        exp = d.get("expire_at")
        if not d.get("verified") and isinstance(exp, datetime) and exp < now - timedelta(days=1):
            stale.append(i)
        for f in TIMESTAMP_FIELDS:
            if isinstance(d.get(f), str):
                string_ts[f].append(i)
    r["unverified_past_expiry_1d"] = {"count": len(stale), "ids": stale[:50]}
    # 2. Restore bug: timestamps written back as ISO strings (TTL ignores string expire_at).
    r["timestamps_stored_as_strings"] = {f: {"count": len(v), "ids": v[:50]} for f, v in string_ts.items()}

    # 3. Exact-text duplicates and spellings owned by more than one entry.
    by_text, by_spelling = defaultdict(list), defaultdict(set)
    for i, d in entries:
        t = d.get("address_normalized") or ""
        if t:
            by_text[t].append(i)
            by_spelling[t].add(i)
        for v in d.get("address_normalized_variants") or []:
            by_spelling[v].add(i)
    r["same_text_in_several_entries"] = [
        {"text": t[:120], "ids": ids} for t, ids in by_text.items() if len(ids) > 1][:200]
    r["spelling_in_several_entries"] = [
        {"text": t[:120], "ids": sorted(ids)} for t, ids in by_spelling.items() if len(ids) > 1][:200]

    # 4. Normalizer drift: stored text no longer equals today's normalize_address().
    drift = [i for i, d in entries
             if d.get("address_normalized")
             and normalize_address(d["address_normalized"]) != d["address_normalized"]]
    r["normalizer_drift"] = {"count": len(drift), "ids": drift[:100]}

    # 5. Same Google place_id on several entries.
    by_place = defaultdict(list)
    for i, d in entries:
        if d.get("place_id"):
            by_place[d["place_id"]].append((i, d))
    groups = []
    for pid, members in by_place.items():
        if len(members) < 2:
            continue
        gaps = [_gap(a, b) for x, (_, a) in enumerate(members) for (_, b) in members[x + 1:]]
        gaps = [g for g in gaps if g is not None]
        groups.append({"place_id": pid, "ids": [m[0] for m in members],
                       "max_gap_m": round(max(gaps)) if gaps else None})
    r["same_place_id"] = {"groups": len(groups), "extra_entries": sum(len(g["ids"]) - 1 for g in groups),
                          "list": groups[:200]}

    # 6. Different text, same pincode, pins within 50 m (pairs only, no chaining).
    by_pin = defaultdict(list)
    for i, d in entries:
        if _num(d.get("latitude")) and _num(d.get("longitude")):
            by_pin[_pincode(d) or "none"].append((i, d))
    pairs = []
    for pin, members in by_pin.items():
        for x, (ia, a) in enumerate(members):
            for ib, b in members[x + 1:]:
                if (a.get("address_normalized") or "") == (b.get("address_normalized") or ""):
                    continue
                g = _gap(a, b)
                if g is not None and g <= NEAR_METERS:
                    pairs.append({"pincode": pin, "a": ia, "b": ib, "gap_m": round(g),
                                  "a_text": (a.get("address_normalized") or "")[:80],
                                  "b_text": (b.get("address_normalized") or "")[:80]})
    r["near_pairs_same_pincode"] = {"count": len(pairs), "list": pairs[:300]}

    # 7. Metadata wiped by an executive-confirmed save (place_id/locality gone).
    wiped = [i for i, d in entries
             if str(d.get("source")) in EXEC_SOURCES and not d.get("place_id") and not d.get("locality")]
    r["exec_source_without_google_metadata"] = {"count": len(wiped), "ids": wiped[:100]}
    r["no_pincode"] = sum(1 for _, d in entries if not _pincode(d))

    # 8. Over-merged entries: variants with conflicting door numbers.
    over = []
    for i, d in entries:
        spellings = [d.get("address_normalized") or ""] + list(d.get("address_normalized_variants") or [])
        doors = [door_numbers(loose_key(match_key(s))) for s in spellings if s]
        doors = [x for x in doors if x]
        conflict = any(not (a <= b or b <= a) for x, a in enumerate(doors) for b in doors[x + 1:])
        vague = [s for s in spellings if s and not is_precise(loose_key(match_key(s)))]
        if conflict or (vague and len(spellings) > 1):
            over.append({"id": i, "spellings": len(spellings), "door_conflict": conflict,
                         "road_level_spellings": len(vague), "verified": d.get("verified") is True})
    r["possible_over_merge"] = {"count": len(over), "list": over[:200]}

    # 9. Strength of 'verified': unique-DRS observations and how far they sit from the pin.
    weak, off, unsupported, no_history = [], [], [], []
    gaps_all = []
    for i, d in entries:
        if d.get("verified") is not True:
            continue
        obs = {}
        for o in d.get("observations") or []:
            if isinstance(o, dict) and o.get("drs_id") and _usable_point(o) and _usable_point(d):
                # Evidence belongs to this cache entry only. If a merge brought
                # in two observations from one DRS, count its nearest visit once.
                gap = _gap(d, o)
                obs[o["drs_id"]] = min(gap, obs.get(o["drs_id"], gap))
        if len(obs) < 2 and str(d.get("source")) in ("verified", "api", "drs_memo"):
            weak.append(i)
        gaps = list(obs.values())
        if not gaps:
            no_history.append(i)
        elif min(gaps) > ADDRESS_SUPPORT_METERS:
            unsupported.append({"id": i, "nearest_m": round(min(gaps)), "visits": len(gaps)})
        gaps_all.extend(gaps)
        if gaps and statistics.median(gaps) > FAR_OBS_METERS:
            off.append({"id": i, "median_obs_gap_m": round(statistics.median(gaps)), "visits": len(gaps)})
    r["verified_with_fewer_than_2_visits"] = {"count": len(weak), "ids": weak[:100]}
    r["verified_pin_far_from_its_deliveries"] = {"count": len(off), "list": off[:100]}
    r["verified_without_nearby_visit"] = {"count": len(unsupported), "list": unsupported}
    r["verified_without_visit_history"] = {"count": len(no_history), "ids": no_history}
    if gaps_all:
        gaps_all.sort()
        r["delivery_gap_to_verified_pin_m"] = {
            "n": len(gaps_all), "median": round(statistics.median(gaps_all)),
            "p90": round(gaps_all[int(0.9 * (len(gaps_all) - 1))])}
    r["open_suggested_pins"] = sum(1 for _, d in entries if d.get("suggested_pin"))

    # 10. T2: an area-only (road-level) address must not be verified by deliveries.
    road_level = [i for i, d in entries
                  if d.get("verified") is True and d.get("address_normalized")
                  and not is_precise(loose_key(match_key(d["address_normalized"])))]
    r["verified_road_level"] = {"count": len(road_level), "ids": road_level[:100]}
    r["sent_back_to_review"] = sum(
        1 for _, d in entries if d.get("unverified_reason") == "deliveries_far_from_pin")
    return r


def _reasons(r):
    """flagged id -> list of reasons, from the audit report."""
    why = defaultdict(list)
    for item in r["verified_without_nearby_visit"]["list"]:
        why[item["id"]].append(f"No linked visit within {ADDRESS_SUPPORT_METERS} m "
                               f"({item['visits']} DRS, nearest {item['nearest_m']} m)")
    for doc_id in r["verified_without_visit_history"]["ids"]:
        why[doc_id].append("No usable linked delivery GPS for comparison")
    for x in r["verified_pin_far_from_its_deliveries"]["list"]:
        why[x["id"]].append(f"deliveries median {x['median_obs_gap_m']} m from pin")
    for x in r["possible_over_merge"]["list"]:
        why[x["id"]].append(f"over-merge? {x['spellings']} spellings"
                            + (", door conflict" if x["door_conflict"] else "")
                            + (f", {x['road_level_spellings']} road-level" if x["road_level_spellings"] else ""))
    for x in r["spelling_in_several_entries"]:
        for i in x["ids"]:
            why[i].append("spelling shared with " + ",".join(j[:8] for j in x["ids"] if j != i))
    for x in r["same_place_id"]["list"]:
        for i in x["ids"]:
            why[i].append(f"same place_id as {len(x['ids']) - 1} other(s), gap {x['max_gap_m']} m")
    for x in r["near_pairs_same_pincode"]["list"]:
        why[x["a"]].append(f"{x['gap_m']} m from {x['b'][:8]}")
        why[x["b"]].append(f"{x['gap_m']} m from {x['a'][:8]}")
    return why


def review_rows(r, by_id):
    rows = []
    for i, reasons in _reasons(r).items():
        d = by_id.get(i) or {}
        obs = [o for o in d.get("observations") or [] if isinstance(o, dict)]
        rows.append({
            "id": i,
            "reasons": "; ".join(dict.fromkeys(reasons)),
            "address": str(d.get("address_raw") or d.get("address_normalized") or "")[:160],
            "verified": d.get("verified") is True,
            "source": d.get("source"),
            "verified_by": d.get("verified_by"),
            "latitude": d.get("latitude"),
            "longitude": d.get("longitude"),
            "place_id": d.get("place_id"),
            "types": ",".join(d.get("types") or []),
            "locality": d.get("locality"),
            "pincode": d.get("pincode"),
            "spellings": len(d.get("address_normalized_variants") or []),
            "drs_visits": len({o.get("drs_id") for o in obs if o.get("drs_id")}),
            "hit_count": d.get("hit_count"),
            "created_at": str(d.get("created_at") or ""),
            "updated_at": str(d.get("updated_at") or ""),
            "variants": " | ".join((d.get("address_normalized_variants") or [])[:15])[:600],
        })
    rows.sort(key=lambda x: (not x["verified"], x["address"]))
    return rows


def summary(r):
    lines = [
        f"entries {r['total']}  verified {r['verified']}  unverified {r['unverified']}",
        f"sources {r['by_source']}",
        f"unverified >1 day past expiry (TTL off?)   {r['unverified_past_expiry_1d']['count']}",
        f"timestamps stored as text (restore bug)    "
        f"{ {k: v['count'] for k, v in r['timestamps_stored_as_strings'].items()} }",
        f"same text in several entries               {len(r['same_text_in_several_entries'])}",
        f"spelling owned by several entries          {len(r['spelling_in_several_entries'])}",
        f"normalizer drift                           {r['normalizer_drift']['count']}",
        f"same place_id groups / extra entries       {r['same_place_id']['groups']} / {r['same_place_id']['extra_entries']}",
        f"near pairs (<=50 m, same pincode)          {r['near_pairs_same_pincode']['count']}",
        f"exec-sourced entries without metadata      {r['exec_source_without_google_metadata']['count']}",
        f"entries without pincode                    {r['no_pincode']}",
        f"possible over-merged entries               {r['possible_over_merge']['count']}",
        f"verified with <2 DRS visits                {r['verified_with_fewer_than_2_visits']['count']}",
        f"verified pin >150 m from its deliveries    {r['verified_pin_far_from_its_deliveries']['count']}",
        f"verified with visits but none within {ADDRESS_SUPPORT_METERS} m  {r['verified_without_nearby_visit']['count']}",
        f"verified without comparable GPS            {r['verified_without_visit_history']['count']}",
        f"delivery gap to verified pin               {r.get('delivery_gap_to_verified_pin_m')}",
        f"open suggested pins                        {r['open_suggested_pins']}",
        f"verified road-level (area-only) entries    {r['verified_road_level']['count']}",
        f"sent back to review (far deliveries)       {r['sent_back_to_review']}",
    ]
    return "\n".join(lines)


# ---- weekly run -------------------------------------------------------------

AUDIT_HISTORY_COLLECTION = "geocode_cache_audits"
P90_ALERT_METERS = 200
IST = timezone(timedelta(hours=5, minutes=30))


def headline(r):
    """The counts kept per run and compared week to week."""
    gap = r.get("delivery_gap_to_verified_pin_m") or {}
    return {
        "total": r["total"],
        "verified": r["verified"],
        "spellings_shared": len(r["spelling_in_several_entries"]),
        "exec_without_metadata": r["exec_source_without_google_metadata"]["count"],
        "verified_road_level": r["verified_road_level"]["count"],
        "verified_without_nearby_visit": r["verified_without_nearby_visit"]["count"],
        "verified_without_visit_history": r["verified_without_visit_history"]["count"],
        "near_pairs": r["near_pairs_same_pincode"]["count"],
        "timestamps_as_text": sum(v["count"] for v in r["timestamps_stored_as_strings"].values()),
        "delivery_p90_m": gap.get("p90"),
        "delivery_median_m": gap.get("median"),
    }


def alert_reasons(current, previous=None):
    """Why this week's numbers need a person; [] when they don't."""
    reasons = []
    if current.get("verified_without_nearby_visit"):
        reasons.append(f"{current['verified_without_nearby_visit']} verified pin(s) have linked "
                       f"deliveries but none within {ADDRESS_SUPPORT_METERS} m")
    if current["spellings_shared"] > 0:
        reasons.append(f"{current['spellings_shared']} spelling(s) belong to several entries")
    if previous and current["exec_without_metadata"] > (previous.get("exec_without_metadata") or 0):
        reasons.append("exec-sourced entries without Google data grew "
                       f"{previous.get('exec_without_metadata')} -> {current['exec_without_metadata']}")
    if current["verified_road_level"] > 0:
        reasons.append(f"{current['verified_road_level']} area-only address(es) are verified")
    if (current["delivery_p90_m"] or 0) > P90_ALERT_METERS:
        reasons.append(f"delivery-to-pin p90 is {current['delivery_p90_m']} m (limit {P90_ALERT_METERS} m)")
    return reasons


def _previous_headline(history, today_id):
    """Latest stored run before today, or None."""
    best = None
    for doc in history.stream():
        if doc.id < today_id and (best is None or doc.id > best.id):
            best = doc
    return (best.to_dict() or {}).get("headline") if best else None


def run_weekly(fs_client=None, send=None, now=None):
    """Read geocode_cache once, store the headline, post the summary.

    Returns {"status": "ok" | "alert", "reasons": [...], "headline": {...}}.
    """
    from app.db.clients import get_fs_client
    from app.services import alerts

    fs_client = fs_client or get_fs_client()
    send = send or alerts.send_alert
    now = now or datetime.now(timezone.utc)
    entries = [(doc.id, doc.to_dict() or {}) for doc in fs_client.collection("geocode_cache").stream()]
    report = audit(entries, now=now)
    current = headline(report)

    history = fs_client.collection(AUDIT_HISTORY_COLLECTION)
    today_id = now.astimezone(IST).strftime("%Y-%m-%d")
    try:
        previous = _previous_headline(history, today_id)
    except Exception:
        logger.exception("Cache audit: could not read last week's run")
        previous = None
    reasons = alert_reasons(current, previous)
    try:
        history.document(today_id).set({"run_at": now, "headline": current, "reasons": reasons})
    except Exception:
        logger.exception("Cache audit: could not store this run")

    status = "alert" if reasons else "ok"
    title = ("Geocode cache audit NEEDS A LOOK: " + "; ".join(reasons)) if reasons \
        else "Geocode cache audit OK"
    send(f"cache_audit_{status}", f"{title}\n```\n{summary(report)}\n```", force=True)
    return {"status": status, "reasons": reasons, "headline": current, "previous": previous}
