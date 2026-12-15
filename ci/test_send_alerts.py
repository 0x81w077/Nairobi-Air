import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from ci import send_alerts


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


class SendErrorSummaryTests(unittest.TestCase):
    def test_formats_status_name_and_network_codes_with_counts(self):
        self.assertEqual(send_alerts._format_send_error_codes({
            "403:validation_error": 1,
            "network:TimeoutError": 2,
        }), "403:validation_error x1,network:TimeoutError x2")


class StageErrorReportingTests(unittest.TestCase):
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
        self.assertEqual(output.getvalue(), "stale data, skipping\n")


if __name__ == "__main__":
    unittest.main()
