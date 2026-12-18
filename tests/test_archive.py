"""Offline checks for project-bound, bounded archived log reads."""

import json
import os
from unittest import mock

from tests import _bootstrap as _bootstrap

# isort: split

import flowforge_archive as archive
import flowforge_sections as sections
import flowforge_storage as storage
import flowforge_sync as discovery
from tests.support.projects import ProjectCase


class ArchiveTests(ProjectCase):
    def setUp(self):
        super().setUp()
        self.task()
        discovery.sync(self.context)
        self.row = storage.read_tasks_jsonl(self.context.tasks_file)[0]
        self.task_id = self.row["id"]
        self.attempt = "20261218_142000_" + "a" * 32 + "_" + self.task_id
        root = self.context.runs_dir
        root.mkdir(parents=True, exist_ok=True)
        self.log = root / (self.attempt + ".log")
        self.header = f"Task {self.task_id}, attempt {self.attempt}\n"
        self.row.update(last_run_log=str(self.log))
        self.save()

    def save(self):
        storage.write_tasks_jsonl(self.context.tasks_file, [self.row])

    def read(self):
        return sections.load_saved_log(self.context, self.task_id)

    def test_scoped_legacy_reference_and_partial_metrics(self):
        usage = {
            "type": "step_finish",
            "sessionID": "selected",
            "part": {
                "type": "step-finish",
                "sessionID": "selected",
                "tokens": {"input": 12, "output": 0},
            },
        }
        model = {
            "type": "message.updated",
            "properties": {
                "info": {"role": "assistant", "modelID": "actual-v1", "sessionID": "selected"}
            },
        }
        self.log.write_text(self.header + json.dumps(usage) + "\n" + json.dumps(model))
        self.row["history"] = [
            {
                "session_id": "selected",
                "attempt_id": self.attempt,
                "log_path": str(self.log),
                "duration_sec": 6.25,
            }
        ]
        self.save()
        before = self.context.tasks_file.read_bytes()
        details = self.read()
        for value in ("input=12, output=0", "6.25 s", "Last reported model: actual-v1"):
            self.assertIn(value, details)
        self.assertNotIn("total=", details)
        self.assertEqual(self.context.tasks_file.read_bytes(), before)
        self.log.unlink()
        self.assertIn("6.25 s", self.read())
        self.row["attempt_id"] = "another"
        self.save()
        self.assertNotIn("actual-v1", self.read())

    def test_untyped_or_wrong_session_events_do_not_produce_model_or_token_metrics(self):
        events = [
            {"info": {"role": "assistant", "modelID": "bogus"}},
            {
                "type": "step_finish",
                "sessionID": "unrelated",
                "part": {"type": "step-finish", "sessionID": "unrelated", "tokens": {"total": 777}},
            },
        ]
        self.log.write_text(self.header + "\n".join(map(json.dumps, events)))
        self.row.update(attempt_id=self.attempt, session_id="selected")
        self.save()
        summary = self.read().split("Saved log (")[0]
        self.assertNotIn("bogus", summary)
        self.assertNotIn("777", summary)

    def test_ownership_path_and_leaf_fences(self):
        self.log.write_text("Task other, attempt foreign\nforeign bytes")
        self.assertNotIn("foreign bytes", self.read())
        outside = self.base / self.log.name
        outside.write_text(self.header + "private outside")
        self.row["last_run_log"] = str(outside)
        self.save()
        self.assertNotIn("private outside", self.read())
        self.row["last_run_log"] = str(self.log)
        self.save()
        self.log.unlink()
        self.log.symlink_to(outside)
        self.assertNotIn("private outside", self.read())
        self.log.unlink()
        os.link(outside, self.log)
        self.assertNotIn("private outside", self.read())
        self.log.unlink()
        os.mkfifo(self.log)
        self.assertIn("unavailable", self.read())
        self.log.unlink()
        parent = self.log.parent
        parent.rmdir()
        parent.symlink_to(outside.parent, target_is_directory=True)
        self.assertNotIn("private outside", self.read())

    def test_bounded_literal_tail_unknown_counts_and_shared_directory(self):
        self.log.write_bytes(
            (
                self.header
                + "private first\n"
                + "x" * 25000
                + "\nraw [red]markup[/] \x1b[2J\r\x07 end\n"
            ).encode()
        )
        text = self.read()
        self.assertLess(len(text), 17500)
        self.assertIn("bounded tail", text)
        self.assertIn("raw [red]markup[/]", text)
        for value in ("private first", "\x1b", "\r", "\x07"):
            self.assertNotIn(value, text)
        self.assertIn("not recorded", text)
        ws = self.base / "other"
        ws.mkdir()
        self.register(
            "two", ws, tasks_file=self.base / "other.jsonl", runs_dir=self.context.runs_dir
        )
        with mock.patch.object(archive, "_tail", side_effect=AssertionError("read shared file")):
            self.assertIn("exclusive", self.read())
