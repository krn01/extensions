import json
import os
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/github/scripts"))
import github_client


class Response:
    def __init__(self, body, status, headers):
        self.body = body
        self.status = status
        self.headers = Message()
        for key, value in headers.items():
            self.headers[key] = value

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.body


class GitHubRequestReceiptTests(unittest.TestCase):
    def test_station_entrypoint_attributes_identity_lookup_and_worker_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config.json").write_text(
                json.dumps({"repository": "acme/private", "github_token_secret": "TOKEN"})
            )
            previous_directory = Path.cwd()
            previous_argv = sys.argv
            previous_run_id = os.environ.get("AUTOMATION_RUN_ID")
            previous_receipt_dir = os.environ.get("GITHUB_API_RECEIPT_DIR")
            try:
                os.chdir(root)
                sys.argv = ["worker.py"]
                os.environ["AUTOMATION_RUN_ID"] = "staging-run-17"
                os.environ["GITHUB_API_RECEIPT_DIR"] = str(root / "receipts")

                class Station:
                    name = "test-station"

                    def __init__(self, **_kwargs):
                        self.token = "token"

                    def run(self):
                        github_client.forgejo_request(self.token, "GET", "/version")

                def response_for(request, timeout):
                    body = b'{"login":"fixture-user"}' if request.full_url.endswith("/user") else b"{}"
                    return Response(body, 200, {"X-RateLimit-Resource": "core"})

                with patch.object(github_client, "urlopen", side_effect=response_for):
                    github_client.run_repositories(Station)
            finally:
                os.chdir(previous_directory)
                sys.argv = previous_argv
                for key, previous in (
                    ("AUTOMATION_RUN_ID", previous_run_id),
                    ("GITHUB_API_RECEIPT_DIR", previous_receipt_dir),
                ):
                    if previous is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = previous

            receipt = root / "receipts/test-station-staging-run-17.jsonl"
            records = [json.loads(line) for line in receipt.read_text().splitlines()]
            self.assertEqual(len(records), 2)
            self.assertEqual({row["station"] for row in records}, {"test-station"})
            self.assertEqual({row["run_id"] for row in records}, {"staging-run-17"})
            self.assertEqual({row["github_login"] for row in records}, {"fixture-user"})

    def test_records_success_quota_and_failed_attempt_without_sensitive_data(self):
        with tempfile.TemporaryDirectory() as directory:
            context = {
                "station": "github-issue-triage",
                "run_id": "run-1",
                "github_login": "factory-user",
                "receipt": Path(directory) / "receipt.jsonl",
            }
            token_context = github_client._REQUEST_RECEIPT.set(context)
            try:
                error = HTTPError(
                    "http://127.0.0.1:31877/api/v1/repos/acme/private/pulls/3/merge?secret=hidden",
                    405, "not allowed", {"X-RateLimit-Remaining": "0", "Retry-After": "12"}, None,
                )
                with patch.object(github_client, "urlopen", side_effect=error):
                    with self.assertRaises(HTTPError):
                        github_client.forgejo_request(
                            "secret-token", "POST", "/repos/acme/private/pulls/3/merge?secret=hidden",
                            body={"Do": "squash"},
                        )
                response = Response(
                    b'{"login":"ignored"}', 200,
                    {"X-RateLimit-Resource": "core", "X-RateLimit-Remaining": "41",
                     "X-RateLimit-Reset": "1700000000", "Retry-After": "3"},
                )
                with patch.object(github_client, "urlopen", return_value=response):
                    github_client.forgejo_request(
                        "secret-token", "GET", "/repos/acme/private/issues/2?token=hidden"
                    )
            finally:
                github_client._REQUEST_RECEIPT.reset(token_context)

            records = [json.loads(line) for line in context["receipt"].read_text().splitlines()]
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0]["operation"], "rest:POST:repos/pulls")
            self.assertEqual(records[0]["response_class"], "4xx")
            self.assertEqual(records[0]["quota_remaining"], "0")
            self.assertEqual(records[1]["operation"], "rest:GET:repos/issues")
            self.assertEqual(records[1]["response_class"], "2xx")
            self.assertEqual(records[1]["quota_remaining"], "41")
            self.assertEqual(records[1]["retry_after"], "3")
            receipt = context["receipt"].read_text()
            for secret in ("secret-token", "secret=hidden", "ignored"):
                self.assertNotIn(secret, receipt)

    def test_records_transport_failure_as_no_response(self):
        with tempfile.TemporaryDirectory() as directory:
            context = {
                "station": "github-pr-reviewer", "run_id": "run-2",
                "github_login": "factory-user", "receipt": Path(directory) / "receipt.jsonl",
            }
            token_context = github_client._REQUEST_RECEIPT.set(context)
            try:
                with patch.object(github_client, "urlopen", side_effect=TimeoutError):
                    with self.assertRaises(TimeoutError):
                        github_client.forgejo_request("token", "GET", "/user")
            finally:
                github_client._REQUEST_RECEIPT.reset(token_context)
            record = json.loads(context["receipt"].read_text())
            self.assertEqual(record["response_class"], "no_response")


if __name__ == "__main__":
    unittest.main()
