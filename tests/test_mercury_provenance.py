import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mercury.gateway import handle_mercury_event
from mercury.provenance import footer, read_turn_provenance

MIND = "59733dfb61c64179a76447754278e401"
OTHER_MIND = "0123456789abcdef0123456789abcdef"
REPLY = "attrib-probe-3"

# Mirrors the host's own store (personal/conversations.py): card-chat turns in ``turns``
# and their host-recorded snapshot in ``turn_provenance``.
_TURNS_DDL = (
    "CREATE TABLE turns(id TEXT PRIMARY KEY, chat TEXT NOT NULL, created TEXT NOT NULL, "
    "question TEXT NOT NULL, answer TEXT, error TEXT, core TEXT NOT NULL, state TEXT NOT NULL, "
    "capture INTEGER NOT NULL, evidence TEXT NOT NULL DEFAULT '[]', "
    "steers TEXT NOT NULL DEFAULT '[]')")
_PROVENANCE_DDL = "CREATE TABLE turn_provenance(turn TEXT PRIMARY KEY, snapshot TEXT NOT NULL)"


def _snapshot(**overrides):
    snap = {"core": "Mercury · DeepSeek", "runtime": "card-chat", "runtimeName": "Mercury · DeepSeek",
            "provider": "openai-compatible", "modelProvider": "Mercury Upstream",
            "model": "deepseek/deepseek-v4.1-flash-1214",
            "presetId": "2a5faefab02f4c639970589466ff676d", "sessionId": "be0aa2cd"}
    snap.update(overrides)
    return json.dumps(snap)


class ProvenanceReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _write(self, rows, *, mind=MIND):
        path = self.root / f"chat-{mind}.sqlite3"
        db = sqlite3.connect(path)
        db.execute(_TURNS_DDL)
        db.execute(_PROVENANCE_DDL)
        for row in rows:
            db.execute(
                "INSERT INTO turns(id, chat, created, question, answer, error, core, state, capture) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (row["id"], "c1", "2026-01-01T00:00:00+00:00", "q", row.get("answer"), None,
                 row.get("core", "card-chat"), "done", 1))
            if row.get("snapshot") is not None:
                db.execute("INSERT INTO turn_provenance(turn, snapshot) VALUES(?,?)",
                           (row["id"], row["snapshot"]))
        db.commit()
        db.close()
        return path

    def test_reads_the_snapshot_recorded_for_the_exact_reply(self):
        self._write([{"id": "t1", "answer": REPLY, "snapshot": _snapshot()}])
        recorded = read_turn_provenance(self.root, MIND, REPLY)
        self.assertEqual(recorded["model"], "deepseek/deepseek-v4.1-flash-1214")
        self.assertEqual(recorded["presetId"], "2a5faefab02f4c639970589466ff676d")

    def test_unknown_reply_returns_none(self):
        self._write([{"id": "t1", "answer": REPLY, "snapshot": _snapshot()}])
        self.assertIsNone(read_turn_provenance(self.root, MIND, "some other reply"))

    def test_non_card_chat_turn_is_not_attributed(self):
        self._write([{"id": "t1", "answer": REPLY, "core": "chat", "snapshot": _snapshot()}])
        self.assertIsNone(read_turn_provenance(self.root, MIND, REPLY))

    def test_missing_store_returns_none(self):
        self.assertIsNone(read_turn_provenance(self.root, MIND, REPLY))
        # An existing store for a different mind must not be attributed either.
        self.assertIsNone(read_turn_provenance(self.root, OTHER_MIND, REPLY))

    def test_malformed_mind_id_returns_none_without_touching_the_store(self):
        self._write([{"id": "t1", "answer": REPLY, "snapshot": _snapshot()}])
        self.assertIsNone(read_turn_provenance(self.root, "not-a-mind", REPLY))
        self.assertIsNone(read_turn_provenance(self.root, None, REPLY))

    def test_turn_recorded_without_provenance_returns_none(self):
        self._write([{"id": "t1", "answer": REPLY, "snapshot": None}])
        self.assertIsNone(read_turn_provenance(self.root, MIND, REPLY))

    def test_newest_matching_turn_wins(self):
        self._write([
            {"id": "old", "answer": REPLY, "snapshot": _snapshot(model="stale/model")},
            {"id": "new", "answer": REPLY, "snapshot": _snapshot(model="fresh/model")},
        ])
        self.assertEqual(read_turn_provenance(self.root, MIND, REPLY)["model"], "fresh/model")


