import unittest
from unittest import mock

import requests
from singer.catalog import Catalog

import tap_jira
from tap_jira import streams
from tap_jira.context import Context
from tap_jira.http import Client


def issue(issue_id, updated):
    return {
        "id": issue_id,
        "fields": {"updated": updated, "comment": {"comments": []}},
        "changelog": {"histories": []},
        "transitions": [],
    }


class ContextTestCase(unittest.TestCase):
    selected = {"issues"}

    def setUp(self):
        catalog = tap_jira.discover().to_dict()
        for stream in catalog["streams"]:
            root = next(m for m in stream["metadata"] if not m["breadcrumb"])
            root["metadata"]["selected"] = stream["tap_stream_id"] in self.selected
        patcher = mock.patch.multiple(
            Context,
            catalog=Catalog.from_dict(catalog),
            stream_map={},
            state={},
            config={"start_date": "2026-01-01T00:00:00Z"},
            client=mock.Mock(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class SelectedSchemasTest(ContextTestCase):
    selected = {"users", "statuses"}

    @mock.patch("tap_jira.singer.write_state")
    @mock.patch("tap_jira.singer.write_schema")
    def test_only_selected_streams_write_a_schema(self, write_schema, _write_state):
        with mock.patch.object(streams.Users, "sync"), mock.patch.object(streams.Statuses, "sync"):
            tap_jira.sync()
        self.assertEqual(
            {call.args[0] for call in write_schema.call_args_list}, self.selected
        )


class IssuesResumeTest(ContextTestCase):
    def sync(self, responses):
        Context.client.request.side_effect = responses
        with mock.patch.object(Context, "retrieve_timezone", return_value="UTC"), mock.patch(
            "tap_jira.streams.singer.write_record"
        ), mock.patch("tap_jira.streams.singer.write_state"):
            streams.ISSUES.sync()

    def test_interrupted_sync_resumes_from_the_last_page_read(self):
        page = {
            "issues": [issue("1", "2026-02-01T10:00:00.000+0000"), issue("2", "2026-02-03T10:30:00.000+0000")],
            "nextPageToken": "token",
            "isLast": False,
        }
        with self.assertRaises(RuntimeError):
            self.sync([page, RuntimeError("stopped")])
        self.assertEqual(
            Context.state["bookmarks"]["issues"]["updated"], "2026-02-03T10:30:00.000000Z"
        )

        self.sync([{"issues": [], "isLast": True}])
        params = Context.client.request.call_args.kwargs["params"]
        self.assertIn("updated >= '2026-02-03 10:30'", params["jql"])
        self.assertNotIn("nextPageToken", params)

    def test_page_token_saved_by_an_older_version_is_ignored(self):
        Context.state = {
            "bookmarks": {
                "issues": {"updated": "2026-02-01T00:00:00Z", "offset": {"page_num": "old-token"}}
            }
        }
        self.sync([{"issues": [], "isLast": True}])
        self.assertNotIn("nextPageToken", Context.client.request.call_args.kwargs["params"])
        self.assertIsNone(Context.state["bookmarks"]["issues"]["offset"]["page_num"])


class RequestTimeoutTest(unittest.TestCase):
    @mock.patch("time.sleep")
    @mock.patch("tap_jira.http.Client.test_basic_credentials_are_authorized")
    def test_requests_time_out_and_are_retried(self, _authorized, _sleep):
        client = Client({"username": "u", "password": "p", "base_url": "acme.example"}, None)
        with mock.patch.object(
            client.session, "send", side_effect=[requests.exceptions.ReadTimeout(), "response"]
        ) as send:
            self.assertEqual(client.send("GET", "/rest/api/2/myself"), "response")
        self.assertEqual(send.call_args.kwargs["timeout"], 300)
        self.assertEqual(send.call_count, 2)
