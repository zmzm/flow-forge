"""Offline user workflow: one registered checkout, two isolated Trello sources."""

import contextlib
import io
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest import mock
from uuid import uuid4

from tests import _bootstrap as _bootstrap

# isort: split
import flowforge_cli as cli
import flowforge_storage as storage
from flowforge_pool_identity import identity_path, read_valid_identity
from flowforge_trello_client import BoardInfo, RemoteError, TrelloClient, board_locator
from flowforge_trello_setup import add_source, choose_list
from flowforge_trello_state import State, SyncError, all_sources, sources
from tests.support.projects import ProjectCase
from tests.test_trello_client import oid
from tests.test_trello_import import FixtureClient, TrelloCase


class TwoBoards(FixtureClient):
    def __init__(self):
        super().__init__()
        self.boards = {
            "11111111": BoardInfo(oid(20), oid(10), "Notifications", ((oid(30), "MVP queue"),)),
            "22222222": BoardInfo(oid(21), oid(10), "Family Cloud", ((oid(31), "Ready"),)),
        }
        self.items[oid(2)] = replace(
            self.items[oid(1)], id=oid(2), board_id=oid(21), list_id=oid(31)
        )
        self.list_boards[oid(31)] = oid(21)
        self.move = mock.Mock(side_effect=AssertionError("unexpected live write"))
        self.comment = mock.Mock(side_effect=AssertionError("unexpected live write"))

    def discover_board(self, locator):
        return self.boards[board_locator(locator)]


