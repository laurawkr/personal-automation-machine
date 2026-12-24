import json
import unittest

import httpx

from pam_agent.github import GitHubClient
from pam_agent.publisher import PublicationError, Publisher

COMMIT, TREE, NEW_TREE, HEAD = (c * 40 for c in "abcd")
BRANCH = "pam/job-37-ac784932d5d7"
TOKEN = "fixture-credential"


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.tree = {
            "sha": TREE,
            "truncated": False,
            "tree": [
                {"path": "src", "mode": "040000", "type": "tree"},
                {"path": "src/a.py", "mode": "100644", "type": "blob"},
            ],
        }
        self.routes = {
            "": {"default_branch": "main"},
            "/git/ref/heads/main": {
                "ref": "refs/heads/main",
                "object": {"type": "commit", "sha": COMMIT},
            },
            f"/git/ref/heads/{BRANCH}": httpx.Response(404),
            f"/git/commits/{COMMIT}": {"sha": COMMIT, "tree": {"sha": TREE}},
            f"/git/trees/{TREE}?recursive=1": self.tree,
            "/git/trees": {"sha": NEW_TREE},
            "/git/commits": {"sha": HEAD},
            "/git/refs": {"ref": f"refs/heads/{BRANCH}", "object": {"sha": HEAD}},
            "/pulls": {"number": 21, "head": {"sha": HEAD}, "base": {"ref": "main"}},
        }
        self.http = httpx.Client(
            transport=httpx.MockTransport(self.respond),
            follow_redirects=True,
            headers={"X-Internal": "private"},
            params={"secret": "private"},
        )
        self.addCleanup(self.http.close)
        self.publisher = Publisher(self.http, TOKEN)

    def respond(self, request):
        root = "https://api.github.com/repos/example/project"
        self.assertTrue(str(request.url).startswith(root))
        self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
        self.assertNotIn("x-internal", request.headers)
        route = str(request.url).removeprefix(root)
        self.calls.append(
            (request.method, route, json.loads(request.content) if request.content else None)
        )
        value = self.routes[route]
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200 if request.method == "GET" else 201, json=value)

    def publish(self, **kwargs):
        params = dict(
            repo="example/project",
            base="main",
            base_sha=COMMIT,
            branch=BRANCH,
            title="Edit source",
            body="Summary",
            changes={"src/a.py": "pass"},
            allowed_paths=("src/",),
        )
        return self.publisher.publish(**(params | kwargs))

    def test_only_creates_a_tree_commit_fresh_branch_and_pr(self):
        self.assertEqual(self.publish(), "https://github.com/example/project/pull/21")
        writes = [(route, data) for method, route, data in self.calls if method != "GET"]
        self.assertEqual(
            [route for route, _ in writes], ["/git/trees", "/git/commits", "/git/refs", "/pulls"]
        )
        self.assertEqual(
            writes[0][1],
            {
                "base_tree": TREE,
                "tree": [
                    {"path": "src/a.py", "type": "blob", "mode": "100644", "content": "pass"},
                ],
            },
        )
        self.assertEqual(writes[1][1]["parents"], [COMMIT])
        self.assertEqual(writes[2][1], {"ref": f"refs/heads/{BRANCH}", "sha": HEAD})
        self.assertEqual(writes[3][1]["head"], BRANCH)
        self.assertEqual(writes[3][1]["base"], "main")
        self.assertTrue(all(method in {"GET", "POST"} for method, _, _ in self.calls))

    def test_assigns_created_pull_request_to_configured_human(self):
        self.routes["/issues/21/assignees"] = {"assignees": [{"login": "reviewer"}]}
        self.publisher.assign("example/project", 21, "reviewer")
        self.assertEqual(
            self.calls, [("POST", "/issues/21/assignees", {"assignees": ["reviewer"]})]
        )
        for method, route in [("PATCH", "/pulls/21/merge"), ("POST", "/issues/21/comments")]:
            with self.assertRaises(PublicationError):
                self.publisher._api.request(
                    "example/project" + route, {"body": "unsupported"}, method=method
                )

    def test_rejects_unsafe_or_unbounded_input_before_network(self):
        cases = [
            {"branch": "main"},
            {"branch": "pam/../main"},
            {"base": BRANCH},
            {"base_sha": "HEAD"},
            {"repo": "example/project?query"},
            {"repo": "owner/../other"},
            {"title": "Test\nBody"},
            {"body": TOKEN},
            {"changes": {}},
            {"changes": {"src/a": "x" * (128 * 1024 + 1)}},
            {"changes": {f"src/f{i}": "x" for i in range(1001)}},
            {"changes": {f"src/f{i}": "x" * 110000 for i in range(5)}},
            {"changes": {"src/a": "a", "src/a/b": "b"}},
            {"changes": {"src/a": "a", "src/A": "b"}},
            {"changes": {"src/a": "secret = 'fixture-value'"}},
            {"changes": {"src/a": "https://name:password@example.org"}},
            {"changes": {"src/a": "bad\x00data"}},
        ]
        for path in (
            "srcx/a",
            "/src/a",
            "src/../file",
            "src/.env",
            "src/id_rsa",
            "src/credentials.json",
            "src/.github/workflows/job.yml",
            "src/a\\b",
        ):
            cases.append({"changes": {path: "text"}})
        for index, case in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(PublicationError):
                self.publish(**case)
        self.assertEqual(self.calls, [])

    def test_stale_snapshot_existing_ref_and_unsafe_trees_block_all_writes(self):
        for route, replacement in [
            ("", {"default_branch": BRANCH}),
            (
                "/git/ref/heads/main",
                {"ref": "refs/heads/main", "object": {"type": "commit", "sha": HEAD}},
            ),
            (f"/git/ref/heads/{BRANCH}", {"ref": f"refs/heads/{BRANCH}"}),
            (f"/git/trees/{TREE}?recursive=1", {**self.tree, "truncated": True}),
        ]:
            saved = self.routes[route]
            self.routes[route] = replacement
            with self.subTest(route=route), self.assertRaises(PublicationError):
                self.publish()
            self.routes[route] = saved
        for mode in ("120000", "160000", "100644"):
            self.tree["tree"][0]["mode"] = mode
            with self.subTest(mode=mode), self.assertRaises(PublicationError):
                self.publish()
        self.assertTrue(all(method == "GET" for method, _, _ in self.calls))

    def test_no_force_update_after_branch_race(self):
        self.routes["/git/refs"] = httpx.Response(422, text=TOKEN)
        with self.assertRaises(PublicationError) as error:
            self.publish()
        self.assertNotIn(TOKEN, str(error.exception))
        self.assertEqual(self.calls[-1][1], "/git/refs")
        self.assertEqual(sum(route == "/git/refs" for _, route, _ in self.calls), 1)

    def test_transport_denies_other_writes_redirects_and_oversized_responses(self):
        api = GitHubClient(self.http, TOKEN)
        for route, payload in (("pulls/21/merge", {}), ("git/refs", {"ref": "refs/heads/main"})):
            with self.assertRaises(PublicationError):
                api.request(f"example/project/{route}", payload)
        self.assertEqual(self.calls, [])
        with self.assertRaises(PublicationError):
            api.request("example/project", max_response_bytes=3)
        self.routes[""] = httpx.Response(307, headers={"location": "https://example.invalid/"})
        with self.assertRaises(PublicationError):
            self.publish()
        self.assertEqual(len(self.calls), 2)

    def test_append_to_recorded_branch_with_no_force_or_merge(self):
        self.routes[f"/git/ref/heads/{BRANCH}"] = {
            "ref": f"refs/heads/{BRANCH}",
            "object": {"sha": COMMIT},
        }
        self.routes["/pulls/21"] = {
            "state": "open",
            "merged": False,
            "base": {"ref": "main"},
            "head": {"ref": BRANCH, "repo": {"full_name": "example/project"}},
        }
        self.routes[f"/git/refs/heads/{BRANCH}"] = httpx.Response(
            200, json={"object": {"sha": HEAD}}
        )
        url, revision = self.publisher.update(
            "example/project",
            "main",
            COMMIT,
            BRANCH,
            21,
            "Apply review",
            {"src/a.py": "pass"},
            ("src/",),
        )
        self.assertEqual(revision, HEAD)
        self.assertTrue(url.endswith("/pull/21"))
        writes = [
            (method, route, payload) for method, route, payload in self.calls if method != "GET"
        ]
        self.assertEqual([method for method, _, _ in writes], ["POST", "POST", "PATCH"])
        self.assertEqual(writes[-1][2], {"sha": HEAD, "force": False})
        self.assertEqual(writes[1][2]["parents"], [COMMIT])

    def test_check_results_bound_to_requested_commit(self):
        self.routes[f"/commits/{COMMIT}/check-runs"] = {
            "total_count": 1,
            "check_runs": [
                {
                    "head_sha": COMMIT,
                    "name": "build",
                    "status": "completed",
                    "conclusion": "success",
                    "html_url": "https://github.com/example/project/actions/runs/1",
                }
            ],
        }
        self.routes[f"/commits/{COMMIT}/status"] = {"sha": COMMIT, "statuses": []}
        for conclusion, expected in [
            ("success", "success"),
            ("failure", "failure"),
            (None, "failure"),
        ]:
            self.routes[f"/commits/{COMMIT}/check-runs"]["check_runs"][0]["conclusion"] = conclusion
            self.assertEqual(
                self.publisher._api.checks("example/project", COMMIT)["state"], expected
            )
        self.routes[f"/commits/{COMMIT}/check-runs"]["check_runs"][0]["status"] = "in_progress"
        self.assertEqual(self.publisher._api.checks("example/project", COMMIT)["state"], "pending")
        self.routes[f"/commits/{COMMIT}/status"]["sha"] = HEAD
        with self.assertRaises(PublicationError):
            self.publisher._api.checks("example/project", COMMIT)
