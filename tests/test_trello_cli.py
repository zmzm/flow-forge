import os
from unittest import mock

import flowforge_storage as storage
from flowforge_trello_client import RemoteAction, TrelloClient
from tests.test_trello_client import oid
from tests.test_trello_import import TrelloCase


class TrelloCliTests(TrelloCase):
    def call(self, operation, *args, expected=0):
        with mock.patch.object(TrelloClient, "from_env", return_value=self.client):
            return self.invoke("trello", operation, "--project", "one", *args, expected=expected)

    def test_explicit_project_status_and_auth_diagnostics(self):
        missing = self.invoke("trello", "status", expected=2)
        self.assertEqual(missing["reason"], "project_required")
        status = self.call("status")
        self.assertEqual(status["project"], "one")
        self.assertFalse(status["confirmed"])
        with mock.patch.dict(
            os.environ, {"FLOWFORGE_TRELLO_API_KEY": "", "FLOWFORGE_TRELLO_API_TOKEN": ""}
        ):
            missing = self.invoke("trello", "pull", "--project", "one", expected=2)
        self.assertEqual(missing["reason"], "auth_required")
        self.write_mapping({**self.mapping, "publish_results": "yes"})
        self.assertEqual(self.call("status", expected=2)["reason"], "invalid_mapping")

    def test_pull_preview_and_digest_bound_apply(self):
        snapshot = {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        plan = self.call("pull")
        self.assertEqual(snapshot, {p: p.read_bytes() for p in self.base.rglob("*") if p.is_file()})
        self.assertEqual(self.call("pull", "--apply", expected=2)["reason"], "plan_required")
        conflict = self.call("pull", "--apply", "--expected-plan", "wrong", expected=2)
        self.assertEqual(conflict["reason"], "conflict")
        applied = self.call("pull", "--apply", "--expected-plan", plan["digest"])
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["outcomes"][0]["disposition"], "imported")
        self.assertTrue(self.call("status")["confirmed"])
        self.assertEqual(self.call("status")["trello_schema_version"], 1)
        self.invoke("sync", "--project", "one")
        self.assertNotIn("source_missing", self.rows()[0])
        self.assertFalse((self.workspace / "calls.jsonl").exists())

    def test_push_preview_apply_and_partial(self):
        self.pull()
        row = self.rows()[0]
        storage.update_task(self.context.tasks_file, row["id"], {"status": "done"})

        def move(card, target):
            old = self.client.card(card).list_id
            self.client.update(list_id=target)
            self.client.activity[card] = [
                RemoteAction(oid(51), "updateCard", oid(40), {"old": {"idList": old}})
            ]

        self.client.move = mock.Mock(side_effect=move)
        plan = self.call("push")
        self.assertTrue(plan["partial"])
        self.client.move.assert_not_called()
        result = self.call("push", "--apply", "--expected-plan", plan["digest"], expected=1)
        self.assertEqual(
            {value["disposition"] for value in result["outcomes"]},
            {"acknowledged", "acceptance_unavailable"},
        )
        self.client.move.assert_called_once()
