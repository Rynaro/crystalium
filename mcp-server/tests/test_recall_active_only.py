"""W6 C4 — recall_active_only excludes deprecated/superseded crystals.

Integration via live components (BM25 path works without an embedder, so this
runs under CRYSTALIUM_SKIP_SLOW).

Container-first:
  docker compose run --rm crystalium pytest mcp-server/tests/test_recall_active_only.py -v
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from crystalium.config import Config
from crystalium.schemas import Scope
from crystalium.server import _build_components
from crystalium.trust import Tier

_NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)


def _build(tmp_path: Path, *, active_only: bool):
    cfg = Config(
        data_dir=tmp_path / f"rao-{active_only}",
        recall_active_only=active_only,
        rate_limit_per_minute=1_000_000,
    )
    return _build_components(cfg)


def _commit(episodic, summary: str) -> str:
    res = episodic.commit(
        payload={"summary": summary, "scope": {"project": "rao"}},
        provenance={"source": "verified_agent", "author_agent": "t",
                    "created_at": _NOW.isoformat()},
        caller_tier=Tier.T1,
    )
    return res["id"]


def _ids(aetheryte) -> list[str]:
    res = aetheryte.recall(Scope(project="rao"), "alpha bravo charlie token", 10, None, Tier.T1)
    return [r.id for r in res.records]


def test_identity_scope_crosses_aliases_only(tmp_path: Path, sample_crystal) -> None:
    _, recall, *_, store = _build(tmp_path, active_only=True)
    for stored, requested in (("atlas", "locke"), ("nashu", "vigil")):
        query = f"quartz {stored}"
        row = sample_crystal(summary=query)
        row["scope"] = {"project": f"eidolon:{stored}", "agent_class_visibility": stored}
        row["provenance"]["author_agent"] = stored
        store.insert_crystal(row)
        scope = {"project": f"eidolon:{requested}", "agent_class_visibility": requested}
        ids = [r.id for r in recall.recall(Scope(**scope), query, 10, None, Tier.T1).records]
        assert ids == [row["id"]]
        assert store.count_for_export(**scope) == len(store.list_for_export(**scope)) == 1
        assert store.get_active_scoped_crystal(row["id"], scope)["scope"] == row["scope"]
        assert store.merge_provenance(row["id"], {"author_agent": requested})
        prov = store.get_crystal(row["id"])["provenance"]
        assert prov["author_agent"] == stored
        assert prov["merged_authors"] == [stored]
        for mismatch in ({"project": stored}, {"agent_class_visibility": "other"}):
            denied = {**scope, **mismatch}
            assert store.get_active_scoped_crystal(row["id"], denied) is None
            assert store.count_for_export(**denied) == 0
            assert not recall.recall(Scope(**denied), query, 10, None, Tier.T1).records


def test_off_returns_deprecated(tmp_path: Path) -> None:
    (_e, aetheryte, episodic, _s, _p, _x, _g, _sc, relational) = _build(tmp_path, active_only=False)
    keep = _commit(episodic, "alpha bravo charlie token good")
    gone = _commit(episodic, "alpha bravo charlie token rejected")
    relational.set_status(gone, "deprecated")
    got = _ids(aetheryte)
    assert keep in got and gone in got        # OFF: deprecated still surfaces (W5 behavior)


def test_on_excludes_deprecated_and_superseded(tmp_path: Path) -> None:
    (_e, aetheryte, episodic, _s, _p, _x, _g, _sc, relational) = _build(tmp_path, active_only=True)
    keep = _commit(episodic, "alpha bravo charlie token good")
    dep = _commit(episodic, "alpha bravo charlie token rejected")
    sup = _commit(episodic, "alpha bravo charlie token old")
    relational.set_status(dep, "deprecated")
    relational.mark_superseded(sup, keep, _NOW)   # sets temporal.t_valid_to
    got = _ids(aetheryte)
    assert keep in got
    assert dep not in got                          # deprecated excluded
    assert sup not in got                          # superseded excluded


def test_live_execution_ttl_in_recall_and_graph_export(
    tmp_path: Path, sample_crystal: Callable[..., dict[str, Any]]
) -> None:
    _, aetheryte, _, _, _, execution, _, _, relational = _build(tmp_path, active_only=True)
    scope = {"project": "rao-True"}
    checkpoint = execution.checkpoint({"scope": scope, "summary": "falcon plan checkpoint"}, Tier.T1)
    revision = execution.replan(
        {"scope": scope, "summary": "falcon plan revision", "supersedes_id": checkpoint["id"]},
        Tier.T1,
    )
    assert revision["supersedes"] == checkpoint["id"]

    now = datetime.now(timezone.utc)
    future = (now + timedelta(days=1)).isoformat()
    fixtures = [
        ("expired", "execution", (now - timedelta(days=1)).isoformat(), None),
        ("invalid", "execution", "9999-02-30T00:00:00+00:00", None),
        ("missing-timezone", "execution", "9999-02-28T00:00:00", None),
        ("superseded-with-future-ttl", "execution", future, revision["id"]),
        ("semantic-with-end-time", "semantic", future, None),
    ]
    for crystal_id, layer, expires_at, superseded_by in fixtures:
        record = sample_crystal(layer=layer, crystal_id=crystal_id, summary="falcon plan fixture")
        record["scope"] = scope
        record["temporal"].update(t_valid_to=expires_at, superseded_by=superseded_by)
        relational.insert_crystal(record)

    recalled = aetheryte.recall(Scope(**scope), "falcon plan", 10, None, Tier.T1)
    assert [record.id for record in recalled.records] == [revision["id"]]
    exported = relational.list_for_export(scope["project"])
    assert [record["id"] for record in exported] == [revision["id"]]
    assert relational.count_for_export(scope["project"]) == len(exported)
    history = relational.list_for_export(scope["project"], include_superseded=True)
    assert {checkpoint["id"], revision["id"]} <= {record["id"] for record in history}
    assert relational.count_for_export(scope["project"], include_superseded=True) == len(history)
