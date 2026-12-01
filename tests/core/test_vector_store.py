"""Unit tests for canonical LocalVectorStore and unified embedding_loader backends."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import numpy as np

from vibesop.core.embedding_loader import (
    DEFAULT_EMBEDDING_MODEL,
    FASTEMBED_MODEL_ALIASES,
    clear_embedding_model_cache,
    encode_texts,
    get_cached_fastembed_model,
)
from vibesop.core.routing.triage_recall import EmbeddingRecall
from vibesop.core.vector_store import LocalVectorStore

if TYPE_CHECKING:
    import pytest


class TestLocalVectorStore:
    def test_lock_path_follows_gate44_convention(self, tmp_path: Path) -> None:
        store = LocalVectorStore(tmp_path / "embeddings.npz", model_id="m1")
        assert store.lock_path == tmp_path / "embeddings.npz.lock"

    def test_merge_and_save_preserves_other_process_keys_and_drops_evicted(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "vec.npz"
        s1 = LocalVectorStore(path, model_id="m1")
        s2 = LocalVectorStore(path, model_id="m1")

        s1.merge_and_save({"k1": np.array([1.0, 0.0], dtype=np.float32)})
        s2.merge_and_save({"k2": np.array([0.0, 1.0], dtype=np.float32)})

        loaded = s1.load()
        assert set(loaded) == {"k1", "k2"}
        np.testing.assert_array_equal(loaded["k1"], np.array([1.0, 0.0], dtype=np.float32))
        np.testing.assert_array_equal(loaded["k2"], np.array([0.0, 1.0], dtype=np.float32))

        # Prune k1 while adding k3
        s1.merge_and_save({"k3": np.array([0.5, 0.5], dtype=np.float32)}, drop_keys={"k1"})
        after = s2.load()
        assert set(after) == {"k2", "k3"}

    def test_model_id_mismatch_invalidates_store(self, tmp_path: Path) -> None:
        path = tmp_path / "vec.npz"
        LocalVectorStore(path, model_id="old").merge_and_save(
            {"k1": np.array([1.0, 2.0], dtype=np.float32)}
        )
        assert LocalVectorStore(path, model_id="new").load() == {}

    def test_corrupt_file_and_stale_tmp_self_heal(self, tmp_path: Path) -> None:
        path = tmp_path / "vec.npz"
        path.write_bytes(b"corrupt")
        stale = tmp_path / "vec.npz.99999.deadbeef.tmp"
        stale.write_bytes(b"partial")

        store = LocalVectorStore(path, model_id="m1")
        # P1-1: load() must NOT delete active .tmp files outside the cross-process lock
        assert store.load() == {}
        assert stale.exists()

        # Stale .tmp cleanup runs safely inside merge_and_save() under the lock
        store.merge_and_save({"k1": np.array([3.0, 4.0], dtype=np.float32)})
        assert not stale.exists()
        reloaded = store.load()
        assert "k1" in reloaded

    def test_mismatched_dimensions_and_0d_corrupt_arrays_fail_open(self, tmp_path: Path) -> None:
        path = tmp_path / "vec.npz"
        store = LocalVectorStore(path, model_id="m1")
        # Mixing 2D and 3D vectors must not raise ValueError in np.stack
        store.merge_and_save(
            {
                "ok": np.array([1.0, 0.0], dtype=np.float32),
                "bad_dim": np.array([1.0, 0.0, 0.0], dtype=np.float32),
            }
        )
        loaded = store.load()
        assert set(loaded) == {"ok"}

        # Corrupt 0-d vectors array must fail open cleanly (no IndexError)
        np.savez(
            path,
            metadata=np.array('{"model_id": "m1", "version": 1, "count": 1}'),
            keys=np.array(["ok"]),
            vectors=np.array(1.0, dtype=np.float32),
        )
        assert store.load() == {}

    def test_lock_error_fails_open(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store = LocalVectorStore(tmp_path / "vec.npz", model_id="m1")

        def _boom(_path: Path, **_kw: object) -> None:
            raise OSError("readonly")

        monkeypatch.setattr("vibesop.utils.file_lock.cross_process_lock", _boom)
        merged = store.merge_and_save({"k1": np.array([1.0, 2.0], dtype=np.float32)})
        assert "k1" in merged
        assert not store.store_path.exists()


class TestUnifiedEmbeddingBackend:
    def teardown_method(self) -> None:
        clear_embedding_model_cache()

    def test_fastembed_singleton_and_alias_normalization(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clear_embedding_model_cache()
        fake_instance = MagicMock()
        fake_cls = MagicMock(return_value=fake_instance)
        monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=fake_cls))

        m1 = get_cached_fastembed_model(DEFAULT_EMBEDDING_MODEL)
        m2 = get_cached_fastembed_model(FASTEMBED_MODEL_ALIASES[DEFAULT_EMBEDDING_MODEL])
        assert m1 is m2 is fake_instance
        fake_cls.assert_called_once_with(
            model_name=FASTEMBED_MODEL_ALIASES[DEFAULT_EMBEDDING_MODEL],
            local_files_only=True,
        )

    def test_sentence_transformer_shares_singleton_across_namespaced_alias(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from vibesop.core.embedding_loader import get_cached_sentence_transformer

        clear_embedding_model_cache()
        fake_st = MagicMock()
        st_cls = MagicMock(return_value=fake_st)
        monkeypatch.setitem(
            sys.modules,
            "sentence_transformers",
            SimpleNamespace(SentenceTransformer=st_cls),
        )
        m1 = get_cached_sentence_transformer(DEFAULT_EMBEDDING_MODEL)
        m2 = get_cached_sentence_transformer(FASTEMBED_MODEL_ALIASES[DEFAULT_EMBEDDING_MODEL])
        assert m1 is m2 is fake_st
        st_cls.assert_called_once_with(DEFAULT_EMBEDDING_MODEL, local_files_only=True)

    def test_encode_texts_never_swallows_memory_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pytest

        clear_embedding_model_cache()
        monkeypatch.setitem(
            sys.modules,
            "fastembed",
            SimpleNamespace(TextEmbedding=MagicMock(side_effect=MemoryError("oom"))),
        )
        with pytest.raises(MemoryError, match="oom"):
            encode_texts(["hello"])

    def test_encode_texts_prefers_fastembed_then_falls_back_to_sentence_transformers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clear_embedding_model_cache()
        fe_model = MagicMock()
        fe_model.embed.return_value = iter([np.array([1.0, 0.0], dtype=np.float32)])
        monkeypatch.setitem(
            sys.modules,
            "fastembed",
            SimpleNamespace(TextEmbedding=MagicMock(return_value=fe_model)),
        )

        vecs = encode_texts(["hello"])
        assert vecs == [[1.0, 0.0]]

        # Remove fastembed, provide sentence_transformers -> falls back cleanly
        clear_embedding_model_cache()
        monkeypatch.setitem(sys.modules, "fastembed", None)
        st_model = MagicMock()
        st_model.encode.return_value = [np.array([0.0, 1.0], dtype=np.float32)]
        monkeypatch.setitem(
            sys.modules,
            "sentence_transformers",
            SimpleNamespace(SentenceTransformer=MagicMock(return_value=st_model)),
        )

        vecs_st = encode_texts(["hello"])
        assert vecs_st == [[0.0, 1.0]]

    def test_encode_texts_returns_none_when_no_backend_installed(self) -> None:
        clear_embedding_model_cache()
        assert encode_texts(["hello"]) is None
        assert encode_texts([]) == []

    def test_triage_recall_falls_back_to_fastembed_when_sentence_transformers_missing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clear_embedding_model_cache()
        fe_model = MagicMock()
        fe_model.embed.side_effect = lambda texts: iter(
            [np.array([1.0, 0.0], dtype=np.float32) for _ in texts]
        )
        monkeypatch.setitem(
            sys.modules,
            "fastembed",
            SimpleNamespace(TextEmbedding=MagicMock(return_value=fe_model)),
        )

        recall = EmbeddingRecall(storage_dir=tmp_path)
        result = recall.recall(
            "review my PR",
            [{"id": "code-review", "description": "review pull requests"}],
            top_n=1,
        )
        assert result == ["code-review"]
