"""Tests for DAgger task lineage queries in data traceback."""

from __future__ import annotations

import contextlib

from hc_data_platform.episode_store.detail.traceback import (
    list_task_lineages,
    task_lineage,
)


class _FakeCursor:
    def __init__(self, responses):
        self._responses = list(responses)
        self._current = None

    def execute(self, sql, params=None):
        del sql, params
        self._current = self._responses.pop(0)

    def fetchone(self):
        return self._current

    def fetchall(self):
        return self._current


class _FakeRepo:
    def __init__(self, responses):
        self._cursor = _FakeCursor(responses)

    @contextlib.contextmanager
    def transaction(self):
        yield self._cursor


def test_task_lineage_builds_ancestors_children_and_nodes() -> None:
    repo = _FakeRepo(
        [
            ("t_r1",),
            [
                ("t_root", "00000001", "Base", "ACTIVE", "ds_1", None, {"scene_fingerprint": "fp-1"}, "抓", "Pick", 0, 20, "t_root"),
                ("t_r1", "00000002", "DAgger R1", "ACTIVE", "ds_2", "t_root", {"scene_fingerprint": "fp-1"}, "抓", "Pick", 1, 12, "t_root"),
                ("t_r2", "00000003", "DAgger R2", "ACTIVE", "ds_3", "t_r1", {"scene_fingerprint": "fp-2"}, "抓", "Pick", 2, 5, "t_root"),
            ],
        ]
    )
    graph = task_lineage(repo, ("org_1", "proj_1", "cn-bj"), collection_task_id="t_r1")
    assert graph.root_task_id == "t_root"
    assert graph.focus_task_id == "t_r1"
    assert [n.collection_task_id for n in graph.ancestors] == ["t_root"]
    assert [n.collection_task_id for n in graph.children] == ["t_r2"]
    assert len(graph.nodes) == 3
    assert graph.nodes[2].scene_fingerprint == "fp-2"


def test_list_task_lineages_detects_fingerprint_mismatch() -> None:
    repo = _FakeRepo(
        [
            [("t_root", "00000001", "Base", 3, 2, 37, 2)],
        ]
    )
    items = list_task_lineages(repo, ("org_1", "proj_1", "cn-bj"))
    assert len(items) == 1
    assert items[0].scene_fingerprint_mismatch is True
    assert items[0].total_episodes == 37
