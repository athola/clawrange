"""OpenRouter embeddings, per-model vector tables, backfill.

Vectors from different models are not comparable, so every model+dimension
gets its own table and search only ever reads the configured model's table.
"""

import asyncio

import httpx
import pytest

import embeddings
from brain_db import BrainDB


def _cfg(**over):
    env = {"OPENROUTER_API_KEY": "or-key"}
    env.update(over)
    return embeddings.config(env)


class TestConfig:
    def test_openrouter_is_default(self):
        c = _cfg()
        assert (c.model, c.dim) == ("openai/text-embedding-3-small", 1536)
        assert c.url == "https://openrouter.ai/api/v1/embeddings"
        assert c.api_key == "or-key"

    def test_overrides(self):
        c = _cfg(EMBED_MODEL="qwen/qwen3-embedding-8b", EMBED_DIM="1024")
        assert (c.model, c.dim) == ("qwen/qwen3-embedding-8b", 1024)

    def test_table_name_is_per_model_and_dim(self):
        a, b = _cfg(), _cfg(EMBED_DIM="1024")
        assert a.table != b.table
        assert a.table == "vec_openai_text_embedding_3_small_1536"


class TestRequestBody:
    def test_sends_dimensions(self):
        assert embeddings.request_body(["x"], _cfg())["dimensions"] == 1536


def _fake_request(dim, calls=None, status=200):
    async def fake(inputs, cfg):
        if calls is not None:
            calls.append(list(inputs))
        body = {
            "data": [
                {"index": i, "embedding": [0.1] * dim} for i in range(len(inputs))
            ][::-1]  # out of order on purpose: must be re-sorted by index
        }
        return httpx.Response(status, json=body)

    return fake


class TestEmbedTexts:
    def test_batches_and_orders(self, monkeypatch):
        calls = []
        cfg = _cfg(EMBED_DIM="4")
        monkeypatch.setattr(embeddings, "request", _fake_request(4, calls))
        out = asyncio.run(embeddings.embed_texts(["a"] * 5, cfg, batch=2))
        assert [len(c) for c in calls] == [2, 2, 1]
        assert len(out) == 5 and all(len(v) == 4 for v in out)

    def test_wrong_dimension_is_rejected(self, monkeypatch):
        monkeypatch.setattr(embeddings, "request", _fake_request(3))
        assert asyncio.run(embeddings.embed_texts(["a"], _cfg(EMBED_DIM="4"))) is None

    def test_http_error_is_none(self, monkeypatch):
        monkeypatch.setattr(embeddings, "request", _fake_request(4, status=400))
        assert asyncio.run(embeddings.embed_texts(["a"], _cfg(EMBED_DIM="4"))) is None

    def test_no_key_is_none_without_calling(self, monkeypatch):
        async def boom(*a):
            raise AssertionError("must not call the provider without a key")

        monkeypatch.setattr(embeddings, "request", boom)
        cfg = embeddings.config({})
        assert asyncio.run(embeddings.embed_texts(["a"], cfg)) is None


@pytest.fixture()
def db(tmp_path):
    d = BrainDB(str(tmp_path / "b.db"))
    d.init_db()
    if not d._has_vec:
        pytest.skip("sqlite-vec unavailable")
    d.use_vector_table("vec_test_4", 4)
    return d


