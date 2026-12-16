import io
import json
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from ci import send_alerts


class AppUrlTests(unittest.TestCase):
    def _normalized_app_url(self, app_url=None):
        captured = {}

        def fake_run(env, *_args):
            captured["APP_URL"] = env["APP_URL"]
            return {"quiet_hours": True}, [], {}

        env = {
            "SUPABASE_URL": "https://example.invalid",
            "SUPABASE_SERVICE_ROLE_KEY": "test-service-key",
            "RESEND_API_KEY": "re_test-key",
            "ALERTS_FROM": "alerts@example.invalid",
        }
        if app_url is not None:
            env["APP_URL"] = app_url
        with patch.object(send_alerts, "_run", side_effect=fake_run):
            send_alerts.main(env=env, out=io.StringIO())
        return captured["APP_URL"]

    def test_missing_or_empty_app_url_uses_production_default(self):
        self.assertEqual(self._normalized_app_url(), "https://www.naiair.co.ke")
        self.assertEqual(self._normalized_app_url(""), "https://www.naiair.co.ke")

    def test_app_url_trailing_slash_is_removed(self):
        self.assertEqual(self._normalized_app_url("https://www.naiair.co.ke/"),
                         "https://www.naiair.co.ke")


class RunConfigurationTests(unittest.TestCase):
    def test_empty_and_separator_only_allowlists_mean_no_restriction(self):
        for value in (None, "", "   ", " , , "):
            with self.subTest(value=value):
                self.assertIsNone(send_alerts._allowlist({"ALERTS_ALLOWLIST": value} if value is not None else {}))

    def test_allowlist_parses_and_normalizes_addresses(self):
        self.assertEqual(send_alerts._allowlist({"ALERTS_ALLOWLIST": "a@x.com, b@y.com"}),
                         {"a@x.com", "b@y.com"})

    def test_empty_test_min_aqi_is_unset_and_does_not_override_quiet_hours(self):
        self.assertIsNone(send_alerts._test_min_aqi({"ALERTS_TEST_MIN_AQI": ""}))
        self.assertIsNone(send_alerts._test_min_aqi({"ALERTS_TEST_MIN_AQI": "   "}))
        self.assertEqual(send_alerts.effective_threshold("unhealthy", "a@x.com",
                                                        {"a@x.com"},
                                                        send_alerts._test_min_aqi({"ALERTS_TEST_MIN_AQI": ""})), 151)

        result, output, api_called = TestModeTests()._run_quiet_hours_case("", "allowed@example.invalid")
        self.assertEqual(result, 0)
        self.assertFalse(api_called)
        self.assertIn("alerts: quiet_hours=1", output)
        self.assertNotIn("test mode: quiet hours ignored", output)

    def test_dry_run_defaults_to_true_and_only_false_turns_it_off(self):
        for env in ({}, {"ALERTS_DRY_RUN": ""}, {"ALERTS_DRY_RUN": "   "}):
            with self.subTest(env=env):
                self.assertTrue(send_alerts._dry_run_enabled(env))
        self.assertFalse(send_alerts._dry_run_enabled({"ALERTS_DRY_RUN": "FALSE"}))
        self.assertTrue(send_alerts._dry_run_enabled({"ALERTS_DRY_RUN": " false "}))


class SupabaseHeaderTests(unittest.TestCase):
    def test_new_secret_key_uses_apikey_only(self):
        headers = send_alerts.build_supabase_headers("sb_secret_test_value")
        self.assertEqual(headers["apikey"], "sb_secret_test_value")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(headers["Accept"], "application/json")

    def test_legacy_service_role_key_uses_both_auth_headers(self):
        headers = send_alerts.build_supabase_headers("legacy.jwt.value")
        self.assertEqual(headers["apikey"], "legacy.jwt.value")
        self.assertEqual(headers["Authorization"], "Bearer legacy.jwt.value")
        self.assertEqual(headers["User-Agent"], "NaiAir-Alerts/1.0 (+https://naiair.co.ke)")
        self.assertEqual(headers["Accept"], "application/json")


