import base64
import unittest

import httpx

from pam_agent.source import SourceError, read_snapshot, source_files

COMMIT, TREE, BLOB = (c * 40 for c in "abc")
PATH = "src/header.ts"


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.entry = {"path": PATH, "sha": BLOB, "mode": "100644", "type": "blob"}
        self.tree = {
            "sha": TREE,
            "truncated": False,
            "tree": [
                {"path": "src", "type": "tree", "mode": "040000"},
                self.entry,
                {"path": "unrequested.ts", "mode": "100644", "type": "blob"},
            ],
        }
        self.routes = {
            "ref/heads/main": {
                "ref": "refs/heads/main",
                "object": {"type": "commit", "sha": COMMIT},
            },
            f"commits/{COMMIT}": {"sha": COMMIT, "tree": {"sha": TREE}},
            f"trees/{TREE}?recursive=1": self.tree,
        }
        self.set_content(b"export const title = 'Hello'")
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))
        self.addCleanup(self.client.close)

    def set_content(self, content):
        self.entry["size"] = len(content)
        self.routes[f"blobs/{BLOB}"] = {
            "sha": BLOB,
            "encoding": "base64",
            "content": base64.encodebytes(content).decode(),
        }

    def handle(self, request):
        self.assertEqual(request.method, "GET")
        root = "https://api.github.com/repos/example/site/git/"
        self.assertTrue(str(request.url).startswith(root))
        route = str(request.url).removeprefix(root)
        self.calls.append(route)
        return httpx.Response(200, json=self.routes[route])

    def fetch(self, *paths):
        return read_snapshot(
            self.client,
            token="test-credential",
            repo="example/site",
            base="main",
            files=paths,
            allowed_paths=("src/",),
            max_source_bytes=128 * 1024,
        )

    def test_resolves_once_and_reads_only_requested_blobs(self):
        self.assertEqual(self.fetch(PATH), (COMMIT, {PATH: "export const title = 'Hello'"}))
        self.assertEqual(self.calls, list(self.routes))

    def test_refuses_unsafe_selections_before_network_access(self):
        for selection in [
            (PATH, PATH),
            ("src/../config.py",),
            ("src/.env.json",),
            ("outside/index.ts",),
            ("src/file.zip",),
            tuple(f"src/{i}.js" for i in range(1001)),
        ]:
            with self.subTest(selection=selection), self.assertRaises(SourceError):
                self.fetch(*selection)
        self.assertEqual(self.calls, [])

    def test_no_blobs_for_links_submodules_incomplete_or_large_snapshots(self):
        for mode in ("120000", "160000", "100755"):
            self.entry["mode"] = mode
            with self.subTest(mode=mode), self.assertRaises(SourceError):
                self.fetch(PATH)
        self.entry["mode"] = "100644"
        with self.assertRaises(SourceError):
            self.fetch(PATH, "src/missing.ts")
        self.tree["truncated"] = True
        with self.assertRaises(SourceError):
            self.fetch(PATH)
        self.tree["truncated"] = False
        self.entry["size"] = 64 * 1024 + 1
        self.tree["tree"].append({**self.entry, "path": "src/another.ts"})
        with self.assertRaises(SourceError):
            self.fetch(PATH, "src/another.ts")
        self.assertNotIn(f"blobs/{BLOB}", self.calls)

    def test_rejects_binary_credentials_and_external_pointers(self):
        for data in (
            b"\xff",
            b"\x00",
            b"test-credential",
            b"version https://git-lfs.github.com/spec/v1",
        ):
            self.set_content(data)
            with self.subTest(data=data), self.assertRaises(SourceError):
                self.fetch(PATH)

    def test_rejects_blob_from_different_snapshot(self):
        self.routes[f"blobs/{BLOB}"]["sha"] = "e" * 40
        with self.assertRaises(SourceError):
            self.fetch(PATH)

    def test_empty_selection_discovers_only_allowed_source(self):
        revision, files = self.fetch()
        self.assertEqual(revision, COMMIT)
        self.assertEqual(list(files), [PATH])

    def test_planner_gets_allowed_file_names_without_reading_blobs(self):
        self.tree["tree"].extend(
            [
                {"path": "src/id_rsa.ts", "type": "blob", "mode": "100644"},
                {"path": "src/link.ts", "type": "blob", "mode": "120000"},
                {"path": "src/image.png", "type": "blob", "mode": "100644"},
            ]
        )
        result = source_files(
            self.client,
            token="test-credential",
            repo="example/site",
            base="main",
            allowed_paths=("src/",),
        )
        self.assertEqual(result, [PATH])
        self.assertNotIn(f"blobs/{BLOB}", self.calls)
