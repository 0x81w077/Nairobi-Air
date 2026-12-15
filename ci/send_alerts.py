#!/usr/bin/env python3
# Nairobi Air email alerts. Dry-run is the default; never log PII or secrets.
from __future__ import annotations

import html
import json
import math
import os
import re
from collections import Counter
from email.utils import parseaddr
import sys
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
NAIROBI = ZoneInfo("Africa/Nairobi")
EARTH_RADIUS_KM = 6371.0088
MAX_RADIUS_KM = 6.0
MAX_EMAILS_PER_RUN = 100
THRESHOLDS = {"usg": 101, "unhealthy": 151, "very_unhealthy": 201}
REQUIRED_ENV = ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "RESEND_API_KEY", "ALERTS_FROM")
ALERTS_USER_AGENT = "NaiAir-Alerts/1.0 (+https://naiair.co.ke)"


class ApiError(Exception):
    pass


def finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return EARTH_RADIUS_KM * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))


def _station_point(station: dict[str, Any], lat: float, lon: float) -> tuple[float, str] | None:
    station_lat, station_lon = finite_number(station.get("lat")), finite_number(station.get("lon"))
    if station_lat is None or station_lon is None:
        return None
    distance = haversine_km(lat, lon, station_lat, station_lon)
    if distance > MAX_RADIUS_KM:
        return None
    return distance, str(station.get("site_name") or station.get("id") or "Nearest station")


