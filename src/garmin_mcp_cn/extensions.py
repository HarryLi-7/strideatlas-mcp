import json
from typing import Literal
from mcp.types import ToolAnnotations
from .original import GARMIN_ROOT, archive_original, sha, store
from .workouts import classify_error, manage
from .health import archive_daily_health


def register_archives(app, api):
    annotations = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
    @app.tool(annotations=annotations, structured_output=False)
    def archive_activity_original(activity_id: int) -> str:
        """Download and safely archive a complete Garmin activity original ZIP."""
        try:
            if activity_id <= 0:
                raise ValueError("activity ID must be positive")
            from garminconnect import Garmin

            raw = api.download_activity(
                activity_id, dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL
            )
            if not raw:
                return json.dumps({"status": "error", "reason": "empty response"})
            return json.dumps(archive_original(activity_id, bytes(raw)), ensure_ascii=False)
        except Exception as exc:
            info = classify_error(exc)
            return json.dumps(
                {"status": "error", "exception": type(exc).__name__, **info},
                ensure_ascii=False,
            )

    @app.tool(annotations=annotations, structured_output=False)
    def save_activity_raw(activity_id: int, dataset: str) -> str:
        """Save an uncurated activity API JSON response without overwriting existing data."""
        try:
            if activity_id <= 0:
                raise ValueError("activity ID must be positive")
            client = api
            methods = {
                "summary": "get_activity",
                "splits": "get_activity_splits",
                "details": "get_activity_details",
                "gear": "get_activity_gear",
                "exercise_sets": "get_activity_exercise_sets",
                "typed_splits": "get_activity_typed_splits",
                "split_summaries": "get_activity_split_summaries",
                "weather": "get_activity_weather",
                "hr_zones": "get_activity_hr_in_timezones",
            }
            if dataset not in methods:
                return json.dumps(
                    {"status": "error", "reason": "unsupported dataset", "allowed": list(methods)}
                )
            kwargs = {"maxchart": 20000, "maxpoly": 4000} if dataset == "details" else {}
            result = getattr(client, methods[dataset])(activity_id, **kwargs)
            data = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False).encode()
            path, action = store(
                GARMIN_ROOT / "MCP原始数据" / str(activity_id) / f"{dataset}-{sha(data)}.json",
                data,
                GARMIN_ROOT,
            )
            return json.dumps(
                {
                    "status": "ok",
                    "activity_id": activity_id,
                    "dataset": dataset,
                    "bytes": len(data),
                    "sha256": sha(data),
                    "path": str(path),
                    "action": action,
                    "details_chart_max_requested": 20000 if dataset == "details" else None,
                },
                ensure_ascii=False,
            )
        except Exception as exc:
            info = classify_error(exc)
            return json.dumps(
                {"status": "error", "exception": type(exc).__name__, **info},
                ensure_ascii=False,
            )

    @app.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=True,
        ),
        structured_output=False,
    )
    def archive_daily_health_history(start_date: str, end_date: str) -> str:
        """Manually archive registered date-scoped Garmin health API JSON; maximum 31 days."""
        try:
            return json.dumps(
                archive_daily_health(
                    api, start_date, end_date
                ),
                ensure_ascii=False,
            )
        except Exception as exc:
            info = classify_error(exc)
            return json.dumps(
                {"status": "error", "exception": type(exc).__name__, **info},
                ensure_ascii=False,
            )



def register_workouts(app, api):
    @app.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=True,
        ),
        structured_output=False,
    )
    def manage_custom_workout(
        action: Literal["inspect", "reconcile", "create", "update", "send", "delete"],
        workout_id: int = 0,
        spec: dict | None = None,
        send: bool = False,
        dry_run: bool = True,
        operation_id: str = "",
    ) -> str:
        """Manage only project-registered custom running workouts."""
        try:
            return json.dumps(
                manage(
                    api,
                    action,
                    workout_id,
                    spec,
                    send,
                    dry_run,
                    operation_id,
                ),
                ensure_ascii=False,
            )
        except Exception as exc:
            if isinstance(exc, ValueError):
                return json.dumps(
                    {"status": "rejected", "error_type": "ValueError",
                     "reason": "Check workout parameters, registration and operation ID."},
                    ensure_ascii=False,
                )
            info = classify_error(exc)
            return json.dumps(
                {"status": "rejected", "exception": type(exc).__name__, **info},
                ensure_ascii=False,
            )