class SourceFlowTests(ProjectCase):
    def setUp(self):
        super().setUp()
        self.client = TwoBoards()
        self.client_patch = mock.patch.object(TrelloClient, "from_env", return_value=self.client)
        self.factory = self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        self.project = self.base / "homelab"
        self.project.mkdir()
        previous = Path.cwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.project)
        self.invoke("add")
        self.ctx = cli.resolve_context("homelab")

    def cmd(self, *args, expected=0):
        return self.invoke("trello", *args, expected=expected)

    def enroll(self):
        return self.cmd("add", "https://trello.com/b/11111111/notifications", "--list", "MVP queue")

    def test_from_add_to_two_isolated_sources_and_repeat(self):
        self.assertEqual(self.cmd("sources")["sources"], [])
        self.factory.assert_not_called()
        self.assertTrue(self.enroll()["created"])
        self.assertFalse(self.enroll()["created"])
        one = self.cmd("pull")
        self.assertEqual([x["card_id"] for x in one["outcomes"]], [oid(1)])
        self.assertTrue(
            self.cmd("add", "22222222", "--list", oid(31), "--source", "family")["created"]
        )
        with mock.patch.object(TrelloClient, "from_env", side_effect=AssertionError("network")):
            listed = self.cmd("sources")["sources"]
            self.assertEqual({x["source"] for x in listed}, {"notifications", "family"})
            self.assertFalse(self.cmd("status", "--source", "family")["confirmed"])
            for verb in ("pull", "push", "status"):
                result = self.cmd(verb, expected=2)
                self.assertEqual(result["reason"], "source_required")
                self.assertIn("family", result["error"])
                self.assertIn("notifications", result["error"])
            self.assertEqual(
                self.cmd("pull", "--source", "other", expected=2)["reason"], "unknown_source"
            )
        family = self.cmd("pull", "--source", "family")
        failed = self.cmd(
            "pull", "--source", "family", "--apply", "--expected-plan", one["digest"], expected=2
        )
        self.assertEqual(failed["reason"], "conflict")
        for alias, digest in [("notifications", one["digest"]), ("family", family["digest"])]:
            self.cmd("pull", "--source", alias, "--apply", "--expected-plan", digest)
        rows = storage.read_tasks_jsonl(self.ctx.tasks_file)
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({r["trello_binding"] for r in rows}), 2)
        self.assertEqual(len({r["task_file"] for r in rows}), 2)
        for alias, card_id in [("family", oid(2)), ("notifications", oid(1))]:
            self.assertEqual(
                {x["card_id"] for x in self.cmd("status", "--source", alias)["cards"]}, {card_id}
            )
            self.assertEqual(
                {x["card_id"] for x in self.cmd("push", "--source", alias)["outcomes"]}, {card_id}
            )
        self.assertEqual(
            self.cmd("pull", "--source", "family")["outcomes"][0]["disposition"], "unchanged"
        )
        self.client.move.assert_not_called()
        self.client.comment.assert_not_called()
        self.assertFalse(list(self.project.iterdir()))

    def test_missing_or_conflicting_selection_never_adds(self):
        result = self.cmd("add", "11111111", expected=2)
        self.assertEqual(result["reason"], "list_required")
        self.assertIn("MVP queue", result["error"])
        self.assertFalse(identity_path(self.ctx).exists())
        self.assertEqual(
            self.cmd("add", "11111111", "--list", "not present", expected=2)["reason"],
            "invalid_list",
        )
        self.enroll()
        with self.assertRaisesRegex(SyncError, "already exists"):
            add_source(
                self.ctx, self.client, "22222222", "notifications", "Ready", interactive=False
            )
        self.assertEqual(
            self.cmd("add", "11111111", "--list", oid(30), "--source", "other", expected=2)[
                "reason"
            ],
            "conflict",
        )
        self.assertEqual(len(sources(self.ctx)), 1)
        self.assertEqual(
            self.cmd("add", "11111111", "--project", "one", "--list", oid(30), expected=2)[
                "reason"
            ],
            "conflict",
        )

    def test_nonempty_unenrolled_queue_requires_explicit_import(self):
        storage.write_tasks_jsonl(
            self.ctx.tasks_file, [{"id": "keep", "title": "Keep", "status": "todo"}]
        )
        before = self.ctx.tasks_file.read_bytes()
        result = self.cmd("add", "11111111", "--list", oid(30), expected=2)
        self.assertIn("pool import", result["error"])
        self.assertEqual(before, self.ctx.tasks_file.read_bytes())
        self.assertFalse(identity_path(self.ctx).exists())
        self.assertFalse(all_sources())

    def test_ambiguous_workspace_requires_explicit_project(self):
        nested = self.project / "nested"
        nested.mkdir()
        self.register("two", nested, self.inbox)
        os.chdir(nested)
        self.assertEqual(self.cmd("sources", expected=2)["reason"], "project_required")
        self.assertEqual(self.cmd("sources", "--project", "homelab")["sources"], [])
        os.chdir(self.base)
        self.assertEqual(self.cmd("sources", expected=2)["reason"], "project_required")

    def test_new_nested_registration_during_discovery_cancels_inferred_add(self):
        nested = self.project / "nested"
        nested.mkdir()
        os.chdir(nested)
        original = self.client.list_board

        def register_nested(list_id):
            self.register("nested", nested, self.inbox)
            return original(list_id)

        with mock.patch.object(self.client, "list_board", side_effect=register_nested):
            result = self.cmd("add", "11111111", "--list", oid(30), expected=2)
        self.assertEqual(result["reason"], "project_required")
        self.assertFalse(identity_path(self.ctx).exists())
        self.assertFalse(identity_path(cli.resolve_context("nested")).exists())
        self.assertFalse(all_sources())
        self.assertTrue(
            self.cmd("add", "11111111", "--project", "homelab", "--list", oid(30))["created"]
        )

    def test_concurrent_add_does_not_replace_binding(self):
        def add(_):
            return add_source(
                self.ctx, self.client, "11111111", "notifications", oid(30), interactive=False
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(add, range(2)))
        self.assertEqual(sorted(x["created"] for x in result), [False, True])
        self.assertEqual(len(sources(self.ctx)), 1)

    def test_no_interactive_input_on_json_and_no_escape_sequences(self):
        raw = self.client.boards["11111111"]
        with mock.patch("sys.stdin", io.StringIO("1\n")), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(choose_list(raw, None, interactive=True), oid(30))
        with mock.patch("sys.stdin", io.StringIO("0\n")), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(SyncError, "No valid list"):
                choose_list(raw, None, interactive=True)
        duplicates = replace(raw, lists=((oid(30), "Ready"), (oid(31), "Ready")))
        with self.assertRaisesRegex(SyncError, "ambiguous"):
            choose_list(duplicates, "Ready", interactive=False)
        self.assertEqual(choose_list(duplicates, oid(31), interactive=False), oid(31))

    def test_mapping_symlinks_and_fifos_rejected(self):
        self.enroll()
        d = self.root / "trello"
        path = next(d.glob("*.json"))
        real = self.base / "original"
        path.rename(real)
        path.symlink_to(real)
        self.assertEqual(self.cmd("status", expected=2)["reason"], "invalid_mapping")
        path.unlink()
        os.mkfifo(path)
        self.assertEqual(self.cmd("status", expected=2)["reason"], "invalid_mapping")


