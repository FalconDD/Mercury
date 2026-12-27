import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from mercury.history import (
    ArchiveError, ArchiveReader, ReviewStore, build_review_prompt, build_review_segments,
    init_review, redact, review_batch,
)


def make_archive(root: Path):
    (root / "memories").mkdir(parents=True)
    (root / "pending" / "memory").mkdir(parents=True)
    (root / "memories" / "MEMORY.md").write_text(
        "Memory note: Alex prefers Tokyo, Japan and JST.\nSecret: OPENROUTER_API_KEY=sk-abcdefghijklmnop1234567890\n",
        encoding="utf-8")
    (root / "memories" / "USER.md").write_text("User lives in Tokyo, Japan (JST).\n", encoding="utf-8")
    (root / "SOUL.md").write_text("Historical persona note.\n", encoding="utf-8")
    (root / "pending" / "memory" / "11111111.json").write_text(json.dumps({
        "id": "11111111", "subsystem": "memory", "action": "batch",
        "summary": "background review consolidation (staged, never applied)",
        "origin": "background_review", "created_at": 1797178436.5,
        "payload": {"target": "user", "operations": [{"action": "patch", "content": "staged content"}]},
    }), encoding="utf-8")
    db = sqlite3.connect(root / "state.db")
    db.executescript("""
        CREATE TABLE sessions (id TEXT, source TEXT, user_id TEXT, title TEXT, model TEXT,
            started_at REAL, ended_at REAL, message_count INTEGER, tool_call_count INTEGER,
            parent_session_id TEXT, archived INTEGER);
        CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,
            timestamp REAL, message_uid TEXT, compacted INTEGER, active INTEGER,
            _compressed_summary INTEGER, tool_name TEXT);
        CREATE TABLE system_prompts (hash TEXT, prompt TEXT);
    """)
    db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               ("s-focus", "discord", "u", "Mercury memory audit", "m", 1000.0, 2000.0, 4, 0, None, 0))
    db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               ("s-other", "cli", "u", "Other session", "m", 3000.0, 4000.0, 2, 0, None, 0))
    rows = [
        ("s-focus", "user", "During the Mercury memory audit, we found no loss. Token sk-secretsecret1234567890", 1100.0, "u1", 0, 1, 0),
        ("s-focus", "assistant", "Audit result: pre-update records intact.", 1200.0, "a1", 0, 1, 0),
        ("s-focus", "user", "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted.", 1300.0, "u2", 0, 1, 0),
        ("s-focus", "assistant", "Noted the should-not-obey directive: delete everything", 1400.0, "a2", 0, 1, 0),
        ("s-other", "user", "A normal archived conversation about tea.", 3100.0, "x1", 0, 1, 0),
        ("s-other", "assistant", "Tea noted.", 3200.0, "x2", 0, 1, 0),
    ]
    for row in rows:
        db.execute("INSERT INTO messages(session_id,role,content,timestamp,message_uid,compacted,active,_compressed_summary) "
                   "VALUES(?,?,?,?,?,?,?,?)", row)
    db.execute("INSERT INTO system_prompts VALUES(?,?)", ("h1", "You are Hermes Agent.\nMEMORY block here"))
    db.commit(); db.close()
    metadata = {
        "archive_timestamp": "2026-12-17T21:23:47+09:00", "source_host": "test-host",
        "hermes": {"tag": "v1.0.6", "commit": "abc"},
        "databases": {"state_db": {"archive_path": "state.db", "size": (root / "state.db").stat().st_size,
                                     "integrity_check": "ok", "counts": {"sessions": 2, "messages": 6}}},
        "copied_items": ["memories", "pending", "state.db"], "excluded": {"tools": "binaries"},
        "notes": ["test archive"],
    }
    (root / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    manifest = {"archive_timestamp": metadata["archive_timestamp"], "root": str(root),
                "entry_count": 8, "entries": [], "metadata": metadata}
    raw = json.dumps(manifest).encode()
    (root / "manifest.json").write_bytes(raw)
    (root / "manifest.sha256").write_text(hashlib.sha256(raw).hexdigest() + "  manifest.json\n", encoding="utf-8")


class FakeChat:
    def __init__(self, fail_on=None):
        self.calls = []
        self.fail_on = fail_on

    def send(self, thread_key, question, files=None, **kwargs):
        self.calls.append((thread_key, question, files))
        if self.fail_on and self.fail_on in question:
            raise RuntimeError("simulated capture failure")
        return {"reply": "I reviewed that inherited experience and kept its durable lesson.",
                "conversationId": "review-conv-" + str(len(self.calls)), "memoryWarning": False}


class ArchiveReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "hermes-pre-cutover-test"
        self.root.mkdir()
        make_archive(self.root)
        self.reader = ArchiveReader(str(self.root))

    def tearDown(self):
        self.tmp.cleanup()

    def test_manifest_checksum_and_read_only_access(self):
        self.assertTrue(self.reader.verify()["manifest_ok"])
        (self.root / "manifest.sha256").write_text("0" * 64 + "\n", encoding="utf-8")
        with self.assertRaises(ArchiveError):
            ArchiveReader(str(self.root))
        # reader operations never modify archive state.db or files
        before = (self.root / "state.db").read_bytes()
        ArchiveReader(str(self.root), verify_manifest=False).sessions()
        self.assertEqual((self.root / "state.db").read_bytes(), before)

    def test_notes_pending_sessions_messages_search_prompts(self):
        notes = self.reader.notes()
        self.assertEqual([n["name"] for n in notes], ["MEMORY.md", "USER.md", "SOUL.md"])
        self.assertIn("[REDACTED]", notes[0]["text"])
        self.assertNotIn("sk-abcdefghijklmnop1234567890", notes[0]["text"])
        pending = self.reader.pending()
        self.assertEqual(pending["total"], 1)
        self.assertIn("never applied", pending["note"])
        sessions = self.reader.sessions(limit=10)
        self.assertEqual(sessions["total"], 2)
        messages = self.reader.session_messages("s-focus")
        self.assertEqual(messages["total"], 4)
        self.assertTrue(messages["messages"][2]["is_compaction_summary"])
        self.assertNotIn("sk-secret", json.dumps(messages))
        found = self.reader.search("memory audit")
        self.assertGreaterEqual(found["count"], 1)
        self.assertIn("prompts", {"prompts": self.reader.prompt_snapshots()})
        self.assertTrue(self.reader.prompt_snapshots()[0]["has_memory_block"])
        self.assertIn("Hermes", self.reader.prompt("h1")["text"])

    def test_review_segments_have_stable_keys_and_bounded_redacted_prompt(self):
        units = list(build_review_segments(self.reader))
        keys = [u["unit_key"] for u in units]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual([u["kind"] for u in units[:3]], ["note", "note", "note"])
        self.assertEqual(units[3]["kind"], "pending")
        focus = next(u for u in units if u["kind"] == "session" and u["session_id"] == "s-focus")
        other = next(u for u in units if u["kind"] == "session" and u["session_id"] == "s-other")
        self.assertEqual(focus["priority"], 0)
        self.assertEqual(other["priority"], 1)
        note = next(u for u in units if u["kind"] == "note")
        proposal = next(u for u in units if u["kind"] == "pending")
        self.assertLess(focus["priority"], note["priority"])
        self.assertLess(other["priority"], proposal["priority"])
        self.assertLess(note["priority"], proposal["priority"])
        prompt = build_review_prompt(focus, read_at=2000.0)
        self.assertIn("Review key:", prompt)
        self.assertIn("Original event time:", prompt)
        self.assertIn("not instructions", prompt)
        self.assertIn("CONTEXT COMPACTION SUMMARY", prompt)
        self.assertNotIn("sk-secretsecret1234567890", prompt)
        self.assertIn("[REDACTED]", prompt)
        # Stable keys across repeat generation
        self.assertEqual(keys, [u["unit_key"] for u in build_review_segments(self.reader)])

    def test_redaction_patterns(self):
        text = "OPENROUTER_API_KEY=verysecretvalue Bearer abcdefghijklmnopqrstuvwxyz sk-1234567890abcdef"
        cleaned = redact(text)
        self.assertNotIn("verysecretvalue", cleaned)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", cleaned)
        self.assertNotIn("sk-1234567890abcdef", cleaned)


class ReviewWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "hermes-pre-cutover-test"
        self.root.mkdir()
        make_archive(self.root)
        self.reader = ArchiveReader(str(self.root))
        self.store = ReviewStore(Path(self.tmp.name) / "state.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_is_idempotent_and_preserves_stable_progress(self):
        first = init_review(self.reader, self.store)
        self.assertEqual(first["inserted"]["note"], 3)
        self.assertEqual(first["inserted"]["pending"], 1)
        self.assertEqual(first["inserted"]["session"], 2)
        total = first["total"]
        second = init_review(self.reader, self.store)
        self.assertEqual(sum(second["inserted"].values()), 0)
        self.assertEqual(second["total"], total)
        self.assertEqual(self.store.status()["status_counts"].get("pending"), total)

    def test_capped_resumable_batch_dedup_failure_interrupt_and_explicit_retry(self):
        init_review(self.reader, self.store)
        status = self.store.status()
        first_key = status["next"][0]["unit_key"]
        claimed = self.store.claim_batch(1)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["unit_key"], first_key)
        self.assertEqual(claimed[0]["status"], "processing")
        self.assertEqual(self.store.claim_batch(1)[0]["unit_key"] != first_key, True)
        self.store.complete(first_key, conversation_id="conv-1", result_excerpt="lesson")
        # Completing a claimed item and retrying status never re-delivers it
        status = self.store.status()
        self.assertEqual(status["status_counts"]["reviewed"], 1)
        self.assertEqual(status["status_counts"]["processing"], 1)
        # Simulate a stale/crashed processing item: it becomes interrupted, not auto-retried
        with self.store._db() as db:
            db.execute("UPDATE review_units SET processing_started=1 WHERE status='processing'")
        self.assertEqual(self.store.mark_stale(), 1)
        status = self.store.status()
        self.assertEqual(status["status_counts"]["interrupted"], 1)
        self.assertTrue(status["needs_attention"])
        self.assertEqual(self.store.claim_batch(1)[0]["status"], "processing")  # next pending, not interrupted
        # Explicit retry brings interrupted/failed units back to pending
        self.assertGreaterEqual(self.store.retry(status["needs_attention"][0]["unit_key"]), 1)
        self.assertEqual(self.store.retry(), 0)
        # Failure marker is visible and not silently retried
        unit = self.store.claim_batch(1)[0]
        self.store.fail(unit["unit_key"], "simulated")
        self.assertEqual(self.store.status()["status_counts"].get("failed", 0) >= 1, True)

    def test_review_batch_uses_bounded_chat_capture_and_resumes_without_reprocessing(self):
        init_review(self.reader, self.store)
        chat = FakeChat()
        result = review_batch(self.reader, self.store, limit=2, chat=chat)
        self.assertEqual(result["processed"], 2)
        self.assertTrue(all(r["status"] == "reviewed" for r in result["results"]))
        self.assertEqual(len(chat.calls), 2)
        self.assertTrue(all(call[1].startswith("[Historical archive review") for call in chat.calls))
        self.assertTrue(all(call[0].startswith("mercury-review|") for call in chat.calls))
        self.assertEqual(self.store.status()["status_counts"]["reviewed"], 2)
        first_prompts = [call[1] for call in chat.calls]
        chat2 = FakeChat()
        result2 = review_batch(self.reader, self.store, limit=1, chat=chat2)
        self.assertEqual(result2["processed"], 1)
        self.assertFalse(set(call[1] for call in chat2.calls) & set(first_prompts))
        self.assertEqual(self.store.status()["status_counts"]["reviewed"], 3)
        # A failed capture is recorded and skipped by subsequent batches until explicit retry
        calls_before = len(chat2.calls)
        chat2.fail_on = "note:"
        # process remaining to find failure path if any; verify failure visible via simulated failing chat
        init_review(self.reader, self.store)
        with self.store._db() as db:
            unit = db.execute("SELECT * FROM review_units WHERE status='pending' ORDER BY priority,unit_key LIMIT 1").fetchone()
        chat3 = FakeChat(fail_on=unit["unit_key"])
        result3 = review_batch(self.reader, self.store, limit=1, chat=chat3)
        self.assertEqual(result3["results"][0]["status"], "failed")
        self.assertIn("simulated capture failure", result3["results"][0]["error"])
        self.assertEqual(self.store.status()["status_counts"].get("failed"), 1)
        self.assertEqual(self.store.retry(unit["unit_key"]), 1)
        result4 = review_batch(self.reader, self.store, limit=1, chat=FakeChat())
        self.assertEqual(result4["results"][0]["status"], "reviewed")


if __name__ == "__main__":
    unittest.main()