def current_estimate(place: dict[str, Any], stations: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    lat, lon = finite_number(place.get("lat")), finite_number(place.get("lon"))
    if lat is None or lon is None:
        return None
    candidates: list[tuple[float, float, str]] = []
    for station in stations:
        if station.get("status") != "online" or "qc" in station:
            continue
        now = station.get("now")
        aqi = finite_number(now.get("aqi")) if isinstance(now, dict) else None
        point = _station_point(station, lat, lon)
        if aqi is not None and point is not None:
            candidates.append((point[0], aqi, point[1]))
    if not candidates:
        return None
    nearest = min(candidates, key=lambda item: item[0])
    if nearest[0] < 1e-9:
        estimate = nearest[1]
    else:
        weighted = [(1.0 / (distance * distance), aqi) for distance, aqi, _ in candidates]
        estimate = sum(weight * aqi for weight, aqi in weighted) / sum(weight for weight, _ in weighted)
    return {"aqi": estimate, "station": nearest[2], "distance_km": nearest[0]}


def tomorrow_estimate(place: dict[str, Any], stations: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    lat, lon = finite_number(place.get("lat")), finite_number(place.get("lon"))
    if lat is None or lon is None:
        return None
    candidates: list[tuple[float, float, str]] = []
    for station in stations:
        tomorrow = station.get("tomorrow")
        aqi = finite_number(tomorrow.get("aqi")) if isinstance(tomorrow, dict) else None
        point = _station_point(station, lat, lon)
        if aqi is not None and point is not None:
            candidates.append((point[0], aqi, point[1]))
    if not candidates:
        return None
    distance, aqi, name = min(candidates, key=lambda item: item[0])
    return {"aqi": aqi, "station": name, "distance_km": distance}


def category_for_aqi(aqi: float) -> str:
    if aqi <= 50:
        return "Good"
    if aqi <= 100:
        return "Moderate"
    if aqi <= 150:
        return "Unhealthy for Sensitive Groups"
    if aqi <= 200:
        return "Unhealthy"
    if aqi <= 300:
        return "Very Unhealthy"
    return "Hazardous"


def threshold_value(threshold: Any) -> int | None:
    return THRESHOLDS.get(str(threshold or "").strip().lower())


def effective_threshold(threshold: Any, email: str, allowlist: set[str] | None,
                        test_min_aqi: Any) -> float | int | None:
    normal = threshold_value(threshold)
    test_value = finite_number(test_min_aqi)
    if allowlist and email.casefold() in allowlist and test_value is not None:
        return test_value
    return normal


def _max_label(value: float | None) -> str:
    if value is None:
        return "none"
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


def _summary_metrics(counts: dict[str, Any]) -> str:
    cohorts = counts["users_by_threshold"]
    return (f"places_with_estimate={counts['places_with_estimate']} "
            f"max_current_aqi={_max_label(counts['max_current_aqi'])} "
            f"max_tomorrow_aqi={_max_label(counts['max_tomorrow_aqi'])} "
            f"users_by_threshold=usg={cohorts['usg']} unhealthy={cohorts['unhealthy']} "
            f"very_unhealthy={cohorts['very_unhealthy']}")


def _format_send_error_codes(codes: dict[str, int]) -> str:
    return ",".join(f"{code} x{count}" for code, count in sorted(codes.items())) or "none"


_STAGE_FAILED = object()


def _run_stage(stage: str, action: Any, errors: Counter[str], out: Any) -> Any:
    try:
        return action()
    except Exception as error:
        errors[stage] += 1
        status = getattr(error, "code", None)
        cause = error.__cause__
        while status is None and cause is not None:
            status = getattr(cause, "code", None)
            cause = cause.__cause__
        if not isinstance(status, int):
            status = "none"
        print(f"run_error stage={stage} error={type(error).__name__} status={status}", file=out)
        return _STAGE_FAILED


def _format_stage_errors(errors: Counter[str]) -> str:
    order = ("load_stats", "fetch_alert_prefs", "fetch_saved_places", "fetch_auth_user",
             "estimate", "build_email", "send_email", "write_alert_log")
    return ",".join(f"{stage}:{errors[stage]}" for stage in order if errors[stage]) or "none"


def _format_alert_summary(counts: dict[str, Any], dry_run: bool,
                          candidate_users: int = 0, run_errors: str | None = None) -> str:
    cohorts = counts.get("users_by_threshold")
    if not isinstance(cohorts, dict):
        cohorts = {}
    metrics = (f"places_with_estimate={counts.get('places_with_estimate', 0)} "
               f"max_current_aqi={_max_label(counts.get('max_current_aqi'))} "
               f"max_tomorrow_aqi={_max_label(counts.get('max_tomorrow_aqi'))} "
               f"users_by_threshold=usg={cohorts.get('usg', 0)} "
               f"unhealthy={cohorts.get('unhealthy', 0)} "
               f"very_unhealthy={cohorts.get('very_unhealthy', 0)}")
    stage_errors = str(run_errors if run_errors is not None
                       else counts.get("run_errors_by_stage", "none"))
    if dry_run:
        return (f"dry_run: preferences={counts.get('preferences', 0)} places={counts.get('places', 0)} "
                f"alerts={counts.get('alerts', 0)} unconfirmed={counts.get('unconfirmed', 0)} "
                f"missing_email={counts.get('missing_email', 0)} missing_token={counts.get('missing_token', 0)} "
                f"duplicates={counts.get('duplicates', 0)} capped={counts.get('capped', 0)} "
                f"candidate_users={candidate_users} {metrics} run_errors_by_stage={stage_errors}")
    codes = counts.get("send_error_codes", Counter())
    code_summary = (_format_send_error_codes(codes) if isinstance(codes, dict) else str(codes))
    return (f"alerts: preferences={counts.get('preferences', 0)} places={counts.get('places', 0)} "
            f"alerts={counts.get('alerts', 0)} sent={counts.get('sent', 0)} "
            f"accepted_alerts={counts.get('accepted_alerts', 0)} send_errors={counts.get('send_errors', 0)} "
            f"log_errors={counts.get('log_errors', 0)} send_error_codes={code_summary} "
            f"unconfirmed={counts.get('unconfirmed', 0)} missing_email={counts.get('missing_email', 0)} "
            f"missing_token={counts.get('missing_token', 0)} duplicates={counts.get('duplicates', 0)} "
            f"capped={counts.get('capped', 0)} {metrics} run_errors_by_stage={stage_errors}")


def _exception_status(error: Exception) -> int | str:
    current: BaseException | None = error
    while current is not None:
        status = getattr(current, "code", None)
        if isinstance(status, int):
            return status
        current = current.__cause__
    return "none"


def is_quiet_hours(now: datetime) -> bool:
    local = now.astimezone(NAIROBI)
    return not (6 <= local.hour < 21)


def parse_generated_at(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def data_is_stale(generated_at: Any, now: datetime, max_age: timedelta = timedelta(hours=3)) -> bool:
    generated = parse_generated_at(generated_at)
    return generated is None or now.astimezone(timezone.utc) - generated > max_age


def alert_key(place_key: Any, kind: str, local_date: date | str) -> tuple[str, str, str]:
    day = local_date.isoformat() if isinstance(local_date, date) else str(local_date)
    return str(place_key), kind, day


def is_duplicate_alert(existing: Iterable[dict[str, Any]], place_key: Any, kind: str,
                       local_date: date | str) -> bool:
    wanted = alert_key(place_key, kind, local_date)
    return any(alert_key(row.get("place_key"), str(row.get("kind", "")),
                         str(row.get("local_date", ""))) == wanted for row in existing)


def alerts_for_place(place: dict[str, Any], stations: Iterable[dict[str, Any]], threshold: int,
                     existing: Iterable[dict[str, Any]], local_date: date) -> list[dict[str, Any]]:
    station_rows, existing_rows = list(stations), list(existing)
    place_key = str(place.get("id", ""))
    results = []
    for kind, metric in (("current", current_estimate(place, station_rows)),
                         ("forecast", tomorrow_estimate(place, station_rows))):
        if metric is None or metric["aqi"] < threshold:
            continue
        if is_duplicate_alert(existing_rows, place_key, kind, local_date):
            continue
        results.append({
            "place_key": place_key,
            "place_name": str(place.get("name") or "Saved place"),
            "kind": kind,
            "aqi": metric["aqi"],
            "category": category_for_aqi(metric["aqi"]),
            "station": metric["station"],
            "distance_km": metric["distance_km"],
        })
    return results


def build_supabase_headers(service_key: str) -> dict[str, str]:
    headers = {"apikey": service_key, "Accept": "application/json",
               "User-Agent": ALERTS_USER_AGENT}
    if not service_key.startswith("sb_secret_"):
        headers["Authorization"] = "Bearer " + service_key
    return headers


class SupabaseAPI:
    def __init__(self, base_url: str, service_key: str, timeout: int = 20):
        self.base_url, self.service_key, self.timeout = base_url.rstrip("/"), service_key, timeout

    def request_json(self, method: str, path: str, query: dict[str, str] | None = None,
                     payload: Any = None, prefer: str | None = None) -> Any:
        url = self.base_url + path
        if query:
            url += "?" + urlencode(query)
        headers = build_supabase_headers(self.service_key)
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if prefer:
            headers["Prefer"] = prefer
        request = Request(url, data=body, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except (HTTPError, URLError, TimeoutError, OSError) as error:
            raise ApiError("Supabase request failed") from error
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ApiError("Supabase returned invalid JSON") from error

    def alert_preferences(self) -> list[dict[str, Any]]:
        result = self.request_json("GET", "/rest/v1/alert_prefs", {
            "enabled": "eq.true", "channel": "eq.email", "select": "*"})
        return result if isinstance(result, list) else []

    def user(self, user_id: str) -> dict[str, Any]:
        result = self.request_json("GET", "/auth/v1/admin/users/" + quote(user_id, safe=""))
        if isinstance(result, dict) and isinstance(result.get("user"), dict):
            result = result["user"]
        return result if isinstance(result, dict) else {}

    def saved_places(self, user_id: str) -> list[dict[str, Any]]:
        result = self.request_json("GET", "/rest/v1/saved_places", {
            "user_id": "eq." + user_id, "select": "*"})
        return result if isinstance(result, list) else []

    def alert_log(self, user_id: str, local_date: date) -> list[dict[str, Any]]:
        result = self.request_json("GET", "/rest/v1/alert_log", {
            "user_id": "eq." + user_id, "local_date": "eq." + local_date.isoformat(),
            "select": "place_key,kind,local_date"})
        return result if isinstance(result, list) else []

    def insert_alert_log(self, rows: list[dict[str, Any]]) -> None:
        if rows:
            self.request_json("POST", "/rest/v1/alert_log", payload=rows, prefer="return=minimal")


class ResendAPI:
    def __init__(self, api_key: str, timeout: int = 20):
        self.api_key, self.timeout = api_key, timeout
        self.last_error_code: str | None = None

    def send(self, from_address: str, to_address: str, subject: str, text: str,
             html_body: str, unsubscribe_url: str) -> bool:
        self.last_error_code = None
        payload = {
            "from": from_address, "to": [to_address], "subject": subject,
            "text": text, "html": html_body,
            "headers": {"List-Unsubscribe": "<" + unsubscribe_url + ">",
                        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
        }
        request = Request("https://api.resend.com/emails",
                          data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
                          headers={"Authorization": "Bearer " + self.api_key,
                                   "Content-Type": "application/json",
                                   "Accept": "application/json",
                                   "User-Agent": ALERTS_USER_AGENT}, method="POST")
        try:
            with urlopen(request, timeout=self.timeout) as response:
                success = 200 <= response.status < 300
                if not success:
                    self.last_error_code = f"{response.status}:unknown"
                return success
        except HTTPError as error:
            name = "unknown"
            message = "unknown"
            raw_body = b""
            try:
                raw_body = error.read()
                payload = json.loads(raw_body.decode("utf-8"))
                if isinstance(payload, dict):
                    if isinstance(payload.get("name"), str):
                        name = payload["name"]
                    if isinstance(payload.get("message"), str):
                        message = payload["message"]
                else:
                    name, message = "invalid_json_shape", ""
            except (UnicodeDecodeError, json.JSONDecodeError, OSError):
                if not raw_body:
                    name, message = "empty_body", ""
                elif raw_body.lstrip().startswith(b"<"):
                    name, message = "html_body", ""
                else:
                    name, message = "non_json_body", ""
            token = parse_qs(urlsplit(unsubscribe_url).query).get("token", [""])[0]
            sensitive_values = (self.api_key, unsubscribe_url)
            for sensitive_value in sensitive_values:
                if sensitive_value:
                    name = name.replace(sensitive_value, "[redacted]")
                    message = message.replace(sensitive_value, "[redacted]")
            if token:
                for token_value in {token, quote(token, safe="")}:
                    token_pattern = rf"(?<!\w){re.escape(token_value)}(?!\w)"
                    name = re.sub(token_pattern, "[redacted]", name)
                    message = re.sub(token_pattern, "[redacted]", message)
            headers = getattr(error, "headers", None) or getattr(error, "hdrs", None)
            cf_ray_hint = ":cf_ray_present=true" if headers and headers.get("cf-ray") else ""
            detail = f"{name}:{message[:120]}" if message else name
            self.last_error_code = f"{error.code}:{detail}{cf_ray_hint}"
            return False
        except (URLError, TimeoutError, OSError) as error:
            self.last_error_code = f"network:{type(error).__name__}"
            return False


def build_unsubscribe_url(supabase_url: str, token: str) -> str:
    return supabase_url.rstrip("/") + "/functions/v1/unsubscribe?" + urlencode({"token": token})


def render_email(items: list[dict[str, Any]], app_url: str,
                 unsubscribe_url: str) -> tuple[str, str]:
    lines = ["Nairobi air quality alert", ""]
    html_items = []
    for item in items:
        label = "Forecast" if item["kind"] == "forecast" else "Current"
        lines.append(f'{item["place_name"]} — {label}: AQI {item["aqi"]:.0f} '
                     f'({item["category"]}); nearest station {item["station"]} '
                     f'({item["distance_km"]:.1f} km)')
        if item["kind"] == "forecast":
            lines.append("Research forecast, not an official index")
        html_items.append("<li><strong>" + html.escape(item["place_name"]) + "</strong> — "
                          + label + f': AQI {item["aqi"]:.0f} ({html.escape(item["category"])}); '
                          + "nearest station " + html.escape(item["station"])
                          + f' ({item["distance_km"]:.1f} km)'
                          + ("<br>Research forecast, not an official index"
                             if item["kind"] == "forecast" else "") + "</li>")
    lines.extend(["", "Open NaiAir: " + app_url, "Unsubscribe: " + unsubscribe_url])
    html_body = ("<!doctype html><html><body><h1>Nairobi air quality alert</h1><ul>"
                 + "".join(html_items)
                 + "</ul><p><a href=\"" + html.escape(app_url, quote=True) + "\">Open NaiAir</a></p>"
                 + "<p><a href=\"" + html.escape(unsubscribe_url, quote=True)
                 + "\">Unsubscribe</a></p></body></html>")
    return "\n".join(lines), html_body


def _read_inputs(root: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    stations_data = json.loads((root / "public/api/v1/stations.json").read_text(encoding="utf-8"))
    stats = json.loads((root / "public/api/v1/stats.json").read_text(encoding="utf-8"))
    stations = stations_data.get("stations", stations_data) if isinstance(stations_data, dict) else stations_data
    if not isinstance(stations, list) or not isinstance(stats, dict):
        raise ValueError("Invalid exported data shape")
    return stations, stats


def _allowlist(env: dict[str, str]) -> set[str] | None:
    raw = env.get("ALERTS_ALLOWLIST")
    if raw is None:
        return None
    return {address.strip().casefold() for address in raw.split(",") if address.strip()}


def _build_email_for_item(item: dict[str, Any], env: dict[str, str]) -> tuple[str, tuple[str, str]]:
    unsubscribe_url = build_unsubscribe_url(env["SUPABASE_URL"], item["token"])
    bodies = render_email(item["alerts"], env["APP_URL"], unsubscribe_url)
    return unsubscribe_url, bodies


def _run(env: dict[str, str], root: Path, now: datetime, api: SupabaseAPI,
         mailer: ResendAPI, out: Any,
         progress: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[str], Counter[str]]:
    stage_errors: Counter[str] = Counter()
    inputs = _run_stage("load_stats", lambda: _read_inputs(root), stage_errors, out)
    if inputs is _STAGE_FAILED:
        return {"stage_failure": True}, [], stage_errors
    stations, stats = inputs
    if data_is_stale(stats.get("generated_at"), now):
        return {"stale": 1}, [], stage_errors
    allowlist = _allowlist(env)
    test_quiet_hours_override = bool(env.get("ALERTS_TEST_MIN_AQI")) and bool(allowlist)
    if is_quiet_hours(now) and not test_quiet_hours_override:
        return {"quiet_hours": 1}, [], stage_errors
    local_date = now.astimezone(NAIROBI).date()
    preferences = _run_stage("fetch_alert_prefs", api.alert_preferences, stage_errors, out)
    if preferences is _STAGE_FAILED:
        preferences = []
    counts: dict[str, Any] = {"preferences": len(preferences), "places": 0, "alerts": 0, "unconfirmed": 0,
              "missing_email": 0, "missing_token": 0, "duplicates": 0, "capped": 0,
              "sent": 0, "accepted_alerts": 0, "send_errors": 0, "send_error_codes": Counter(), "log_errors": 0,
              "places_with_estimate": 0, "max_current_aqi": None, "max_tomorrow_aqi": None,
              "users_by_threshold": {"usg": 0, "unhealthy": 0, "very_unhealthy": 0}}
    if progress is not None:
        progress["counts"] = counts
        progress["stage_errors"] = stage_errors
    queue: list[dict[str, Any]] = []
    for preference in preferences:
        user_id = str(preference.get("user_id") or "")
        if not user_id:
            continue
        user = _run_stage("fetch_auth_user", lambda: api.user(user_id), stage_errors, out)
        if user is _STAGE_FAILED:
            continue
        email = str(user.get("email") or "").strip()
        if not email:
            counts["missing_email"] += 1
            continue
        if not user.get("email_confirmed_at"):
            counts["unconfirmed"] += 1
            continue
        if allowlist is not None and email.casefold() not in allowlist:
            continue
        token = str(preference.get("unsubscribe_token") or "")
        if not token:
            counts["missing_token"] += 1
            continue
        places = _run_stage("fetch_saved_places", lambda: api.saved_places(user_id), stage_errors, out)
        if places is _STAGE_FAILED:
            continue
        counts["places"] += len(places)
        existing = _run_stage("fetch_saved_places", lambda: api.alert_log(user_id, local_date), stage_errors, out)
        if existing is _STAGE_FAILED:
            continue
        normal_threshold = threshold_value(preference.get("threshold"))
        if normal_threshold is not None:
            for category, value in THRESHOLDS.items():
                if value == normal_threshold:
                    counts["users_by_threshold"][category] += 1
                    break
        threshold = effective_threshold(preference.get("threshold"), email, allowlist,
                                        env.get("ALERTS_TEST_MIN_AQI"))
        if threshold is None:
            continue
        alerts = []
        for place in places:
            def estimate_place() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
                return current_estimate(place, stations), tomorrow_estimate(place, stations)

            estimates = _run_stage("estimate", estimate_place, stage_errors, out)
            if estimates is _STAGE_FAILED:
                continue
            current, forecast = estimates
            if current is not None or forecast is not None:
                counts["places_with_estimate"] += 1
            if current is not None:
                prior = counts["max_current_aqi"]
                counts["max_current_aqi"] = current["aqi"] if prior is None else max(prior, current["aqi"])
            if forecast is not None:
                prior = counts["max_tomorrow_aqi"]
                counts["max_tomorrow_aqi"] = forecast["aqi"] if prior is None else max(prior, forecast["aqi"])
            if current is not None and current["aqi"] >= threshold:
                if is_duplicate_alert(existing, place.get("id"), "current", local_date):
                    counts["duplicates"] += 1
                else:
                    alerts.append({"place_key": str(place.get("id", "")),
                                   "place_name": str(place.get("name") or "Saved place"),
                                   "kind": "current", "aqi": current["aqi"],
                                   "category": category_for_aqi(current["aqi"]),
                                   "station": current["station"], "distance_km": current["distance_km"]})
            if forecast is not None and forecast["aqi"] >= threshold:
                if is_duplicate_alert(existing, place.get("id"), "forecast", local_date):
                    counts["duplicates"] += 1
                else:
                    alerts.append({"place_key": str(place.get("id", "")),
                                   "place_name": str(place.get("name") or "Saved place"),
                                   "kind": "forecast", "aqi": forecast["aqi"],
                                   "category": category_for_aqi(forecast["aqi"]),
                                   "station": forecast["station"], "distance_km": forecast["distance_km"]})
        if alerts:
            queue.append({"user_id": user_id, "email": email, "token": token, "alerts": alerts})
            counts["alerts"] += len(alerts)
    if len(queue) > MAX_EMAILS_PER_RUN:
        counts["capped"] = len(queue) - MAX_EMAILS_PER_RUN
        counts["alerts"] -= sum(len(item["alerts"]) for item in queue[MAX_EMAILS_PER_RUN:])
        queue = queue[:MAX_EMAILS_PER_RUN]
    dry_run = env.get("ALERTS_DRY_RUN", "true").strip().lower() != "false"
    if dry_run:
        counts["run_errors_by_stage"] = _format_stage_errors(stage_errors)
        return counts, [item["user_id"] for item in queue], stage_errors
    for item in queue:
        email_content = _run_stage(
            "build_email",
            lambda: _build_email_for_item(item, env),
            stage_errors, out)
        if email_content is _STAGE_FAILED:
            continue
        unsubscribe_url, (text_body, html_body) = email_content
        sent = _run_stage("send_email", lambda: mailer.send(
            env["ALERTS_FROM"], item["email"], "Nairobi air quality alert",
            text_body, html_body, unsubscribe_url), stage_errors, out)
        if sent is _STAGE_FAILED:
            continue
        if not sent:
            counts["send_errors"] += 1
            code = getattr(mailer, "last_error_code", None) or "network:UnknownError"
            counts["send_error_codes"][code] += 1
            continue
        counts["sent"] += 1
        counts["accepted_alerts"] += len(item["alerts"])
        log_rows = [{"user_id": item["user_id"], "place_key": alert["place_key"],
                     "kind": alert["kind"], "local_date": local_date.isoformat()}
                    for alert in item["alerts"]]
        log_result = _run_stage("write_alert_log", lambda: api.insert_alert_log(log_rows),
                                stage_errors, out)
        if log_result is _STAGE_FAILED:
            counts["log_errors"] += 1
    counts["run_errors_by_stage"] = _format_stage_errors(stage_errors)
    return counts, [], stage_errors


def main(env: dict[str, str] | None = None, root: Path = ROOT, now: datetime | None = None,
         api: SupabaseAPI | None = None, mailer: ResendAPI | None = None, out: Any = None) -> int:
    env = dict(os.environ if env is None else env)
    out = out or sys.stdout
    if any(not env.get(name) for name in REQUIRED_ENV):
        return 0
    if env.get("ALERTS_TEST_MIN_AQI") and not _allowlist(env):
        print("test mode ignored: no allowlist", file=out)
    env.setdefault("APP_URL", "https://nairobiair.open-nai-air.workers.dev")
    now = now or datetime.now(timezone.utc)
    progress: dict[str, Any] = {}
    counts: dict[str, Any] | None = None
    try:
        test_quiet_hours_override = (is_quiet_hours(now)
                                     and bool(env.get("ALERTS_TEST_MIN_AQI"))
                                     and bool(_allowlist(env)))
        api = api or SupabaseAPI(env["SUPABASE_URL"], env["SUPABASE_SERVICE_ROLE_KEY"])
        mailer = mailer or ResendAPI(env["RESEND_API_KEY"])
        counts, dry_run_ids, stage_errors = _run(env, root, now, api, mailer, out, progress)
        if counts.get("stage_failure"):
            print(f"alerts: run_errors_by_stage={_format_stage_errors(stage_errors)}", file=out)
            return 0
        if test_quiet_hours_override and not counts.get("stale"):
            print("test mode: quiet hours ignored", file=out)
        if counts.get("stale"):
            print("stale data, skipping", file=out)
            return 0
        if counts.get("quiet_hours"):
            print("alerts: quiet_hours=1", file=out)
            return 0
        if env.get("ALERTS_DRY_RUN", "true").strip().lower() != "false":
            print(_format_alert_summary(counts, True, len(dry_run_ids)), file=out)
            return 0
        from_address = parseaddr(env.get("ALERTS_FROM", ""))[1]
        from_domain = from_address.rsplit("@", 1)[1] if "@" in from_address else "none"
        api_key_prefix_ok = str(env.get("RESEND_API_KEY", "").startswith("re_")).lower()
        print(f"send_from_domain={from_domain} api_key_prefix_ok={api_key_prefix_ok}", file=out)
        if counts["send_errors"]:
            print("send_error_hints: invalid_from_address=Check the sender address and verify its domain; "
                  "testing_emails=Without a verified domain, send only to your own address; "
                  "restricted_api_key=Check key permissions; missing_api_key=Set RESEND_API_KEY; "
                  "network=Check DNS, TLS, and connectivity", file=out)
        print(_format_alert_summary(counts, False), file=out)
        return 0
    except Exception as error:
        frames = traceback.extract_tb(error.__traceback__)
        if frames:
            frame = frames[-1]
            where = f"{frame.filename}:{frame.lineno}:{frame.name}"
        else:
            where = "unknown:0:unknown"
        print(f"run_error stage=unexpected error={type(error).__name__} "
              f"status={_exception_status(error)} where={where}", file=out)
        current_counts = counts or progress.get("counts") or {
            "users_by_threshold": {"usg": 0, "unhealthy": 0, "very_unhealthy": 0},
            "max_current_aqi": None, "max_tomorrow_aqi": None,
        }
        print(_format_alert_summary(current_counts, False, run_errors="unexpected:1"), file=out)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