class LegacySourceTests(TrelloCase):
    def test_existing_receipts_stay_in_default_on_second_source(self):
        self.pull()
        original = State.open(self.context)
        mapping_path = self.root / "trello" / (self.mapping["project_id"] + ".json")
        before = mapping_path.read_bytes()
        client = TwoBoards()
        add_source(
            self.context, client, "22222222", "family", "Ready", interactive=False, project="one"
        )
        self.assertEqual(sources(self.context)["default"], original.mapping)
        self.assertEqual(State.open(self.context, "default"), original)
        self.assertEqual(before, mapping_path.read_bytes())
        self.assertEqual(original.card_ids(), {oid(1)})
        self.assertEqual(State.open(self.context, "family").card_ids(), set())
        self.assertEqual(read_valid_identity(self.context), original.identity)
        self.assertEqual(
            self.invoke("trello", "status", "--project", "one", expected=2)["reason"],
            "source_required",
        )

    def test_conflicting_board_or_binding_anywhere_fails_closed(self):
        d = self.root / "trello"
        extra = d / f"{self.mapping['project_id']}.copy.json"
        for collision in ("board_id", "binding_id"):
            data = {**self.mapping, "board_id": oid(21), "binding_id": str(uuid4())}
            data[collision] = self.mapping[collision]
            storage.atomic_json(extra, data)
            with self.assertRaisesRegex(SyncError, "conflicting"):
                sources(self.context)


class DiscoveryTests(unittest.TestCase):
    def test_get_only_fixed_origin_and_verified_open_lists(self):
        replies = [
            dict(
                id=oid(20),
                idOrganization=oid(10),
                name="Project A",
                shortLink="abcd1234",
                closed=False,
            ),
            [dict(id=oid(30), idBoard=oid(20), closed=False, name="Ready")],
        ]
        for locator in (
            "https://trello.com/b/abcd1234",
            "https://trello.com/b/abcd1234/title",
            oid(20),
        ):
            urls = []

            def open_request(request, timeout, urls=urls):
                urls.append(request.full_url)
                self.assertEqual(request.method, "GET")
                self.assertNotIn("secret", request.full_url)
                self.assertIn("secret", request.get_header("Authorization"))
                return io.BytesIO(json.dumps(replies[len(urls) - 1]).encode())

            result = TrelloClient(
                "secretkey", "secrettoken", transport=open_request
            ).discover_board(locator)
            self.assertEqual(result.lists, ((oid(30), "Ready"),))
            self.assertTrue(all(u.startswith("https://api.trello.com/1/boards/") for u in urls))
        for bad in (
            "http://trello.com/b/abcd1234",
            "https://example.com/b/abcd1234",
            "https://trello.com/b/abcd1234?token=secret",
            "../abcd1234",
            "https://user:pw@trello.com/b/abcd1234",
            "https://trello.com/b/abcd1234/../../secrets",
        ):
            responder = mock.Mock()
            with self.assertRaises(RemoteError):
                TrelloClient("secretkey", "secrettoken", transport=responder).discover_board(bad)
            responder.assert_not_called()

    def test_mismatched_list_and_unprintable_names_are_rejected(self):
        board = dict(
            id=oid(20), idOrganization=oid(10), name="demo", shortLink="abcd1234", closed=False
        )
        good = dict(id=oid(30), idBoard=oid(20), closed=False, name="Ready")
        for b, lists in [
            (dict(board, shortLink="wrong"), [good]),
            (dict(board, closed=True), [good]),
            (board, [dict(good, idBoard=oid(21))]),
            (board, [dict(good, closed=True)]),
            (board, [dict(good, name=b"\\x1b".decode("unicode_escape"))]),
            (board, [good, good]),
        ]:
            responses = iter([b, lists])

            def opener(request, timeout, responses=responses):
                return io.BytesIO(json.dumps(next(responses)).encode())

            with self.assertRaises(RemoteError):
                TrelloClient("key", "token", transport=opener).discover_board("abcd1234")
