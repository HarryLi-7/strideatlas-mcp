"""Bounded, read-only reports. No local ledger or cross-request cache."""
from datetime import date as Date, timedelta
from math import fsum

from . import snapshot as s


def _days(start, end):
    n = (end - start).days + 1
    if not 1 <= n <= 31:
        raise ValueError("Expected 1–31 days")
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def running(api, start, end):
    days = _days(start, end)
    rows = api.get_activities_by_date(days[0], days[-1])
    if not isinstance(rows, list):
        raise ValueError("Invalid activity list")
    distances = {day: [] for day in days}
    seen = set()
    invalid = 0
    for row in rows:
        if not isinstance(row, dict):
            invalid += 1
            continue
        key = s._activity_key(row)
        if key in seen:
            continue
        seen.add(key)
        parsed = s._parse_activity(row)
        local = s._text(row.get("startTimeLocal"))
        day = s._optional_day(local[:10]) if local else None
        if not day and parsed["start_dt"]:
            day = parsed["start_dt"].date().isoformat()
        if not day or not (parsed["item"]["type_key"] or parsed["item"]["parent_type_id"]):
            invalid += 1
        elif day in distances and parsed["is_running"]:
            distances[day].append(parsed["distance_m"])

    def totals(values):
        valid = [v for v in values if v is not None and v >= 0]
        return {"runs": len(values), "missing_distances": len(values) - len(valid),
                "distance_m": fsum(valid) if len(valid) == len(values) and not invalid else None}

    overall = totals([v for values in distances.values() for v in values])
    metres = overall["distance_m"]
    return {"status": "partial" if metres is None else "ok", **overall,
            "distance_km": round(metres / 1000, 2) if metres is not None else None,
            "unclassified": invalid, "start_date": days[0], "end_date": days[-1],
            "daily": [{"date": d, **totals(v)} for d, v in distances.items() if v]}


def wellness(api, start, end):
    days = _days(start, end)
    runner = s._Runner(api)
    rows = {d: {"date": d} for d in days}
    data = {}
    for field, fn, key in (
        ("sleep_seconds", s._build_sleep_trend, "total_sleep_seconds"),
        ("night_hrv_ms", s._build_hrv_trend, "last_night_avg_ms"),
    ):
        section = fn(runner, days[0], days[-1])
        by_date = {r["date"]: r[key] for r in section["rows"]}
        for d in days:
            rows[d][field] = by_date.get(d)
        values = [v for v in by_date.values() if v is not None]
        data[field] = {"valid_days": len(values), "mean": round(fsum(values) / len(values), 2)
                       if values else None, "status": section["status"]}
        if section.get("error_type"):
            data[field]["error_type"] = section["error_type"]
    counts = [v["valid_days"] for v in data.values()]
    status = "ok" if min(counts) == len(days) else "partial" if max(counts) else "missing"
    if runner.abort_reason or (not max(counts) and any("error_type" in v for v in data.values())):
        status = "error"
    return {"status": status, "summary": data, "daily": list(rows.values()),
            "request_count": len(runner.requests)}


def mileage(api, include_retired):
    gear = api.get_gear(str(api.profile_id))
    if not isinstance(gear, list):
        raise ValueError("Invalid inventory")
    shoes = []
    seen = set()
    runner = s._Runner(api)
    skipped = 0
    for item in gear:
        if not isinstance(item, dict) or not item.get("gearTypeName"):
            skipped += 1
            continue
        if item["gearTypeName"].lower() not in ("shoes", "shoe"):
            continue
        status = (item.get("gearStatusName") or "").lower()
        if status not in ("active", "retired"):
            skipped += 1
            continue
        if not include_retired and status != "active":
            continue
        uid = s._text(item.get("uuid"))
        if uid and uid in seen:
            continue
        seen.add(uid)
        row = {"name": item.get("displayName") or item.get("customMakeModel"),
               "state": status, "distance_km": None}
        shoes.append(row)
        if not uid or len(runner.requests) >= 20:
            row["reason"] = "missing_uuid" if not uid else "request_limit"
            continue
        stats, err = runner.call("get_gear_stats", uid)
        metres = s._num(stats.get("totalDistance")) if isinstance(stats, dict) else None
        if metres is not None and metres >= 0:
            row["distance_km"] = round(metres / 1000, 3)
        else:
            row["reason"] = (err or {}).get("error_type") or (err or {}).get("reason") or "missing"
    complete = not skipped and all(r["distance_km"] is not None for r in shoes)
    return {"status": "ok" if complete else "partial", "count": len(shoes),
            "unclassified": skipped, "shoes": shoes, "request_count": 1 + len(runner.requests)}


def coach(api, day):
    query = ('query { trainingPlanScalar(calendarDate: "%s", lang: "en-US", '
             'firstDayOfWeek: "monday") }') % day.isoformat()
    result = api.query_garmin_graphql({"query": query})
    if result.get("errors"):
        raise ValueError("Coach query failed")
    plan = result["data"]["trainingPlanScalar"] or {}
    return [{"name": row.get("planName"), "workouts": row.get("workoutScheduleSummaries", [])}
            for row in plan.get("trainingPlanWorkoutScheduleDTOS", [])]


def training_day(api, day):
    key = day.isoformat()
    entries = api.get_scheduled_workouts(day.year, day.month)["calendarItems"]
    calendar = [{"type": x.get("itemType"), "title": x.get("title")}
                for x in entries if x.get("date") == key]
    result = {"date": key, "calendar": calendar, "coach": None, "status": "ok"}
    try:
        result["coach"] = [
            {"plan": plan["name"], "title": x.get("workoutName"),
             "duration_seconds": x.get("estimatedDurationInSecs")}
            for plan in coach(api, day) for x in plan["workouts"]
            if (s._text(x.get("scheduleDate")) or "")[:10] == key]
    except Exception as exc:
        result.update(status="partial", coach_error=s._classify_error(exc)[0])
    return result


def register(reads, client):
    @reads.tool()
    def get_running_totals(start_date: Date, end_date: Date):
        """周/月跑量。Running count and distance by local date, inclusive 1–31 days.
        For nested ranges query once; sum daily metres before rounding. Missing days
        mean no runs only if status=ok. Includes running subtypes, excludes walks."""
        return running(client(), start_date, end_date)

    @reads.tool()
    def get_wellness_trend(start_date: Date, end_date: Date):
        """多日睡眠与 HRV。Daily sleep seconds and overnight HRV in ms, inclusive
        1–31 days. Means exclude missing values. Prefer over repeated single-day calls."""
        return wellness(client(), start_date, end_date)

    @reads.tool()
    def get_shoe_mileage(include_retired: bool = False):
        """跑鞋累计里程。All associated activities per shoe, active by default.
        Up to 20 stats lookups; partial means ranking is uncertain. Do not scan activity history."""
        return mileage(client(), include_retired)

    @reads.tool()
    def get_training_day(calendar_date: Date):
        """某日训练日历和教练计划。One date, two sources that may overlap; don't count twice.
        For saved templates use get_workouts. Schedules don't confirm watch delivery."""
        return training_day(client(), calendar_date)