class SendErrorSummaryTests(unittest.TestCase):
    def test_resend_request_sends_custom_user_agent_and_accept_header(self):
        captured = {}

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def fake_urlopen(request, timeout):
            captured["request"] = request
            return Response()

        mailer = send_alerts.ResendAPI("re_unit-test-key")
        with patch.object(send_alerts, "urlopen", side_effect=fake_urlopen):
            self.assertTrue(mailer.send("alerts@example.invalid", "person@example.invalid", "subject",
                                        "text", "html", "https://example.invalid/unsubscribe?token=t"))
        headers = {name.lower(): value for name, value in captured["request"].header_items()}
        self.assertEqual(headers["user-agent"], "NaiAir-Alerts/1.0 (+https://naiair.co.ke)")
        self.assertEqual(headers["accept"], "application/json")
        payload = json.loads(captured["request"].data.decode("utf-8"))
        self.assertEqual(payload["headers"]["List-Unsubscribe"],
                         "<https://example.invalid/unsubscribe?token=t>")
        self.assertEqual(payload["headers"]["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")

    def test_visible_and_one_click_unsubscribe_urls_are_distinct(self):
        token = "123e4567-e89b-12d3-a456-426614174000"
        self.assertEqual(send_alerts.build_unsubscribe_url("https://project.supabase.co/", token),
                         "https://project.supabase.co/functions/v1/unsubscribe?token=" + token)
        self.assertEqual(send_alerts.build_unsubscribe_page_url("https://naiair.co.ke/", token),
                         "https://naiair.co.ke/unsubscribe?token=" + token)

    def test_html_email_escapes_dynamic_place_name_and_includes_visible_page_link(self):
        token_url = "https://naiair.co.ke/unsubscribe?token=123e4567-e89b-12d3-a456-426614174000"
        plain, rendered = send_alerts.render_email([{
            "place_name": "<b>x</b>", "aqi": 132, "category": "Unhealthy for Sensitive Groups",
            "kind": "forecast",
        }], "https://naiair.co.ke", token_url, "Unhealthy for Sensitive Groups")
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", rendered)
        self.assertNotIn("<b>x</b>", rendered)
        self.assertIn("max-width:560px", rendered)
        self.assertIn("Tomorrow (forecast)", rendered)
        self.assertIn("https://naiair.co.ke/unsubscribe?token=", plain)
        self.assertIn(token_url, rendered)

    def test_subject_uses_worst_category_and_additional_alert_count(self):
        one = [{"place_name": "Home", "category": "Moderate"}]
        three = [
            {"place_name": "Home", "category": "Good"},
            {"place_name": "School", "category": "Unhealthy"},
            {"place_name": "Work", "category": "Hazardous"},
        ]
        self.assertEqual(send_alerts.build_email_subject(one), "NaiAir alert: Moderate at Home")
        self.assertEqual(send_alerts.build_email_subject(three),
                         "NaiAir alert: Hazardous at Home +2 more places")

    def test_formats_status_name_and_network_codes_with_counts(self):
        self.assertEqual(send_alerts._format_send_error_codes({
            "403:validation_error": 1,
            "network:TimeoutError": 2,
        }), "403:validation_error x1,network:TimeoutError x2")

    def test_resend_http_error_includes_name_and_message_from_json(self):
        response_body = json.dumps({
            "name": "validation_error",
            "message": "The naiair.co.ke domain is not verified.",
        }).encode("utf-8")
        error = HTTPError("https://api.resend.com/emails", 403, "Forbidden", None,
                          io.BytesIO(response_body))
        mailer = send_alerts.ResendAPI("re_unit-test-key")
        with patch.object(send_alerts, "urlopen", side_effect=error):
            sent = mailer.send("alerts@naiair.co.ke", "recipient@example.invalid", "subject",
                               "text", "html", "https://example.invalid/unsubscribe?token=unit-token")
        error.close()
        self.assertFalse(sent)
        self.assertEqual(mailer.last_error_code,
                         "403:validation_error:The naiair.co.ke domain is not verified.")
        self.assertEqual(send_alerts._format_send_error_codes({mailer.last_error_code: 1}),
                         "403:validation_error:The naiair.co.ke domain is not verified. x1")
        long_error = HTTPError(
            "https://api.resend.com/emails", 403, "Forbidden", None,
            io.BytesIO(json.dumps({"name": "validation_error", "message": "x" * 140}).encode("utf-8")))
        with patch.object(send_alerts, "urlopen", side_effect=long_error):
            mailer.send("alerts@naiair.co.ke", "recipient@example.invalid", "subject",
                        "text", "html", "https://example.invalid/unsubscribe?token=unit-token")
        long_error.close()
        self.assertEqual(len(mailer.last_error_code.split(":", 2)[2]), 120)

    def test_non_json_html_error_uses_html_body_hint_and_only_cf_ray_boolean(self):
        error = HTTPError("https://api.resend.com/emails", 403, "Forbidden",
                          {"cf-ray": "sensitive-ray-id"},
                          io.BytesIO(b"<html>private response body</html>"))
        mailer = send_alerts.ResendAPI("re_unit-test-key")
        with patch.object(send_alerts, "urlopen", side_effect=error):
            sent = mailer.send("alerts@example.invalid", "person@example.invalid", "subject",
                               "text", "html", "https://example.invalid/unsubscribe?token=t")
        error.close()
        self.assertFalse(sent)
        self.assertEqual(mailer.last_error_code, "403:html_body:cf_ray_present=true")

class StageErrorReportingTests(unittest.TestCase):
    def test_postgrest_error_code_is_reported_with_redaction(self):
        error = HTTPError("https://example.invalid", 400, "Bad Request", None,
                          io.BytesIO(json.dumps({
                              "code": "23514",
                              "message": "bad value for person@example.invalid 123e4567-e89b-12d3-a456-426614174000 token=secret-token",
                          }).encode("utf-8")))
        api = send_alerts.SupabaseAPI("https://example.invalid", "secret-key")
        output, errors = io.StringIO(), __import__("collections").Counter()
        with patch.object(send_alerts, "urlopen", side_effect=error):
            result = send_alerts._run_stage(
                "write_alert_log", lambda: api.request_json("POST", "/rest/v1/alert_log"), errors, output)
        error.close()
        self.assertIs(result, send_alerts._STAGE_FAILED)
        self.assertIn("stage=write_alert_log error=ApiError status=400 pg_code=23514", output.getvalue())
        self.assertIn("pg_message=bad value for [redacted] [redacted] token=[redacted]", output.getvalue())
        self.assertNotIn("person@example.invalid", output.getvalue())
        self.assertNotIn("secret-token", output.getvalue())
        self.assertNotIn("secret-key", output.getvalue())

    def test_reports_auth_and_saved_place_exceptions_without_sensitive_details(self):
        class FailingAPI:
            def alert_preferences(self):
                return [
                    {"user_id": "user-one"},
                    {"user_id": "user-two", "unsubscribe_token": "opaque-token"},
                ]

            def user(self, user_id):
                if user_id == "user-one":
                    raise ValueError("private error detail")
                return {"email": "person@example.invalid", "email_confirmed_at": "now"}

            def saved_places(self, user_id):
                error = HTTPError("https://example.invalid", 503, "private response", None, None)
                error.close()
                raise error

        class NoopMailer:
            pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "public/api/v1"
            data_dir.mkdir(parents=True)
            (data_dir / "stations.json").write_text(json.dumps({"stations": []}), encoding="utf-8")
            (data_dir / "stats.json").write_text(
                json.dumps({"generated_at": "2026-01-01T07:00:00Z"}), encoding="utf-8")
            env = {"SUPABASE_URL": "https://example.invalid", "SUPABASE_SERVICE_ROLE_KEY": "secret",
                   "RESEND_API_KEY": "secret", "ALERTS_FROM": "sender@example.invalid",
                   "ALERTS_DRY_RUN": "true"}
            output = io.StringIO()
            result = send_alerts.main(env=env, root=root,
                                      now=datetime(2026, 1, 1, 8, tzinfo=timezone.utc),
                                      api=FailingAPI(), mailer=NoopMailer(), out=output)

        self.assertEqual(result, 0)
        self.assertIn("run_error stage=fetch_auth_user error=ValueError status=none", output.getvalue())
        self.assertIn("run_error stage=fetch_saved_places error=HTTPError status=503", output.getvalue())
        self.assertIn("run_errors_by_stage=fetch_saved_places:1,fetch_auth_user:1", output.getvalue())
        self.assertNotIn("private", output.getvalue())
        self.assertNotIn("person@example.invalid", output.getvalue())
        for secret in ("secret", "opaque-token", "user-one", "user-two"):
            self.assertNotIn(secret, output.getvalue())


class EndToEndSendSummaryTests(unittest.TestCase):
    def _run_send_case(self, send_succeeds, api_key="re_test-resend-key", log_outcome="ok"):
        allowed_email = "alerts-recipient@example.invalid"

        class FakeSupabaseAPI:
            def __init__(self):
                self.inserted_rows = []
                self.events = []

            def alert_preferences(self):
                return [{"user_id": "user-1", "unsubscribe_token": "test-token",
                         "threshold": "unhealthy"}]

            def user(self, user_id):
                return {"email": allowed_email, "email_confirmed_at": "2026-01-01T00:00:00Z"}

            def saved_places(self, user_id):
                return [{"id": "place-1", "name": "Home", "lat": -1.0, "lon": 36.0}]

            def alert_log(self, user_id, local_date):
                return []

            def insert_alert_log(self, rows):
                self.events.append("log")
                self.inserted_rows.extend(rows)
                if log_outcome == "error":
                    raise RuntimeError("private database failure")
                if log_outcome == "duplicate":
                    return False
                return True

        class FakeResendAPI:
            last_error_code = None

            def send(self, *args):
                api.events.append("send")
                if not send_succeeds:
                    self.last_error_code = "403:validation_error"
                return send_succeeds

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "public/api/v1"
            data_dir.mkdir(parents=True)
            (data_dir / "stations.json").write_text(json.dumps({"stations": [{
                "id": "station-1", "site_name": "Central", "lat": -1.0, "lon": 36.0,
                "status": "online", "now": {"aqi": 80},
            }]}), encoding="utf-8")
            (data_dir / "stats.json").write_text(json.dumps({
                "generated_at": "2026-01-01T08:00:00Z",
            }), encoding="utf-8")
            env = {"SUPABASE_URL": "https://supabase.example.invalid",
                   "SUPABASE_SERVICE_ROLE_KEY": "test-service-key",
                   "RESEND_API_KEY": api_key, "ALERTS_FROM": "sender@example.invalid",
                   "ALERTS_ALLOWLIST": allowed_email, "ALERTS_TEST_MIN_AQI": "1",
                   "ALERTS_DRY_RUN": "false"}
            api, mailer, output = FakeSupabaseAPI(), FakeResendAPI(), io.StringIO()
            result = send_alerts.main(
                env=env, root=root, now=datetime(2026, 1, 1, 9, tzinfo=timezone.utc),
                api=api, mailer=mailer, out=output)
        return result, output.getvalue(), api.inserted_rows, api.events

    def test_live_summary_after_successful_send(self):
        result, output, inserted_rows, events = self._run_send_case(True)
        self.assertEqual(result, 0)
        self.assertIn("alerts: preferences=1 places=1 alerts=1 sent=1 accepted_alerts=1", output)
        self.assertIn("run_errors_by_stage=none", output)
        self.assertIn("send_from_domain=example.invalid api_key_prefix_ok=true", output)
        self.assertEqual(len(inserted_rows), 1)
        self.assertEqual(events, ["log", "send"])
        for sensitive in ("alerts-recipient@example.invalid", "test-service-key", "re_test-resend-key", "test-token"):
            self.assertNotIn(sensitive, output)

    def test_live_summary_after_failed_send(self):
        result, output, inserted_rows, _events = self._run_send_case(False, "invalid-prefix-key")
        self.assertEqual(result, 0)
        self.assertIn("alerts: preferences=1 places=1 alerts=1 sent=0 accepted_alerts=0", output)
        self.assertIn("send_errors=1", output)
        self.assertIn("send_error_codes=403:validation_error x1", output)
        self.assertIn("send_from_domain=example.invalid api_key_prefix_ok=false", output)
        self.assertNotIn("invalid-prefix-key", output)
        self.assertEqual(len(inserted_rows), 1)

    def test_failed_log_write_blocks_send_and_counts_log_error(self):
        result, output, _rows, events = self._run_send_case(True, log_outcome="error")
        self.assertEqual(result, 0)
        self.assertEqual(events, ["log"])
        self.assertIn("sent=0 accepted_alerts=0", output)
        self.assertIn("log_errors=1", output)
        self.assertIn("run_error stage=write_alert_log error=RuntimeError", output)

    def test_duplicate_log_write_skips_send(self):
        result, output, _rows, events = self._run_send_case(True, log_outcome="duplicate")
        self.assertEqual(result, 0)
        self.assertEqual(events, ["log"])
        self.assertIn("sent=0 accepted_alerts=0", output)
        self.assertIn("duplicates=1", output)

    def test_log_insert_has_all_log_values(self):
        _result, _output, rows, _events = self._run_send_case(True)
        self.assertEqual(set(rows[0]), {"user_id", "place_key", "kind", "local_date", "category", "aqi"})
        self.assertEqual(rows[0]["kind"], "current")
        self.assertEqual(rows[0]["local_date"], "2026-01-01")

    def test_unexpected_summary_error_reports_location_and_keeps_send_counts(self):
        original_formatter = send_alerts._format_alert_summary
        calls = 0

        def raise_summary_type_error(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TypeError("summary failure details")
            return original_formatter(*args, **kwargs)

        with patch.object(send_alerts, "_format_alert_summary", side_effect=raise_summary_type_error):
            result, output, _, _events = self._run_send_case(True)
        self.assertEqual(result, 0)
        self.assertRegex(output, r"run_error stage=unexpected error=TypeError status=none where=.*:\d+:raise_summary_type_error")
        self.assertIn("alerts: preferences=1 places=1 alerts=1 sent=1 accepted_alerts=1", output)
        self.assertIn("run_errors_by_stage=unexpected:1", output)
        self.assertNotIn("summary failure details", output)


class TestModeTests(unittest.TestCase):
    def _run_quiet_hours_case(self, test_min_aqi, allowlist):
        class EmptyAPI:
            called = False

            def alert_preferences(self):
                self.called = True
                return []

        class NoopMailer:
            pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "public/api/v1"
            data_dir.mkdir(parents=True)
            (data_dir / "stations.json").write_text(json.dumps({"stations": []}), encoding="utf-8")
            (data_dir / "stats.json").write_text(
                json.dumps({"generated_at": "2026-01-01T01:00:00Z"}), encoding="utf-8")
            env = {"SUPABASE_URL": "https://example.invalid", "SUPABASE_SERVICE_ROLE_KEY": "dummy",
                   "RESEND_API_KEY": "dummy", "ALERTS_FROM": "alerts@example.invalid",
                   "ALERTS_DRY_RUN": "true", "ALERTS_ALLOWLIST": allowlist}
            if test_min_aqi is not None:
                env["ALERTS_TEST_MIN_AQI"] = test_min_aqi
            api, output = EmptyAPI(), io.StringIO()
            result = send_alerts.main(env=env, root=root,
                                      now=datetime(2026, 1, 1, 2, tzinfo=timezone.utc),
                                      api=api, mailer=NoopMailer(), out=output)
        return result, output.getvalue(), api.called

    def test_allowlisted_test_mode_ignores_quiet_hours_once(self):
        result, output, api_called = self._run_quiet_hours_case("70", "allowed@example.invalid")
        self.assertEqual(result, 0)
        self.assertIn("config: allowlist=1 addresses test_mode=on dry_run=true", output)
        self.assertNotIn("allowed@example.invalid", output)
        self.assertEqual(output.count("test mode: quiet hours ignored"), 1)
        self.assertIn("dry_run:", output)
        self.assertTrue(api_called)

    def test_quiet_hours_apply_without_test_threshold(self):
        result, output, api_called = self._run_quiet_hours_case(None, "allowed@example.invalid")
        self.assertEqual(result, 0)
        self.assertNotIn("test mode: quiet hours ignored", output)
        self.assertIn("alerts: quiet_hours=1", output)
        self.assertFalse(api_called)

    def test_allowlisted_user_uses_test_threshold_and_triggers(self):
        allowlist = {"allowed@example.invalid"}
        threshold = send_alerts.effective_threshold("unhealthy", "allowed@example.invalid",
                                                   allowlist, "70")
        place = {"id": "p1", "name": "Test", "lat": 0.0, "lon": 0.0}
        stations = [{"site_name": "near", "lat": 0.0, "lon": 0.0, "status": "online",
                     "now": {"aqi": 80}}]
        self.assertEqual(threshold, 70)
        self.assertEqual(len(send_alerts.alerts_for_place(place, stations, threshold, [],
                                                          datetime(2026, 1, 1).date())), 1)

    def test_non_allowlisted_user_keeps_normal_threshold(self):
        allowlist = {"allowed@example.invalid"}
        threshold = send_alerts.effective_threshold("unhealthy", "other@example.invalid",
                                                   allowlist, "70")
        place = {"id": "p1", "name": "Test", "lat": 0.0, "lon": 0.0}
        stations = [{"site_name": "near", "lat": 0.0, "lon": 0.0, "status": "online",
                     "now": {"aqi": 80}}]
        self.assertEqual(threshold, 151)
        self.assertEqual(send_alerts.alerts_for_place(place, stations, threshold, [],
                                                      datetime(2026, 1, 1).date()), [])

    def test_empty_allowlist_ignores_test_value_and_prints_message(self):
        self.assertEqual(send_alerts.effective_threshold("usg", "any@example.invalid", set(), "20"), 101)

        class EmptyAPI:
            def alert_preferences(self):
                return []

        class NoopMailer:
            pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "public/api/v1"
            data_dir.mkdir(parents=True)
            (data_dir / "stations.json").write_text(json.dumps({"stations": []}), encoding="utf-8")
            (data_dir / "stats.json").write_text(
                json.dumps({"generated_at": "2026-01-01T10:00:00Z"}), encoding="utf-8")
            env = {"SUPABASE_URL": "https://example.invalid", "SUPABASE_SERVICE_ROLE_KEY": "dummy",
                   "RESEND_API_KEY": "dummy", "ALERTS_FROM": "alerts@example.invalid",
                   "ALERTS_DRY_RUN": "true", "ALERTS_ALLOWLIST": "", "ALERTS_TEST_MIN_AQI": "20"}
            output = io.StringIO()
            result = send_alerts.main(env=env, root=root,
                                      now=datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
                                      api=EmptyAPI(), mailer=NoopMailer(), out=output)
        self.assertEqual(result, 0)
        self.assertIn("test mode ignored: no allowlist", output.getvalue())


class AlertLogicTests(unittest.TestCase):
    def test_idw_power_two(self):
        place = {"lat": 0.0, "lon": 0.0}
        stations = [
            {"site_name": "near", "lat": 0.01, "lon": 0.0, "status": "online", "now": {"aqi": 100}},
            {"site_name": "far", "lat": 0.02, "lon": 0.0, "status": "online", "now": {"aqi": 200}},
        ]
        result = send_alerts.current_estimate(place, stations)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["aqi"], 120.0, places=6)
        self.assertEqual(result["station"], "near")

    def test_threshold_mapping(self):
        self.assertEqual(send_alerts.threshold_value("usg"), 101)
        self.assertEqual(send_alerts.threshold_value("unhealthy"), 151)
        self.assertEqual(send_alerts.threshold_value("very_unhealthy"), 201)
        self.assertIsNone(send_alerts.threshold_value("unknown"))
        self.assertEqual(send_alerts.category_for_aqi(101), "Unhealthy for Sensitive Groups")
        self.assertEqual(send_alerts.category_for_aqi(301), "Hazardous")

    def test_qc_station_is_excluded(self):
        place = {"lat": 0.0, "lon": 0.0}
        stations = [
            {"site_name": "bad", "lat": 0.001, "lon": 0.0, "status": "online", "qc": False, "now": {"aqi": 400}},
            {"site_name": "good", "lat": 0.02, "lon": 0.0, "status": "online", "now": {"aqi": 80}},
        ]
        result = send_alerts.current_estimate(place, stations)
        self.assertIsNotNone(result)
        self.assertEqual(result["station"], "good")
        self.assertAlmostEqual(result["aqi"], 80)

    def test_quiet_hours_are_nairobi_local(self):
        before = datetime(2026, 1, 1, 2, 59, tzinfo=timezone.utc)
        start = datetime(2026, 1, 1, 3, 0, tzinfo=timezone.utc)
        end = datetime(2026, 1, 1, 17, 59, tzinfo=timezone.utc)
        after = datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc)
        self.assertTrue(send_alerts.is_quiet_hours(before))
        self.assertFalse(send_alerts.is_quiet_hours(start))
        self.assertFalse(send_alerts.is_quiet_hours(end))
        self.assertTrue(send_alerts.is_quiet_hours(after))

    def test_dedup_key(self):
        rows = [{"place_key": "p1", "kind": "current", "local_date": "2026-01-02"}]
        self.assertTrue(send_alerts.is_duplicate_alert(rows, "p1", "current", "2026-01-02"))
        self.assertFalse(send_alerts.is_duplicate_alert(rows, "p1", "forecast", "2026-01-02"))
        self.assertFalse(send_alerts.is_duplicate_alert(rows, "p1", "current", "2026-01-03"))

    def test_stale_data_skip_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data_dir = root / "public/api/v1"
            data_dir.mkdir(parents=True)
            (data_dir / "stations.json").write_text(json.dumps({"stations": []}), encoding="utf-8")
            (data_dir / "stats.json").write_text(json.dumps({"generated_at": "2025-12-31T00:00:00Z"}), encoding="utf-8")
            env = {"SUPABASE_URL": "https://example.invalid", "SUPABASE_SERVICE_ROLE_KEY": "dummy",
                   "RESEND_API_KEY": "dummy", "ALERTS_FROM": "alerts@example.invalid", "ALERTS_DRY_RUN": "true"}
            output = io.StringIO()
            result = send_alerts.main(env=env, root=root,
                                      now=datetime(2026, 1, 1, tzinfo=timezone.utc), out=output)
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue(),
                         "config: allowlist=<none> test_mode=off dry_run=true\n"
                         "stale data, skipping\n")


if __name__ == "__main__":
    unittest.main()