class TestVectorTable:
    def test_per_model_table_and_counts(self, db):
        db.upsert_page("a", "Alpha", "note", "alpha body")
        missing = db.missing_embeddings(10)
        assert missing and db.embedding_count() == 0
        db.store_embeddings([(missing[0]["id"], [1.0, 0, 0, 0])])
        assert db.embedding_count() == 1
        assert db.missing_embeddings(10) == []
        assert db.has_embeddings() is True

    def test_cosine_score(self, db):
        db.upsert_page("a", "Alpha", "note", "alpha body")
        chunk = db.missing_embeddings(1)[0]
        db.store_embeddings([(chunk["id"], [2.0, 0, 0, 0])])
        hit = db.search_vector([1.0, 0, 0, 0], limit=1)[0]
        assert hit["slug"] == "a" and hit["score"] == pytest.approx(1.0)

    def test_rechunk_orphans_are_pruned(self, db):
        db.upsert_page("a", "Alpha", "note", "first body")
        db.store_embeddings([(db.missing_embeddings(1)[0]["id"], [1.0, 0, 0, 0])])
        db.upsert_page("a", "Alpha", "note", "a completely different body")
        assert db.prune_orphan_embeddings() == 1
        assert db.embedding_count() == 0

    def test_no_table_configured_is_inert(self, tmp_path):
        d = BrainDB(str(tmp_path / "c.db"))
        d.init_db()
        assert d.has_embeddings() is False
        assert d.missing_embeddings(5) == []
        assert d.search_vector([0.1] * 4) == []


