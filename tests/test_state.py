"""Tests for the ProcessedStore."""

from __future__ import annotations

from pathlib import Path

from app.state import ProcessedStore


def test_add_and_contains(tmp_path: Path) -> None:
    store = ProcessedStore(str(tmp_path / "p.json"))
    assert not store.contains(1)
    store.add(1)
    assert store.contains(1)


def test_persistence_across_instances(tmp_path: Path) -> None:
    path = str(tmp_path / "p.json")
    store1 = ProcessedStore(path)
    store1.add(42)
    store2 = ProcessedStore(path)
    assert store2.contains(42)


def test_cap_trims_oldest(tmp_path: Path) -> None:
    store = ProcessedStore(str(tmp_path / "p.json"), max_entries=3)
    for i in [1, 2, 3, 4, 5]:
        store.add(i)
    # Oldest two trimmed; newest three remain.
    assert not store.contains(1)
    assert not store.contains(2)
    assert store.contains(3)
    assert store.contains(5)


def test_corrupt_file_does_not_crash(tmp_path: Path) -> None:
    p = tmp_path / "p.json"
    p.write_text("{not valid json")
    store = ProcessedStore(str(p))
    assert not store.contains(1)
    # Should still be able to write fresh.
    store.add(1)
    assert store.contains(1)


def test_add_is_idempotent(tmp_path: Path) -> None:
    store = ProcessedStore(str(tmp_path / "p.json"))
    store.add(1)
    store.add(1)
    store.add(1)
    # Internal list should not duplicate.
    assert store._ids == [1]
