import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tap_jira import http, nango

NANGO_CONFIG = {
    "start_date": "2024-01-01T00:00:00Z",
    "nango_secret_key": "secret",
    "nango_connection_id": "conn-1",
}


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.ok = status_code < 400
        self.reason = ""
        self.text = ""

    def json(self):
        return self.payload

    def raise_for_status(self):
        if not self.ok:
            raise http.requests.HTTPError(response=self)


def expires_in(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )


def nango_connection(token="token-1", minutes=60, connection_config=None):
    return FakeResponse(
        {
            "credentials": {"access_token": token, "expires_at": expires_in(minutes)},
            "connection_config": connection_config or {},
        }
    )


RESOURCES = FakeResponse(
    [{"id": "cloud-1", "name": "acme"}, {"id": "cloud-2", "name": "other"}]
)


@mock.patch.object(http.Client, "test_credentials_are_authorized")
@mock.patch("tap_jira.http.requests.request")
@mock.patch("tap_jira.nango.requests.get")
class TestNangoClient(unittest.TestCase):
    def tearDown(self):
        if getattr(self, "client", None) and self.client.login_timer:
            self.client.login_timer.cancel()

    def test_uses_nango_token_and_cloud_id(self, mock_get, mock_request, _):
        mock_get.return_value = nango_connection(connection_config={"cloudId": "cloud-1"})
        mock_request.return_value = RESOURCES
        config = dict(NANGO_CONFIG)

        self.client = http.Client(config, "config.json")

        self.assertTrue(self.client.is_cloud)
        self.assertEqual(self.client.access_token, "token-1")
        self.assertEqual(self.client.cloud_id, "cloud-1")
        self.assertEqual(config["site_name"], "acme")
        self.assertEqual(
            self.client._headers({})["Authorization"], "Bearer token-1"
        )
        _, kwargs = mock_get.call_args
        self.assertEqual(kwargs["params"], {"provider_config_key": "jira"})
        self.assertNotIn("force_refresh", kwargs["params"])

    def test_site_name_selects_resource_without_cloud_id(self, mock_get, mock_request, _):
        mock_get.return_value = nango_connection()
        mock_request.return_value = RESOURCES

        self.client = http.Client({**NANGO_CONFIG, "site_name": "other"}, "config.json")

        self.assertEqual(self.client.cloud_id, "cloud-2")

    def test_ambiguous_site_raises(self, mock_get, mock_request, _):
        mock_get.return_value = nango_connection()
        mock_request.return_value = RESOURCES

        with self.assertRaises(http.JiraForbiddenError):
            self.client = http.Client(dict(NANGO_CONFIG), "config.json")

    def test_token_about_to_expire_is_force_refreshed(self, mock_get, mock_request, _):
        mock_get.side_effect = [
            nango_connection("stale", minutes=5, connection_config={"cloudId": "cloud-1"}),
            nango_connection("fresh", minutes=60, connection_config={"cloudId": "cloud-1"}),
        ]
        mock_request.return_value = RESOURCES

        self.client = http.Client(dict(NANGO_CONFIG), "config.json")

        self.assertEqual(self.client.access_token, "fresh")
        self.assertEqual(mock_get.call_args.kwargs["params"]["force_refresh"], "true")

    def test_expired_token_after_force_refresh_raises(self, mock_get, mock_request, _):
        mock_get.side_effect = [
            nango_connection("stale", minutes=-20),
            nango_connection("stale", minutes=-20),
        ]

        with self.assertRaises(http.JiraUnauthorizedError) as raised:
            self.client = http.Client(dict(NANGO_CONFIG), "config.json")

        self.assertIn("expired access token after force_refresh", str(raised.exception))
        mock_request.assert_not_called()

    def test_refresh_is_scheduled_before_expiry(self, mock_get, mock_request, _):
        mock_get.return_value = nango_connection(
            minutes=60, connection_config={"cloudId": "cloud-1"}
        )
        mock_request.return_value = RESOURCES

        self.client = http.Client(dict(NANGO_CONFIG), "config.json")

        self.assertTrue(35 * 60 < self.client.login_timer.interval < 41 * 60)

    def test_custom_provider_config_key(self, mock_get, mock_request, _):
        mock_get.return_value = nango_connection(connection_config={"cloudId": "cloud-1"})
        mock_request.return_value = RESOURCES

        self.client = http.Client(
            {**NANGO_CONFIG, "nango_provider_config_key": "jira-bilanc"}, "config.json"
        )

        self.assertEqual(
            mock_get.call_args.kwargs["params"]["provider_config_key"], "jira-bilanc"
        )

    def test_cloud_id_site_overrides_configured_site_name(self, mock_get, mock_request, _):
        mock_get.return_value = nango_connection(connection_config={"cloudId": "cloud-2"})
        mock_request.return_value = RESOURCES
        config = {**NANGO_CONFIG, "site_name": "acme"}

        self.client = http.Client(config, "config.json")

        self.assertEqual(self.client.cloud_id, "cloud-2")
        self.assertEqual(config["site_name"], "other")

    def test_failed_scheduled_refresh_is_retried(self, mock_get, mock_request, _):
        mock_get.return_value = nango_connection(connection_config={"cloudId": "cloud-1"})
        mock_request.return_value = RESOURCES
        self.client = http.Client(dict(NANGO_CONFIG), "config.json")
        self.client.login_timer.cancel()
        mock_get.return_value = FakeResponse({"error": "rate limited"}, 429)

        with self.assertRaises(nango.NangoError):
            self.client.refresh_credentials()

        self.assertEqual(self.client.login_timer.interval, http.REFRESH_RETRY_PERIOD)


class TestNangoErrors(unittest.TestCase):
    @mock.patch("tap_jira.nango.requests.get")
    def test_client_error_is_not_retried(self, mock_get):
        mock_get.return_value = FakeResponse(
            {"error": {"code": "unknown_connection", "message": "gone"}}, 404
        )

        with self.assertRaises(nango.NangoError) as raised:
            nango.fetch_nango_connection(NANGO_CONFIG)

        self.assertIn("unknown_connection: gone", str(raised.exception))
        self.assertEqual(mock_get.call_count, 1)

    @mock.patch("tap_jira.nango.time", create=True)
    @mock.patch("backoff._sync.time.sleep")
    @mock.patch("tap_jira.nango.requests.get")
    def test_server_error_is_retried(self, mock_get, _sleep, _time):
        mock_get.side_effect = [FakeResponse({}, 503), nango_connection()]

        connection = nango.fetch_nango_connection(NANGO_CONFIG)

        self.assertEqual(connection["credentials"]["access_token"], "token-1")
        self.assertEqual(mock_get.call_count, 2)


    @mock.patch("tap_jira.nango.requests.get")
    def test_connection_id_is_url_encoded(self, mock_get):
        mock_get.return_value = nango_connection()

        nango.fetch_nango_connection({**NANGO_CONFIG, "nango_connection_id": "a/b"})

        self.assertTrue(mock_get.call_args.args[0].endswith("/connection/a%2Fb"))


if __name__ == "__main__":
    unittest.main()