class TestBackfill:
    def test_embeds_missing_chunks(self, db, monkeypatch):
        db.upsert_page("a", "Alpha", "note", "alpha body")
        db.upsert_page("b", "Beta", "note", "beta body")
        monkeypatch.setattr(embeddings, "request", _fake_request(4))
        out = asyncio.run(embeddings.backfill(db, _cfg(EMBED_DIM="4")))
        assert out["stored"] == 2 and db.missing_embeddings(10) == []

    def test_skips_without_key(self, db):
        cfg = embeddings.config({"EMBED_DIM": "4"})
        assert asyncio.run(embeddings.backfill(db, cfg))["skipped"] == "no api key"

    def test_failed_embed_stores_nothing(self, db, monkeypatch):
        db.upsert_page("a", "Alpha", "note", "alpha body")
        monkeypatch.setattr(embeddings, "request", _fake_request(4, status=500))
        out = asyncio.run(embeddings.backfill(db, _cfg(EMBED_DIM="4")))
        assert out["stored"] == 0 and db.embedding_count() == 0

    def _refusing(self, monkeypatch, refuses):
        """A provider that answers 400 when ``refuses(text)`` holds for any
        input. Returns the list of requests it got."""
        calls: list[list[str]] = []
        good = _fake_request(4)

        async def fake(inputs, cfg):
            calls.append(list(inputs))
            if any(refuses(t) for t in inputs):
                return httpx.Response(400, json={"error": "refused"})
            return await good(inputs, cfg)

        monkeypatch.setattr(embeddings, "request", fake)
        return calls

    def test_a_refused_model_costs_two_requests_a_run(self, db, monkeypatch):
        """GIVEN a model the provider refuses, so every request gets a 400
        WHEN the backfill runs over many chunks
        THEN it stops after the batch and one check, and marks nothing."""
        for i in range(20):
            db.upsert_page(f"p/{i}", f"P{i}", "note", f"body {i}")
        calls = self._refusing(monkeypatch, lambda text: True)
        out = asyncio.run(embeddings.backfill(db, _cfg(EMBED_DIM="4")))
        assert len(calls) == 2
        assert out["stored"] == 0 and out["failed"] == 20
        assert len(db.missing_embeddings(50)) == 20

    def test_a_lone_refused_chunk_is_not_retried_forever(self, db, monkeypatch):
        """GIVEN one chunk left, which the provider refuses
        WHEN the backfill runs
        THEN the chunk is marked and the next run sends nothing."""
        db.upsert_page("a", "Alpha", "note", "POISON body")
        calls = self._refusing(monkeypatch, lambda text: "POISON" in text)
        out = asyncio.run(embeddings.backfill(db, _cfg(EMBED_DIM="4")))
        assert out["rejected"] == 1 and out["stored"] == 0
        assert db.missing_embeddings(10) == []
        calls.clear()
        asyncio.run(embeddings.backfill(db, _cfg(EMBED_DIM="4")))
        assert calls == []

    def test_an_outage_during_the_check_marks_nothing(self, db, monkeypatch):
        db.upsert_page("a", "Alpha", "note", "alpha body")
        replies = [httpx.Response(400), httpx.Response(503)]

        async def fake(inputs, cfg):
            return replies.pop(0)

        monkeypatch.setattr(embeddings, "request", fake)
        out = asyncio.run(embeddings.backfill(db, _cfg(EMBED_DIM="4")))
        assert out["failed"] == 1 and "rejected" not in out
        assert len(db.missing_embeddings(10)) == 1

    def _answers(self, monkeypatch, status_for):
        """A provider whose status depends on the inputs. Returns the list of
        requests it got."""
        calls: list[list[str]] = []
        good = _fake_request(4)

        async def fake(inputs, cfg):
            calls.append(list(inputs))
            status = status_for(inputs)
            return await good(inputs, cfg) if status == 200 else httpx.Response(status)

        monkeypatch.setattr(embeddings, "request", fake)
        monkeypatch.setattr(embeddings, "BATCH", 4)
        return calls

    def _pages(self, db, texts):
        for i, text in enumerate(texts):
            db.upsert_page(f"p/{i}", f"P{i}", "note", text)

    def _run(self, db, **cfg):
        cfg = _cfg(**{"EMBED_DIM": "4", **cfg})
        return asyncio.run(embeddings.backfill(db, cfg))

    @staticmethod
    def _poisoned(status):
        return lambda inputs: status if any("POISON" in t for t in inputs) else 200

    def test_a_chunk_that_always_fails_does_not_block_the_rest(self, db, monkeypatch):
        """The oldest chunks come first, so they are first in line every run."""
        self._pages(db, ["POISON", *(f"body {i}" for i in range(11))])
        self._answers(monkeypatch, self._poisoned(500))
        assert self._run(db) == {"stored": 8, "failed": 4, "pruned": 0}

    def test_an_outage_ends_the_run_at_the_second_batch(self, db, monkeypatch):
        self._pages(db, [f"body {i}" for i in range(20)])
        calls = self._answers(monkeypatch, lambda inputs: 503)
        assert self._run(db)["failed"] == 20
        assert len(calls) == 2

    def test_a_moderated_chunk_is_marked_like_any_refused_one(self, db, monkeypatch):
        self._pages(db, ["POISON", *(f"body {i}" for i in range(7))])
        self._answers(monkeypatch, self._poisoned(403))
        assert self._run(db) == {"stored": 7, "rejected": 1, "pruned": 0}
        assert db.missing_embeddings(10) == []

    def test_a_key_that_runs_out_during_a_run_marks_nothing(self, db, monkeypatch):
        """OpenRouter answers 403 for that as well as for moderation."""
        self._pages(db, [f"body {i}" for i in range(8)])
        calls = self._answers(
            monkeypatch, lambda inputs: 200 if len(calls) == 1 else 403
        )
        out = self._run(db)
        assert out["stored"] == 4 and "rejected" not in out
        assert len(db.missing_embeddings(10)) == 4

    def test_a_model_with_another_size_is_paid_for_once(self, db, monkeypatch, caplog):
        self._pages(db, [f"body {i}" for i in range(12)])
        calls = []
        monkeypatch.setattr(embeddings, "request", _fake_request(3, calls))
        monkeypatch.setattr(embeddings, "BATCH", 4)
        for _ in range(3):
            # Still a failure each time, so the health report keeps it.
            assert self._run(db) == {"stored": 0, "failed": 12, "pruned": 0}
        assert len(calls) == 1
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1 and "3" in errors[0] and "EMBED_DIM is 4" in errors[0]
        # Another size is another question.
        monkeypatch.setattr(embeddings, "request", _fake_request(4))
        assert self._run(db, EMBED_MODEL="other/model")["stored"] == 12
