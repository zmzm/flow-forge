from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split
import flowforge_pool_migration as migration
import flowforge_storage as storage
import flowforge_trello as sync
import pipeline_runner
from flowforge_config import resolve_context
from flowforge_pool_identity import identity_path, read_valid_identity
from flowforge_trello_client import RemoteCard, RemoteError
from tests.support.projects import ProjectCase
from tests.test_trello_client import oid


class FixtureClient:
    def __init__(self):
        self.items = {
            oid(1): RemoteCard(oid(1), oid(20), oid(30), "Task", "Body", False, "example")
        }
        self.activity = {}
        self.list_boards = {}

    def cards(self, board_id):
        return iter(
            item for item in self.items.values() if item.board_id == board_id and not item.closed
        )

    def card(self, card_id):
        if card_id not in self.items:
            raise RemoteError("inaccessible", "Missing card")
        return self.items[card_id]

    def actions(self, card_id):
        return iter(self.activity.get(card_id, []))

    def writer(self):
        return oid(40)

    def board_workspace(self, board_id):
        return oid(10)

    def list_board(self, list_id):
        return self.list_boards.get(list_id, oid(20))

    def update(self, **fields):
        self.items[oid(1)] = replace(self.items[oid(1)], **fields)


def fixture_mapping(context, board=20):
    identity = read_valid_identity(context)
    return dict(
        schema_version=1,
        binding_id=str(identity.queue_id),
        project_id=str(identity.project_id),
        workspace_id=oid(10),
        board_id=oid(board),
        ready_list_id=oid(30),
        status_lists={"review": oid(31), "done": oid(32), "running": oid(33)},
        publish_results=True,
    )


class TrelloCase(ProjectCase):
    def setUp(self):
        super().setUp()
        self.client = FixtureClient()
        self.mapping = self.configure(self.context)

    def configure(self, context, board=20):
        storage.write_tasks_jsonl(context.tasks_file, [])
        migration.apply_import(context, actor="fixture")
        identity = read_valid_identity(context)
        self.assertIsNotNone(identity)
        value = fixture_mapping(context, board)
        self.write_mapping(value)
        return value

    def write_mapping(self, value):
        storage.atomic_json(self.root / "trello" / (value["project_id"] + ".json"), value)

    def pull(self):
        plan = sync.preview_pull(self.context, self.client)
        return sync.apply_pull(self.context, self.client, plan.digest)

    def rows(self):
        return storage.read_tasks_jsonl(self.context.tasks_file)


class ImportTests(TrelloCase):
    def test_preview_and_repeat_opt_in_and_admission(self):
        self.client.items[oid(2)] = replace(self.client.items[oid(1)], id=oid(2), list_id=oid(31))
        before = {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        plan = sync.preview_pull(self.context, self.client)
        self.assertEqual(before, {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()})
        self.assertEqual(plan.outcomes[0].disposition, "import")
        self.pull()
        self.assertEqual(len(self.rows()), 1)
        row = self.rows()[0]
        self.assertTrue(Path(row["task_file"]).is_file())
        self.assertEqual(self.pull().outcomes[0].disposition, "unchanged")
        with self.assertRaises(storage.QueuePolicyError):
            storage.require_legacy_admission(self.context.tasks_file, row)
        self.assertIsNone(
            pipeline_runner.select_automatic_legacy_todo(
                self.rows(), self.context.tasks_file
            ).task_index
        )
        self.assertFalse((self.workspace / "calls.jsonl").exists())

    def test_stale_preview_and_aba(self):
        plan = sync.preview_pull(self.context, self.client)
        self.client.update(description="B")
        with self.assertRaisesRegex(ValueError, "preview"):
            sync.apply_pull(self.context, self.client, plan.digest)
        self.pull()
        first = self.rows()[0]["task_file"]
        self.client.update(description="A")
        self.pull()
        self.client.update(description="B")
        self.pull()
        self.assertNotEqual(first, self.rows()[0]["task_file"])
        self.assertTrue(Path(first).exists())
        self.assertTrue(self.rows()[0]["source_changed"])

    def test_running_then_archive_and_access_loss(self):
        self.pull()
        original = self.rows()[0]
        storage.update_task(self.context.tasks_file, original["id"], {"status": "running"})
        self.client.update(description="new input")
        self.assertEqual(self.pull().outcomes[0].disposition, "deferred")
        self.client.update(closed=True)
        self.assertEqual(self.pull().outcomes[0].detail, "archived")
        self.client.items.clear()
        self.assertEqual(self.pull().outcomes[0].detail, "inaccessible")
        self.assertEqual(self.rows()[0]["task_file"], original["task_file"])

    def test_direct_local_edit_conflicts(self):
        self.pull()
        path = Path(self.rows()[0]["task_file"])
        path.write_text("local edit")
        self.client.update(description="remote edit")
        self.assertEqual(self.pull().outcomes[0].disposition, "conflict")
        self.assertEqual(path.read_text(), "local edit")

    def test_recover_import_at_both_crash_points(self):
        for point in ("_write_snapshot", "_finish_import"):
            with self.subTest(point=point):
                self.client.update(description=point)
                with mock.patch.object(sync, point, side_effect=RuntimeError("crash")):
                    with self.assertRaisesRegex(RuntimeError, "crash"):
                        self.pull()
                self.pull()
                self.assertEqual(len(self.rows()), 1)
                self.assertIn(point, Path(self.rows()[0]["task_file"]).read_text())

    def test_binding_collision_and_cross_board_transfer(self):
        self.pull()
        other_workspace = self.base / "other"
        other_workspace.mkdir()
        other_inbox = self.base / "other-inbox"
        other_inbox.mkdir()
        self.register("two", other_workspace, other_inbox)
        other = resolve_context("two")
        mapping = self.configure(other, board=21)
        self.client.list_boards[oid(34)] = oid(21)
        mapping["ready_list_id"] = oid(34)
        self.write_mapping(mapping)
        self.client.update(board_id=oid(21), list_id=oid(34))
        self.assertEqual(self.pull().outcomes[0].detail, "board_transfer")
        self.assertEqual(sync.preview_pull(other, self.client).outcomes[0].disposition, "conflict")
        mapping["board_id"] = oid(20)
        self.write_mapping(mapping)
        with self.assertRaisesRegex(ValueError, "mapping"):
            sync.preview_pull(other, self.client)

    def test_identity_and_local_id_collision(self):
        path = identity_path(self.context)
        data = path.read_bytes()
        path.unlink()
        with self.assertRaisesRegex(ValueError, "identity"):
            sync.preview_pull(self.context, self.client)
        path.write_bytes(data)
        task_id = sync.State.open(self.context).binding(oid(1)).task.local_id
        local = {"id": task_id, "title": "local", "task_file": str(self.task())}
        storage.write_tasks_jsonl(self.context.tasks_file, [local])
        self.assertEqual(self.pull().outcomes[0].disposition, "conflict")
        self.assertEqual(self.rows()[0], local)

    def test_bad_receipt_schema_blocks_queue_update(self):
        from flowforge_trello_state import write_record

        self.pull()
        state = sync.State.open(self.context)
        ledger = state.read_card(oid(1))
        ledger["receipt"]["generation"] = "../corrupt"
        write_record(state.card_path(oid(1)), ledger)
        before = self.context.tasks_file.read_bytes()
        with self.assertRaisesRegex(ValueError, "card binding"):
            self.pull()
        self.assertEqual(self.context.tasks_file.read_bytes(), before)
