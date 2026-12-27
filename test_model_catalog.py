"""Persistent, credential-scoped model catalog behavior."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from model_catalog import ModelCatalogStore, picker_rows  # noqa: E402


def row(model_id: str, **extra):
    return {
        "id": model_id,
        "label": extra.pop("label", None),
        "note": extra.pop("note", ""),
        "capabilities": extra.pop("capabilities", {"completion_chat": True}),
        **extra,
    }


class ModelCatalogStoreTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = pathlib.Path(self.temp.name) / "cache" / "vibe-models.json"

    def store(self, fingerprint="credential-a"):
        return ModelCatalogStore(self.path, fingerprint)

    def test_rows_survive_a_new_store_instance(self):
        self.store().replace([row("alpha"), row("beta", note="128k ctx")])

        loaded = self.store().load()

        self.assertEqual(loaded.ids(), ["alpha", "beta"])
        self.assertEqual(loaded.entries()[1]["note"], "128k ctx")

    def test_public_readers_return_defensive_copies(self):
        store = self.store()
        store.replace([row("alpha", capabilities={"completion_chat": True, "vision": True})])
        store.load()

        entries = store.entries()
        entries[0]["id"] = "changed"
        entries[0]["capabilities"]["vision"] = False
        ids = store.ids()
        ids.append("changed")

        self.assertEqual(store.ids(), ["alpha"])
        self.assertEqual(store.entries()[0]["id"], "alpha")
        self.assertTrue(store.entries()[0]["capabilities"]["vision"])

    def test_a_loaded_store_sees_another_process_refresh(self):
        reader = self.store().load()
        self.assertEqual(reader.ids(), [])
        self.store().replace([row("alpha")])
        self.assertEqual(reader.ids(), ["alpha"])
        self.store().replace([row("alpha", reasoning_efforts=["high"]), row("beta")])
        self.assertEqual(reader.efforts("alpha"), ("high",))
        self.assertEqual(reader.ids(), ["alpha", "beta"])

    def test_another_credential_cannot_read_or_overwrite_the_cache(self):
        self.store("credential-a").replace([row("alpha")])
        other = self.store("credential-b")

        self.assertEqual(other.load().ids(), [])
        self.assertFalse(other.replace([row("beta")]))

        self.assertEqual(self.store("credential-a").load().ids(), ["alpha"])
        self.assertEqual(other.load().ids(), [])

    def test_malformed_cache_is_ignored(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("not json", encoding="utf-8")
        self.assertEqual(self.store().load().ids(), [])

        self.path.write_text(json.dumps({"version": 1, "models": "wrong"}), encoding="utf-8")
        self.assertEqual(self.store().load().ids(), [])

    def test_replace_reconciles_additions_and_removals(self):
        store = self.store()
        store.replace([row("alpha"), row("beta")])

        store.replace([row("beta"), row("gamma")])

        self.assertEqual(store.load().ids(), ["beta", "gamma"])

    def test_invalid_replacement_retains_the_last_good_snapshot(self):
        store = self.store()
        store.replace([row("alpha"), row("beta")])

        for invalid in ([], None, [row("alpha"), {"note": "missing id"}], [row("alpha"), row("alpha")]):
            with self.subTest(invalid=invalid):
                self.assertFalse(store.replace(invalid))
                self.assertEqual(store.load().ids(), ["alpha", "beta"])

    def test_learned_efforts_survive_reload_and_unknown_is_none(self):
        store = self.store()
        store.replace([row("alpha"), row("beta")])

        self.assertTrue(store.remember_efforts("alpha", ("low", "high", "max")))
        self.assertTrue(store.remember_efforts("beta", ()))
        self.assertTrue(store.remember_efforts("missing", ("low",)))

        loaded = self.store().load()
        self.assertEqual(loaded.efforts("alpha"), ("low", "high", "max"))
        self.assertEqual(loaded.efforts("beta"), ())
        self.assertEqual(loaded.efforts("missing"), ("low",))

    def test_invalidate_memory_preserves_disk(self):
        store = self.store()
        store.replace([row("alpha")])

        store.invalidate_memory()

        self.assertEqual(store.ids(), ["alpha"])
        self.assertEqual(store.load().ids(), ["alpha"])

    def test_stale_store_learning_preserves_a_newer_refresh(self):
        stale = self.store()
        stale.replace([row("old-a"), row("old-b")])
        refreshed = self.store()
        refreshed.replace([row("new-a")])

        self.assertTrue(stale.remember_efforts("new-a", ("low", "high")))

        loaded = self.store().load()
        self.assertEqual(loaded.ids(), ["new-a"])
        self.assertEqual(loaded.efforts("new-a"), ("low", "high"))
        self.assertEqual(refreshed.ids(), ["new-a"])

    def test_stale_store_refresh_preserves_a_newer_learned_level(self):
        stale = self.store()
        stale.replace([row("alpha")])
        writer = self.store()
        writer.remember_efforts("alpha", ("low", "high"))

        self.assertTrue(stale.replace([row("alpha"), row("beta")]))

        loaded = self.store().load()
        self.assertEqual(loaded.ids(), ["alpha", "beta"])
        self.assertEqual(loaded.efforts("alpha"), ("low", "high"))

    def test_cross_process_learning_does_not_restore_stale_rows(self):
        self.store().replace([row("old-a"), row("old-b")])
        ready = self.path.with_suffix(".ready")
        proceed = self.path.with_suffix(".proceed")
        program = (
            "import pathlib, sys, time; sys.path.insert(0, sys.argv[1]); "
            "from model_catalog import ModelCatalogStore; "
            "store = ModelCatalogStore(sys.argv[2], 'credential-a').load(); "
            "assert store.ids() == ['old-a', 'old-b']; "
            "pathlib.Path(sys.argv[3]).write_text('ready'); "
            "deadline = time.time() + 15; "
            "exec('while not pathlib.Path(sys.argv[4]).exists():\\n"
            "    assert time.time() < deadline\\n"
            "    time.sleep(0.01)'); "
            "assert store.remember_efforts('new-a', ('low', 'high'))"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", program, str(HERE), str(self.path), str(ready), str(proceed)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 15
            while not ready.exists():
                returncode = child.poll()
                if returncode is not None:
                    stdout, stderr = child.communicate()
                    self.fail(f"child exited before ready ({returncode}): {stdout}{stderr}")
                self.assertLess(time.monotonic(), deadline, "child did not become ready")
                time.sleep(0.01)
            self.store().replace([row("new-a")])
            proceed.write_text("go", encoding="utf-8")
            stdout, stderr = child.communicate(timeout=20)
            self.assertEqual(child.returncode, 0, (stdout, stderr))
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()

        self.assertEqual(self.store().load().ids(), ["new-a"])

    def test_concurrent_stale_writers_merge_without_losing_rows(self):
        import threading
        first = self.store()
        second = self.store()
        first.replace([row("old")])
        barrier = threading.Barrier(3)
        errors = []

        def refresh():
            try:
                barrier.wait(timeout=5)
                if not first.replace([row("new-a"), row("new-b")]):
                    errors.append("refresh failed")
            except Exception as exc:
                errors.append(exc)

        def learn():
            try:
                barrier.wait(timeout=5)
                if not second.remember_efforts("new-a", ("high",)):
                    errors.append("learning failed")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=refresh), threading.Thread(target=learn)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(errors)
        loaded = self.store().load()
        self.assertEqual(loaded.ids(), ["new-a", "new-b"])
        self.assertEqual(loaded.efforts("new-a"), ("high",))

    def test_raw_credential_is_not_written_to_disk(self):
        secret = "super-secret-credential"
        self.store(secret).replace([row("alpha")])

        payload = self.path.read_text(encoding="utf-8")
        self.assertNotIn(secret, payload)
        self.assertNotIn("credential", payload)

    def test_vendor_name_and_aliases_are_preserved_as_nonsecret_metadata(self):
        self.store().replace([row("model-id", name="Friendly Name", aliases=["friendly", "old-id"])])
        entry = self.store().load().entries()[0]
        self.assertEqual(entry["label"], "Friendly Name")
        self.assertEqual(entry["aliases"], ["friendly", "old-id"])

    def test_learned_efforts_are_retained_when_a_model_disappears(self):
        store = self.store()
        self.assertFalse(store.remember_efforts(" ", ("low",)))
        self.assertTrue(store.remember_efforts("future-model", ("low", "high")))
        self.assertEqual(self.store().load().efforts("future-model"), ("low", "high"))
        store.replace([row("alpha"), row("beta")])
        self.assertEqual(self.store().load().efforts("future-model"), ("low", "high"))
        store.replace([row("alpha"), row("future-model"), row("beta")])
        self.assertEqual(self.store().load().efforts("future-model"), ("low", "high"))
        store.replace([row("alpha"), row("beta")])
        store.replace([row("alpha"), row("future-model"), row("beta")])
        self.assertEqual(self.store().load().efforts("future-model"), ("low", "high"))

    def test_published_levels_replace_stale_learned_levels_on_refresh(self):
        store = self.store()
        store.replace([row("alpha")])
        self.assertTrue(store.remember_efforts("alpha", ("low",)))

        self.assertTrue(store.replace([row("alpha", reasoning_efforts=["high", "max"])]))

        loaded = self.store().load()
        self.assertEqual(loaded.efforts("alpha"), ("high", "max"))
        self.assertEqual(loaded.entries()[0]["reasoning_efforts"], ["high", "max"])

    def test_replace_before_first_read_retains_disk_learned_efforts(self):
        store = self.store()
        store.replace([row("alpha")])
        self.assertTrue(store.remember_efforts("future", ("low", "high")))

        fresh = self.store()
        self.assertTrue(fresh.replace([row("alpha"), row("future")]))

        self.assertEqual(fresh.efforts("future"), ("low", "high"))

    def test_failed_effort_write_rolls_back_memory_and_rows(self):
        store = self.store()
        store.replace([row("alpha", reasoning_efforts=["low"])])
        with mock.patch.object(store, "_write", return_value=False):
            self.assertFalse(store.remember_efforts("alpha", ("high", "max")))

        self.assertEqual(store.efforts("alpha"), ("low",))
        self.assertEqual(store.entries()[0]["reasoning_efforts"], ["low"])
        self.assertEqual(self.store().load().efforts("alpha"), ("low",))

    def test_seeded_source_marker_and_timestamp_survive(self):
        store = self.store()
        store.replace([row("alpha", seeded_from_core=True)])
        store._fetched_at = 1234.5
        self.assertTrue(store._write())
        loaded = self.store().load()
        self.assertTrue(loaded.entries()[0]["seeded_from_core"])
        self.assertEqual(loaded._fetched_at, 1234.5)


class PickerRowsTest(unittest.TestCase):
    @staticmethod
    def group(*ids, **extra):
        return [row(i, aliases=[o for o in ids if o != i], **extra) for i in ids]

    def shown(self, rows):
        return [entry["id"] for entry in picker_rows(rows)]

    def test_alias_groups_collapse_to_the_family_latest(self):
        cases = {
            "codestral-latest": ("codestral-2508", "codestral-latest", "mistral-code-latest", "mistral-code-fim-latest"),
            "zai-glm-latest": ("zai-glm-5-3", "zai-glm-5", "zai-glm-latest", "glm-5-latest", "glm-5-latest-short"),
            "mistral-5-flash": ("mistral-5-flash", "mistral-5-0-flash"),
            "mistral-medium-latest": ("mistral-medium-latest", "mistral-medium", "mistral-medium-3-5",
                                      "mistral-medium-2604", "mistral-vibe-cli-latest", "magistral-medium-latest"),
            "mistral-small-latest": ("mistral-small-2603", "mistral-small-latest", "mistral-vibe-cli-fast",
                                     "magistral-small-latest"),
        }
        for expected, ids in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(self.shown(self.group(*ids)), [expected])

    def test_models_too_small_for_hermes_are_hidden(self):
        rows = [row("tiny", max_context_length=32_768), row("ok", max_context_length=64_000), row("unknown")]
        self.assertEqual(sorted(self.shown(rows)), ["ok", "unknown"])

    def test_reasoning_and_larger_context_lead(self):
        reasoning = {"completion_chat": True, "reasoning": True}
        rows = [row("code", max_context_length=256_000),
                row("medium", max_context_length=262_144, capabilities=reasoning),
                row("large", max_context_length=1_048_576, capabilities=reasoning)]
        self.assertEqual(self.shown(rows), ["large", "medium", "code"])

    def test_rows_without_metadata_keep_vendor_order(self):
        self.assertEqual(self.shown([row("b"), row("a"), row("c")]), ["b", "a", "c"])


class DeclaredNonReasoningTest(unittest.TestCase):
    def test_a_model_declared_without_reasoning_has_no_levels(self):
        with tempfile.TemporaryDirectory() as home:
            store = ModelCatalogStore(pathlib.Path(home) / "m.json", "a")
            store.replace([row("code", capabilities={"completion_chat": True, "reasoning": False}), row("silent")])
            self.assertEqual(store.efforts("code"), ())
            self.assertIsNone(store.efforts("silent"))


if __name__ == "__main__":
    unittest.main()