class FooterTests(unittest.TestCase):
    def _recorded(self, **overrides):
        return json.loads(_snapshot(**overrides))

    def test_names_the_host_recorded_core_and_model(self):
        recorded = self._recorded()
        selected = {"id": recorded["presetId"], "name": "Mercury · DeepSeek",
                    "model": recorded["model"]}
        text = footer(selected, recorded)
        self.assertIn("Mercury host-recorded provenance:", text)
        self.assertIn("Mercury · DeepSeek", text)
        self.assertIn(recorded["model"], text)
        self.assertIn("2a5faefa", text)
        self.assertNotIn("discrepancy", text)
        self.assertNotIn("unavailable", text)

    def test_reports_a_routing_discrepancy_against_the_selected_card(self):
        recorded = self._recorded()
        selected = {"id": "deadbeef0000000000000000000000ff", "name": "Mercury · Other",
                    "model": "openai/gpt-5"}
        text = footer(selected, recorded)
        self.assertIn("Mercury routing discrepancy:", text)
        self.assertIn("Mercury · Other", text)
        self.assertIn("openai/gpt-5", text)
        self.assertIn("authoritative", text)

    def test_states_explicitly_when_the_host_recorded_nothing(self):
        text = footer({"id": "x", "name": "Mercury · DeepSeek", "model": "m"}, None)
        self.assertIn("Mercury provenance unavailable:", text)
        self.assertNotIn("host-recorded provenance:", text)


class GatewayFooterTests(unittest.IsolatedAsyncioTestCase):
    """The delivered reply carries the footer for the host's answer text, not Mercury's notes."""

    def _source(self):
        return SimpleNamespace(platform="discord", chat_id="c", thread_id=None,
                               user_id="u", message_id="m")

    def _event(self):
        return SimpleNamespace(text="hi", media_urls=[], media_types=[],
                               media_filenames=[], message_id="m")

    async def test_footer_is_looked_up_on_the_host_answer_and_delivered_last(self):
        asked = []

        class Chat:
            def send(self, thread_key, text, files=None, new_conversation=False):
                # A memory warning makes Mercury append a note the host never recorded.
                return {"reply": "host answer", "memoryWarning": True}

            def provenance_footer(self, reply):
                asked.append(reply)
                return '\n\nMercury host-recorded provenance: core "X"'

        class Runner:
            _mercury_task_service = SimpleNamespace(
                store=SimpleNamespace(pending_request=lambda text: None),
            )

        with patch("mercury.gateway.MercuryChat", Chat):
            reply = await handle_mercury_event(Runner(), self._event(), self._source())

        self.assertEqual(asked, ["host answer"])
        self.assertIn("could not be saved to memory", reply)
        self.assertTrue(reply.endswith('provenance: core "X"'), reply)


class GatewayAttachmentNoticeTests(unittest.IsolatedAsyncioTestCase):
    """A withheld image is announced to the operator, never silently dropped."""

    def _source(self):
        return SimpleNamespace(platform="discord", chat_id="c", thread_id=None,
                               user_id="u", message_id="m")

    def _event(self):
        return SimpleNamespace(text="look at this", media_urls=[], media_types=[],
                               media_filenames=[], message_id="m")

    async def test_withheld_image_notice_is_delivered(self):
        notice = "The attached image was not sent to this model, which is set to text only."

        class Chat:
            def send(self, thread_key, text, files=None, new_conversation=False):
                return {"reply": "I can't see the image.", "attachmentNotice": notice}

            def provenance_footer(self, reply):
                return ""

        class Runner:
            _mercury_task_service = SimpleNamespace(
                store=SimpleNamespace(pending_request=lambda text: None),
            )

        with patch("mercury.gateway.MercuryChat", Chat):
            reply = await handle_mercury_event(Runner(), self._event(), self._source())

        self.assertIn("I can't see the image.", reply)
        self.assertIn(notice, reply)


if __name__ == "__main__":
    unittest.main()
