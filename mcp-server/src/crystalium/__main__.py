"""CRYSTALIUM CLI — entry-point for all operator interactions.

Subcommands:
  serve     — start the MCP server (stdio transport, D2)
  index     — bulk-load a directory of .md/.txt files into Episodic (T0)
  recall    — read-only one-shot hybrid recall (out-of-MCP-session, BM25 fast path)
  commit    — one-shot WRITE to Episodic (out-of-MCP-session; recall's write counterpart, v1.7)
  ingest    — one-shot WRITE of an inbound ECL handoff envelope (out-of-MCP-session, v1.8)
  export    — export the scoped memory graph as nodes[]+edges[] (JSON; GraphML/Cytoscape in W-GE6)
  dream     — manually trigger the Dream worker
  doctor    — health checks: imports, config, schemas, data_dir writable, optional deps
  canary    — run the canary suite (W5 stub in v0.1)
  promote   — manage pending promotion queue (list / review)

Usage (container-first):
  docker compose run --rm crystalium python -m crystalium <subcommand>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

import click

# Module-level imports make these names patchable in tests via
# `patch("crystalium.__main__.RelationalStore")` etc.
from crystalium.storage.relational import RelationalStore  # noqa: F401 — test-patchable
from crystalium.gate import PromotionGate  # noqa: F401 — test-patchable
from crystalium.enforcement import Enforcement  # noqa: F401 — test-patchable
from crystalium.export.graph_export import GraphExporter  # noqa: F401 — test-patchable


def _select_importance_fn(config):
    """W2: pick EVB (Gain x Need) or legacy importance_score per config.evb_enabled.

    Mirrors server._build_components so CLI-built components honour the same flag.
    """
    from crystalium.importance import importance_score

    if config.evb_enabled:
        from crystalium.evb import make_evb_scorer

        return make_evb_scorer(config.evb_gain_weights, config.evb_need_weights)
    return importance_score


# ---------------------------------------------------------------------------
# CLI group
# ---------------------------------------------------------------------------


@click.group()
@click.version_option(prog_name="crystalium")
def cli() -> None:
    """CRYSTALIUM — portable memory harness for the Eidolons."""


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Path to crystalium.yaml (default: crystalium.yaml in cwd or env vars).",
)
def serve(config_path: Optional[Path]) -> None:
    """Start the CRYSTALIUM MCP server over stdio or Streamable HTTP."""
    import asyncio

    from crystalium.config import Config

    if config_path and config_path.exists():
        config = Config.from_yaml(config_path)
    else:
        config = Config.from_env()

    transport = (config.transport or "stdio").lower()
    if transport == "stdio":
        import structlog

        # Server imports can log before the stdio transport starts.
        structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))
        from crystalium.server import run_stdio

        asyncio.run(run_stdio(config))
    elif transport in ("http", "streamable-http", "streamable_http"):
        from crystalium.server import run_http

        asyncio.run(run_http(config))
    else:
        raise click.ClickException(
            f"Transport {config.transport!r} is not supported. "
            "Use CRYSTALIUM_TRANSPORT=stdio (default) or http."
        )


# ---------------------------------------------------------------------------
# index
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("path", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
)
@click.option(
    "--ext",
    "extensions",
    multiple=True,
    default=(".md", ".txt"),
    help="File extensions to index (default: .md .txt).",
    show_default=True,
)
def index(path: Path, config_path: Optional[Path], extensions: tuple[str, ...]) -> None:
    """Bulk-load a directory of files into Episodic (T0).

    PATH can be a directory (recursive) or a single file.
    """
    from datetime import datetime, timezone

    from crystalium.config import Config
    from crystalium.layers.episodic import EpisodicLayer
    from crystalium.aetheryte.redact import Redactor
    from crystalium.enforcement import Enforcement
    from crystalium.storage.blob import BlobStore
    from crystalium.storage.relational import RelationalStore
    from crystalium.schemas import Provenance
    from crystalium.trust import Tier

    if config_path and config_path.exists():
        config = Config.from_yaml(config_path)
    else:
        config = Config.from_env()

    blob_store = BlobStore(root=config.blob_root)
    relational = RelationalStore(db_path=config.sqlite_path)
    enforcement = Enforcement(config)
    redactor = Redactor(config=config)

    importance_fn = _select_importance_fn(config)
    episodic = EpisodicLayer(
        blob_store=blob_store,
        relational=relational,
        vector_store=None,
        graph_store=None,
        enforcement=enforcement,
        redactor=redactor,
        importance_fn=importance_fn,
    )

    p = path.resolve()
    files: list[Path]
    if p.is_file():
        files = [p]
    else:
        files = [f for f in p.rglob("*") if f.is_file() and f.suffix in extensions]

    if not files:
        click.echo(f"No files matching {extensions} found in {path}")
        return

    now = datetime.now(timezone.utc)
    provenance = Provenance(
        source="human",
        author_agent="crystalium-cli",
        task_id=None,
        created_at=now,
    )

    ok = 0
    errors = 0
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
            payload = {
                "summary": text[:256].strip() or f.name,
                "content": text,
                "scope": {"project": "default", "agent_class_visibility": "all"},
            }
            result = episodic.commit(payload=payload, provenance=provenance, caller_tier=Tier.T0)
            ok += 1
            click.echo(f"  indexed {f.name} → {result['id'][:8]}")
        except Exception as exc:
            errors += 1
            click.echo(f"  ERROR {f.name}: {exc}", err=True)

    click.echo(f"\nDone: {ok} indexed, {errors} errors.")


# ---------------------------------------------------------------------------
# recall — read-only one-shot hybrid recall (GAP-2; out-of-MCP-session)
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--query", required=True, help="Free-text recall query.")
@click.option(
    "--scope-project",
    "scope_project",
    required=True,
    help="Scope.project (min_length=1).",
)
@click.option(
    "--scope-visibility",
    "scope_visibility",
    default=None,
    help="Scope.agent_class_visibility (default: None → all).",
)
@click.option(
    "--k",
    default="10",
    type=str,
    show_default=True,
    help=(
        "Max records to return. Clamped to [1, 100] (crystalium#36 / C-11); a "
        "non-numeric value falls back to 10 rather than raising — accepts a raw "
        "string (not click's int type) so a garbage value degrades instead of "
        "being rejected at the CLI parse layer."
    ),
)
@click.option(
    "--layers",
    "layers_csv",
    default=None,
    help="CSV subset of episodic,semantic,procedural,execution (default: all four).",
)
@click.option(
    "--full/--no-full",
    "full",
    default=False,
    help="Construct vector+graph arms (server Null-fallback pattern; cold-start heavy).",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "text"]),
    default="json",
    show_default=True,
    help="Output format: json = RecallResult JSON; text = compact per-record lines.",
)
@click.option(
    "--explain",
    "explain",
    is_flag=True,
    default=False,
    help=(
        "v1.6: attach a diagnostic `explain` object (candidate/filter counts, "
        "arm status, store totals, distinct project keys present). Bypasses "
        "the recall cache."
    ),
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Path to crystalium.yaml (default: env vars).",
)
def recall(
    query: str,
    scope_project: str,
    scope_visibility: Optional[str],
    k: str,
    layers_csv: Optional[str],
    full: bool,
    fmt: str,
    explain: bool,
    config_path: Optional[Path],
) -> None:
    """Read-only hybrid recall from CRYSTALIUM memory (one-shot; out-of-MCP-session).

    FAST PATH (default): BM25/FTS5 only — no torch/lance/kuzu imports.
    --full: construct vector+graph arms (server Null-fallback pattern; cold-start heavy).
    NEVER writes to the store. Exit 0 on success, exit 1 on error (stderr message).
    """
    import os
    import structlog

    # Route all structlog output to stderr so stdout carries exactly one JSON document
    # (or --format text lines).  Scoped to this command only; serve behavior is untouched
    # because serve calls telemetry.configure_logging() after startup which overwrites this.
    #
    # Use sys.__stderr__ (the real stderr fd) rather than sys.stderr so that Click's
    # CliRunner — which replaces sys.stderr with a capture buffer — does not mix log
    # lines into the captured stdout.  In production Docker, sys.__stderr__ is sys.stderr.
    _stderr = getattr(sys, "__stderr__", sys.stderr) or sys.stderr
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=_stderr))

    # Lazy imports — heavy deps are NEVER pulled on the fast path (D-G2b).
    # All collaborator imports live INSIDE the function body so that
    # `recall --help` does not trigger any heavy-dep resolution.
    from crystalium.config import Config
    from crystalium.aetheryte.retrieve import Aetheryte
    from crystalium.aetheryte.redact import Redactor
    from crystalium.composer import Composer
    from crystalium.enforcement import Enforcement
    from crystalium.schemas import Scope
    from crystalium.server import _NullVectorStore, _NullGraphStore, normalize_k
    from crystalium.storage.relational import RelationalStore
    from crystalium.trust import Tier

    config = (
        Config.from_yaml(config_path)
        if (config_path and config_path.exists())
        else Config.from_env()
    )

    relational = RelationalStore(db_path=config.sqlite_path)
    enforcement = Enforcement(config)
    redactor = Redactor(config=config)
    composer = Composer(config, recall_relevance_primary=config.recall_relevance_primary)
    importance_fn = _select_importance_fn(config)

    if full:
        # --full: construct vector+graph with the server's Null-fallback pattern.
        try:
            from crystalium.storage.vector import VectorStore

            vector_store = VectorStore(lance_dir=config.lance_path)
        except Exception:  # noqa: BLE001
            vector_store = _NullVectorStore()
        try:
            from crystalium.storage.graph import GraphStore

            graph_store = GraphStore(kuzu_dir=config.kuzu_path)
        except Exception:  # noqa: BLE001
            graph_store = _NullGraphStore()
    else:
        # FAST PATH: BM25/FTS5 only. No vector/graph construction, no heavy imports.
        vector_store = _NullVectorStore()
        graph_store = _NullGraphStore()

    aetheryte = Aetheryte(
        relational=relational,
        vector_store=vector_store,
        graph_store=graph_store,
        enforcement=enforcement,
        redactor=redactor,
        importance_fn=importance_fn,
        composer=composer,
        # READ-ONLY guarantee: never persist dynamics, never run FSRS lapse writes.
        persist_dynamics=False,
        forgetting_fsrs=False,
        recall_active_only=config.recall_active_only,
        recall_relevance_primary=config.recall_relevance_primary,
        recall_weighted_fusion=config.recall_weighted_fusion,
        fusion_weight_dense=config.fusion_weight_dense,
        fusion_weight_derived=config.fusion_weight_derived,
        fusion_sparse_boost_alpha=config.fusion_sparse_boost_alpha,
        recall_seed_derived_credit=config.recall_seed_derived_credit,
    )

    # Parse and validate --layers CSV.
    layers = None
    if layers_csv:
        valid_layers = {"episodic", "semantic", "procedural", "execution"}
        layers = [s.strip() for s in layers_csv.split(",") if s.strip()]
        bad = [lay for lay in layers if lay not in valid_layers]
        if bad:
            raise click.ClickException(
                f"Unknown layer(s): {', '.join(bad)} "
                f"(valid: {', '.join(sorted(valid_layers))})"
            )

    scope = Scope(project=scope_project, agent_class_visibility=scope_visibility, sensitivity_tag=None)
    caller_tier = Tier.from_str(os.environ.get("CRYSTALIUM_CALLER_TIER", "T1"))
    # crystalium#36 / DP-3d / C-11: same clamp-to-[1,100] / fallback-to-10 rule as
    # server._handle_recall (normalize_k is the single source of truth for both).
    k_clamped = normalize_k(k)

    try:
        result = aetheryte.recall(
            scope=scope, query=query, k=k_clamped, layers=layers, caller_tier=caller_tier,
            explain=explain,
        )
    except Exception as exc:  # enforcement error or store error → exit 1
        raise click.ClickException(f"recall failed: {exc}") from exc

    if fmt == "json":
        # exclude_none: `explain` is the only Optional field on RecallResult, so
        # a non-explain call's JSON shape is byte-identical to pre-v1.6.
        click.echo(json.dumps(result.model_dump(exclude_none=True), default=str))
    else:
        for r in result.records:
            d = r.model_dump() if hasattr(r, "model_dump") else r
            click.echo(f"[{d['layer']}/{d['trust_tier']}] {d['summary']}")


# ---------------------------------------------------------------------------
# commit — one-shot WRITE counterpart to recall (GAP-2 follow-up, v1.7;
# out-of-MCP-session; unblocks the Eidolons nexus round-trip memory canary)
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--summary",
    "summary",
    required=True,
    help=(
        "Human-readable summary — the sole FTS-indexed field. MUST pass the "
        "v1.6 mechanical summary-quality gate (crystalium.quality.is_poor_summary): "
        "(1) >= 24 chars after stripping, (2) >= 3 alphabetic words (maximal "
        "A-Za-z runs), and (3) NOT shaped like a bare machine label "
        "(regex ^[a-z_]+:[0-9a-f-]+$, e.g. 'plan_checkpoint:08234787'). "
        "Unlike the MCP crystalium.commit tool — where a failing summary is "
        "only advisory (summary_quality: 'poor') because an agent is present "
        "in-session to read the advisory back and fix it — this one-shot CLI "
        "writer has no session to read it back, so a failing summary is a "
        "HARD rejection here (exit 1, nothing written)."
    ),
)
@click.option(
    "--content",
    "content",
    default=None,
    help="Full content to persist (default: the --summary text, mirrors index()).",
)
@click.option(
    "--scope-project",
    "scope_project",
    required=True,
    help="Scope.project (min_length=1).",
)
@click.option(
    "--scope-visibility",
    "scope_visibility",
    default=None,
    help="Scope.agent_class_visibility (default: None → all).",
)
@click.option(
    "--source",
    "source",
    type=click.Choice(["human", "verified_agent", "unverified_agent", "environment"]),
    default="environment",
    show_default=True,
    help="Provenance.source. Default 'environment' — this is a mechanical, out-of-session writer.",
)
@click.option(
    "--author-agent",
    "author_agent",
    default="crystalium-cli",
    show_default=True,
    help="Provenance.author_agent.",
)
@click.option(
    "--task-id",
    "task_id",
    default=None,
    help="Provenance.task_id (default: None).",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "text"]),
    default="json",
    show_default=True,
    help="Output format: json = full commit result; text = just the new crystal id.",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Path to crystalium.yaml (default: env vars).",
)
def commit(
    summary: str,
    content: Optional[str],
    scope_project: str,
    scope_visibility: Optional[str],
    source: str,
    author_agent: str,
    task_id: Optional[str],
    fmt: str,
    config_path: Optional[Path],
) -> None:
    """One-shot WRITE to CRYSTALIUM Episodic memory (out-of-MCP-session; recall's write counterpart).

    The mechanical write half of the GAP-2 out-of-session CLI pairing: `recall` reads,
    `commit` writes. Unlike `recall`, this command DOES write — it is gated by the
    v1.6 summary-quality check (hard-reject here; see --summary help for the exact
    mechanical rules) and by enforcement (tier × layer × op). Exit 0 on success
    (JSON commit result, or with --format text just the new crystal id); exit 1 on
    any rejection (stderr message).
    """
    import os
    from datetime import datetime, timezone

    import structlog

    # Route all structlog output to stderr so stdout carries exactly one JSON document
    # (or, with --format text, just the crystal id). Mirrors recall()'s discipline above:
    # sys.__stderr__ (the real stderr fd) is used rather than sys.stderr so that Click's
    # CliRunner — which replaces sys.stderr with a capture buffer — does not mix log
    # lines into the captured stdout. In production Docker, sys.__stderr__ is sys.stderr.
    _stderr = getattr(sys, "__stderr__", sys.stderr) or sys.stderr
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=_stderr))

    # Lazy imports — heavy deps are NEVER pulled just to run `commit --help`
    # (D-G2b discipline; mirrors recall()/index()). All collaborator imports live
    # INSIDE the function body.
    from crystalium.config import Config
    from crystalium.layers.episodic import EpisodicLayer
    from crystalium.aetheryte.redact import Redactor
    from crystalium.enforcement import Enforcement
    from crystalium.storage.blob import BlobStore
    from crystalium.storage.relational import RelationalStore
    from crystalium.quality import POOR_SUMMARY_ADVICE, is_poor_summary
    from crystalium.schemas import Provenance
    from crystalium.trust import Tier

    # Hard gate (see --summary help): the MCP tool's soft/advisory behavior only
    # makes sense when an agent is in-session to read the advisory back; this is
    # a one-shot mechanical writer with no such reader, so reject up front instead
    # of silently landing a crystal no BM25/FTS5 query could ever find.
    if is_poor_summary(summary):
        raise click.ClickException(
            f"summary rejected by the v1.6 quality gate: {POOR_SUMMARY_ADVICE}"
        )

    config = (
        Config.from_yaml(config_path)
        if (config_path and config_path.exists())
        else Config.from_env()
    )

    blob_store = BlobStore(root=config.blob_root)
    relational = RelationalStore(db_path=config.sqlite_path)
    enforcement = Enforcement(config)
    redactor = Redactor(config=config)
    importance_fn = _select_importance_fn(config)

    episodic = EpisodicLayer(
        blob_store=blob_store,
        relational=relational,
        vector_store=None,
        graph_store=None,
        enforcement=enforcement,
        redactor=redactor,
        importance_fn=importance_fn,
    )

    now_utc = datetime.now(timezone.utc)
    provenance = Provenance(
        source=source,
        author_agent=author_agent,
        task_id=task_id,
        created_at=now_utc,
    )

    # caller_tier default: T0 (asymmetric vs recall's T1 default above). Per
    # trust.py, T0 is actually the HIGHEST-trust tier in this codebase's ordering
    # (T0=human operator .. T3=environment/tool-ingested) — so this default is
    # NOT a literal "least-trusted" floor in the tier-enum sense. Practically it
    # has little gating effect here: EpisodicLayer.commit's only target (episodic)
    # has ceiling T3 (universally writable — every tier is admitted), so
    # caller_tier only decides the trust_tier stamped on the resulting crystal and
    # (T3 only) whether it lands quarantined. Override with CRYSTALIUM_CALLER_TIER
    # (e.g. T3) for a caller that wants its unverified writes quarantined pending
    # review instead of landing as 'unverified'.
    caller_tier = Tier.from_str(os.environ.get("CRYSTALIUM_CALLER_TIER", "T0"))

    payload = {
        "summary": summary,
        "content": content if content is not None else summary,
        "scope": {"project": scope_project, "agent_class_visibility": scope_visibility},
    }

    try:
        result = episodic.commit(payload=payload, provenance=provenance, caller_tier=caller_tier)
    except Exception as exc:  # gate rejection, enforcement error, or store error → exit 1
        raise click.ClickException(f"commit failed: {exc}") from exc

    if fmt == "json":
        click.echo(json.dumps(result, default=str))
    else:
        click.echo(result["id"])


# ---------------------------------------------------------------------------
# ingest — one-shot WRITE of an inbound ECL handoff envelope (v1.8; out-of-
# MCP-session third verb of the GAP-2 pairing: recall reads, commit writes a
# caller-typed summary, ingest writes a roster ECL envelope + artifact payload)
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--envelope",
    "envelope_json",
    required=True,
    help=(
        "Inbound ECL handoff envelope as a JSON string (v1.x or v2.x; 11 required "
        "top-level fields — envelope_version/message_id/thread_id/parent_id/from/"
        "to/performative/objective/artifact/integrity/trace — plus artifact/"
        "integrity/from-to sub-fields). Parsed with json.loads; a parse failure or "
        "structural validation error exits 1 with a stderr message, never a Python "
        "traceback. Validation is required-fields-only: extra top-level fields "
        "(e.g. a composer's topic_key/contains_tool_origin) are tolerated, not "
        "rejected."
    ),
)
@click.option(
    "--payload",
    "payload",
    required=True,
    help=(
        "Artifact payload text. G7 integrity binding: the raw UTF-8 bytes of THIS "
        "argument (before any --payload-encoding decoding) must hash to the "
        "envelope's declared artifact.sha256 when one is declared, or ingest exits "
        "1 (INGEST_PAYLOAD_HASH_MISMATCH) with no crystal written."
    ),
)
@click.option(
    "--payload-encoding",
    "payload_encoding",
    type=click.Choice(["utf8", "base64", "json"]),
    default="utf8",
    show_default=True,
    help=(
        "How --payload is decoded into the crystal's encoding_context."
        "native_artifact (verbatim preservation). Matches the MCP crystalium."
        "ingest tool's payload_encoding argument name."
    ),
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "text"]),
    default="json",
    show_default=True,
    help="Output format: json = full ingest result; text = just the new crystal id.",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Path to crystalium.yaml (default: env vars).",
)
def ingest(
    envelope_json: str,
    payload: str,
    payload_encoding: str,
    fmt: str,
    config_path: Optional[Path],
) -> None:
    """One-shot WRITE of an inbound ECL handoff envelope (out-of-MCP-session).

    Reuses `crystalium.server._handle_ingest` verbatim over a light one-shot
    component stack (the `commit` verb's precedent: None vector/graph stores;
    all four layers real-instantiated for exact-signature parity, though only
    Episodic is reachable while `_KIND_TO_LAYER` stays empty). Everything
    `_handle_ingest` does is INHERITED, not reimplemented here:

    \b
    - Envelope validation (11 required fields; extra fields tolerated) and the
      G7 raw-payload-bytes-hash-to-artifact.sha256 check.
    - Tier is ENVELOPE-DERIVED MIN-trust (`resolve_caller_tier`): the source
      identity (from.eidolon) sets the ceiling; a trace.tier token may only
      self-downgrade, never self-elevate. Unlike `commit` (CRYSTALIUM_CALLER_TIER,
      default T0) and `recall` (default T1), this verb NEVER reads
      CRYSTALIUM_CALLER_TIER — an env override here would be a laundering vector
      around the envelope's own attested source.
    - Tool-origin / unknown-identity artifacts land Episodic-quarantined (T3 is
      the only tier Episodic accepts unconditionally); quarantine does not
      exclude a crystal from default one-shot recall (unchanged store behavior).
    - Scope canonicalization (v1.6 `normalize_write_scope`): scope.project is
      rewritten to the canonical (data-dir-derived) project key; the caller's
      original project/thread_id is preserved verbatim in scope.project_raw.
      NOTE the FINDING-107 asymmetry: the `commit` CLI verb stores
      --scope-project VERBATIM (no normalization) — `ingest` DOES normalize,
      matching the MCP crystalium.ingest tool's behavior exactly.
    - NO summary-quality gate — unlike `commit`'s hard CLI rejection. Ingest's
      summary is server-composed (f"{artifact.kind}: {objective}"), not
      caller-typed prose, so the failure mode the commit gate defends against
      (a human-typed summary no FTS query could find) does not apply; gating it
      would also make this CLI wrapper reject envelopes the MCP ingest tool
      accepts, breaking the parity this verb exists to preserve.

    Exit 0 = success, stdout is exactly one JSON document (or, with --format
    text, just the new crystal id). Any rejection -> click.ClickException,
    exit 1, nothing written and no stdout JSON.
    """
    import structlog

    # Route all structlog output to stderr so stdout carries exactly one JSON
    # document (or, with --format text, just the crystal id). Mirrors commit()'s
    # discipline above: sys.__stderr__ (the real stderr fd) is used rather than
    # sys.stderr so that Click's CliRunner — which replaces sys.stderr with a
    # capture buffer — does not mix log lines into the captured stdout.
    _stderr = getattr(sys, "__stderr__", sys.stderr) or sys.stderr
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=_stderr))

    # Lazy imports — heavy deps are NEVER pulled just to run `ingest --help`
    # (D-G2b discipline; mirrors commit()/recall()/index()). All collaborator
    # imports, INCLUDING `crystalium.server` (for `_handle_ingest`), live INSIDE
    # the function body so `--help` never triggers them.
    from crystalium.config import Config
    from crystalium.enforcement import Enforcement
    from crystalium.gate import PromotionGate
    from crystalium.layers.episodic import EpisodicLayer
    from crystalium.layers.execution import ExecutionLayer
    from crystalium.layers.procedural import ProceduralLayer
    from crystalium.layers.semantic import SemanticLayer
    from crystalium.aetheryte.redact import Redactor
    from crystalium.storage.blob import BlobStore
    from crystalium.storage.relational import RelationalStore

    try:
        envelope = json.loads(envelope_json)
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"--envelope is not valid JSON: {exc}") from exc
    if not isinstance(envelope, dict):
        raise click.ClickException("--envelope must decode to a JSON object.")

    config = (
        Config.from_yaml(config_path)
        if (config_path and config_path.exists())
        else Config.from_env()
    )

    blob_store = BlobStore(root=config.blob_root)
    relational = RelationalStore(db_path=config.sqlite_path)
    enforcement = Enforcement(config)
    redactor = Redactor(config=config)
    importance_fn = _select_importance_fn(config)

    # Light one-shot stack (commit-verb precedent): None vector/graph stores.
    # Real instances of all four layers preserve _handle_ingest's exact
    # signature/parity even though only Episodic is reachable while
    # ingest_adapter._KIND_TO_LAYER stays empty at 1.8.0.
    episodic = EpisodicLayer(
        blob_store=blob_store,
        relational=relational,
        vector_store=None,
        graph_store=None,
        enforcement=enforcement,
        redactor=redactor,
        importance_fn=importance_fn,
    )
    gate = PromotionGate(config, relational, enforcement)
    semantic = SemanticLayer(
        blob_store=blob_store,
        relational=relational,
        vector_store=None,
        graph_store=None,
        enforcement=enforcement,
        gate=gate,
        redactor=redactor,
        importance_fn=importance_fn,
    )
    procedural = ProceduralLayer(
        blob_store=blob_store,
        relational=relational,
        enforcement=enforcement,
        gate=gate,
        redactor=redactor,
        importance_fn=importance_fn,
        data_dir=config.data_dir,
    )
    # ExecutionLayer.aetheryte is default-safe (None-guarded; execution.py) — no
    # recall-prefetch warming happens in this one-shot, session-less writer.
    execution = ExecutionLayer(
        blob_store=blob_store,
        relational=relational,
        enforcement=enforcement,
        importance_fn=importance_fn,
        aetheryte=None,
        recall_cache=None,
        recall_prefetch=False,
    )

    from crystalium.server import _handle_ingest

    try:
        result = _handle_ingest(
            {
                "envelope": envelope,
                "payload": payload,
                "payload_encoding": payload_encoding,
            },
            episodic,
            semantic,
            procedural,
            execution,
            config,
            recall_cache=None,
        )
    except Exception as exc:  # envelope validation / G7 hash / enforcement / store error → exit 1
        raise click.ClickException(f"ingest failed: {exc}") from exc

    if fmt == "json":
        click.echo(json.dumps(result, default=str))
    else:
        click.echo(result["id"])


# ---------------------------------------------------------------------------
# export — graph export (W-GE4, D3a) — read-only by default
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--scope-project",
    "scope_project",
    required=True,
    help="scope.project (min_length 1).",
)
@click.option(
    "--scope-visibility",
    "scope_visibility",
    default=None,
    help="agent_class_visibility filter (default: None → all).",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "graphml", "cytoscape"]),
    default="json",
    show_default=True,
    help="Output format. graphml/cytoscape adapters land in W-GE6; json is fully supported.",
)
@click.option(
    "--layers",
    "layers_csv",
    default=None,
    help="CSV subset of episodic,semantic,procedural,execution (default: all four).",
)
@click.option(
    "--limit",
    default=5000,
    type=int,
    show_default=True,
    help="Node cap (default 5000, hard max 10000).",
)
@click.option("--include-quarantined", "include_quarantined", is_flag=True, default=False)
@click.option("--include-deprecated", "include_deprecated", is_flag=True, default=False)
@click.option("--include-superseded", "include_superseded", is_flag=True, default=False)
@click.option("--all-visibility", "all_visibility", is_flag=True, default=False,
              help="Ignore agent_class_visibility filter; include crystals for all agents.")
@click.option("--include-content-ref", "include_content_ref", is_flag=True, default=False,
              help="Emit the opaque SHA-256 hash of episodic content_ref (hash only, never blob).")
@click.option("--include-drift", "include_drift", is_flag=True, default=False,
              help="Include CONFLICTS_WITH edges from drift_audit ledger (CONFLICT-2; default OFF).")
@click.option("--synthesize-links", "synthesize_links", is_flag=True, default=False,
              help="Read-only co-occurrence LINKS_TO fallback when KuzuDB has no edges (§5.4(b)).")
@click.option("--backfill-links", "backfill_links", is_flag=True, default=False,
              help="WRITE path: backfill LINKS_TO in KuzuDB from recent_crystal_ids (§5.4(a)). "
                   "Operator-gated; will prompt for confirmation unless --yes is given.")
@click.option(
    "--dangling-policy",
    "dangling_policy",
    type=click.Choice(["drop", "keep"]),
    default="drop",
    show_default=True,
    help="How to handle edges whose endpoint is not in the emitted nodes set.",
)
@click.option(
    "--output",
    "output_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Write artefact to file (default: stdout).",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
    help="Path to crystalium.yaml (default: env vars).",
)
@click.option("--yes", is_flag=True, default=False,
              help="Skip confirmation prompts (e.g. for --backfill-links).")
def export(
    scope_project: str,
    scope_visibility: Optional[str],
    fmt: str,
    layers_csv: Optional[str],
    limit: int,
    include_quarantined: bool,
    include_deprecated: bool,
    include_superseded: bool,
    all_visibility: bool,
    include_content_ref: bool,
    include_drift: bool,
    synthesize_links: bool,
    backfill_links: bool,
    dangling_policy: str,
    output_path: Optional[Path],
    config_path: Optional[Path],
    yes: bool,
) -> None:
    """Export the scoped memory graph as nodes[]+edges[] canonical JSON (D3a).

    READ-ONLY by default. The SOLE exception is --backfill-links (operator-gated
    WRITE to KuzuDB graph adjacency; prints a warning and requires confirmation).
    Uses the same GraphExporter core as the MCP crystalium.graph_export tool (G-GE6 parity).
    Exit 0 on success, exit 1 on error (stderr message), mirroring recall.

    --format graphml/cytoscape adapters land in W-GE6; for now those values are
    accepted but will raise NotImplementedError at runtime until W-GE6.
    """
    import structlog

    # Route all structlog output to stderr so stdout carries exactly one JSON document.
    # Use sys.__stderr__ (the real stderr fd) so CliRunner capture buffers stay clean.
    _stderr = getattr(sys, "__stderr__", sys.stderr) or sys.stderr
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=_stderr))

    # Lazy heavy imports inside the body (mirror recall discipline — D-G2b).
    # NOTE: GraphExporter is ALSO imported at module-level (test-patchable via
    # `patch("crystalium.__main__.GraphExporter")`). The local import below is
    # for ExportFlags only; we access GraphExporter via the module-level binding
    # so that tests can patch it at the __main__ namespace.
    import crystalium.__main__ as _this_module
    from crystalium.config import Config
    from crystalium.aetheryte.redact import Redactor
    from crystalium.server import _NullGraphStore
    from crystalium.storage.relational import RelationalStore as _RS
    from crystalium.export.graph_export import ExportFlags

    config = (
        Config.from_yaml(config_path)
        if (config_path and config_path.exists())
        else Config.from_env()
    )

    # --backfill-links is a write path; require explicit confirmation (§5.4(a), spec §8.1).
    if backfill_links:
        import structlog as _slog
        _log = _slog.get_logger("crystalium.cli.export")
        _log.warning(
            "backfill_links_write_path",
            project=scope_project,
            advice="--backfill-links will WRITE graph adjacency to KuzuDB. "
                   "This is irreversible for any previously-absent edges.",
        )
        if not yes:
            click.confirm(
                f"Write LINKS_TO backfill to KuzuDB for project {scope_project!r}? "
                "This modifies graph adjacency (not crystals).",
                abort=True,
            )

    # Parse --layers CSV.
    layers = None
    if layers_csv:
        valid_layers = {"episodic", "semantic", "procedural", "execution"}
        layers = [s.strip() for s in layers_csv.split(",") if s.strip()]
        bad = [lay for lay in layers if lay not in valid_layers]
        if bad:
            raise click.ClickException(
                f"Unknown layer(s): {', '.join(bad)} "
                f"(valid: {', '.join(sorted(valid_layers))})"
            )

    # Build stores.  Fast path: relational always needed; kuzu only when --backfill-links
    # or when we want real LINKS_TO edges (try to construct; fall back to _NullGraphStore).
    relational = _RS(db_path=config.sqlite_path)
    redactor = Redactor(config=config)

    try:
        from crystalium.storage.graph import GraphStore as _GraphStore
        graph_store = _GraphStore(kuzu_dir=config.kuzu_path)
    except Exception:  # noqa: BLE001 — kuzu absent or init error → null fallback
        graph_store = _NullGraphStore()

    flags = ExportFlags(
        include_quarantined=include_quarantined,
        include_deprecated=include_deprecated,
        include_superseded=include_superseded,
        all_visibility=all_visibility,
        include_content_ref=include_content_ref,
        include_drift=include_drift,
        synthesize_links=synthesize_links,
        backfill_links=backfill_links,
        dangling_policy=dangling_policy,
    )

    scope = {
        "project": scope_project,
        "agent_class_visibility": scope_visibility,
        "sensitivity_tag": "none",
    }

    # Use the module-level GraphExporter so tests can patch it at __main__.GraphExporter.
    exporter = _this_module.GraphExporter(relational_store=relational, graph_store=graph_store)

    try:
        result = exporter.export(
            scope=scope,
            layers=layers,
            limit=limit,
            include_flags=flags,
            redactor=redactor,
        )
    except Exception as exc:
        raise click.ClickException(f"export failed: {exc}") from exc

    # Format adapters (graphml/cytoscape land in W-GE6; stub them for now).
    if fmt == "json":
        payload = json.dumps(result, default=str)
    elif fmt == "graphml":
        try:
            from crystalium.export.adapters import to_graphml
            payload = to_graphml(result)
        except ImportError:
            raise click.ClickException(
                "graphml adapter not yet available (lands in W-GE6). Use --format json."
            )
    elif fmt == "cytoscape":
        try:
            from crystalium.export.adapters import to_cytoscape
            payload = json.dumps(to_cytoscape(result), default=str)
        except ImportError:
            raise click.ClickException(
                "cytoscape adapter not yet available (lands in W-GE6). Use --format json."
            )
    else:
        raise click.ClickException(f"Unknown format: {fmt!r}")

    if output_path is not None:
        output_path = Path(output_path)
        output_path.write_text(payload, encoding="utf-8")
        click.echo(str(output_path), err=False)
    else:
        click.echo(payload)


# ---------------------------------------------------------------------------
# forget — right-to-be-forgotten (W4): the ONE sanctioned hard-delete
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("crystal_id")
@click.option("--reason", required=True, help="Audited reason for the erasure.")
@click.option("--config", "config_path", type=click.Path(exists=False, path_type=Path), default=None)
@click.option("--yes", is_flag=True, default=False, help="Skip the interactive confirmation.")
def forget(crystal_id: str, reason: str, config_path: Optional[Path], yes: bool) -> None:
    """Operator right-to-be-forgotten: hard-tombstone a crystal (T0, audited).

    The SOLE exception to never-hard-delete. Routes through the `forget`
    enforcement op (T0-only), writes a forget_audit row, then deletes the crystal
    row + its blob. Irreversible.
    """
    import datetime as _dt

    from crystalium.config import Config
    from crystalium.enforcement import Enforcement
    from crystalium.storage.blob import BlobStore
    from crystalium.trust import Tier

    config = Config.from_yaml(config_path) if (config_path and config_path.exists()) else Config.from_env()
    relational = RelationalStore(db_path=config.sqlite_path)
    enforcement = Enforcement(config)
    blob_store = BlobStore(root=config.blob_root)

    crystal = relational.get_crystal(crystal_id)
    if crystal is None:
        raise click.ClickException(f"Crystal not found: {crystal_id!r}")
    layer = crystal.get("layer", "episodic")

    # Operator gate THROUGH the chokepoint: forget op is T0-only.
    try:
        enforcement.assert_tier_allowed("crystalium.forget", layer, Tier.T0, "forget")
    except Exception as exc:
        raise click.ClickException(f"forget denied by enforcement: {exc}") from exc

    if not yes:
        click.confirm(
            f"Permanently erase crystal {crystal_id!r} ({layer})? This is irreversible.",
            abort=True,
        )

    now = _dt.datetime.now(_dt.timezone.utc)
    relational.tombstone(crystal_id, reason, actor_tier=str(Tier.T0), now=now)
    content_ref = crystal.get("content_ref")
    if content_ref:
        try:
            blob_store.tombstone(content_ref)
        except Exception as exc:  # blob already gone / shared — audit row already written
            click.echo(f"  (blob tombstone note: {exc})", err=True)

    # Battle-test fix (HIGH — RTBF completeness): the relational row + blob are not
    # the only physical copies. The dense embedding (LanceDB) and the graph node
    # (KuzuDB) must also be erased, or the forgotten content survives as a vector +
    # node on disk. Best-effort: heavy deps may be absent in light deployments.
    try:
        from crystalium.storage.graph import GraphStore
        from crystalium.storage.vector import VectorStore

        VectorStore(lance_dir=config.lance_path).delete(crystal_id)
        GraphStore(kuzu_dir=config.kuzu_path).delete_node(crystal_id)
    except Exception as exc:  # noqa: BLE001
        click.echo(f"  (vector/graph erase note: {exc})", err=True)

    click.echo(f"Forgotten: {crystal_id} (audited; reason={reason!r}).")


# ---------------------------------------------------------------------------
# dream
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--force", is_flag=True, default=False, help="Force a Dream run even if gap not met.")
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
)
def dream(force: bool, config_path: Optional[Path]) -> None:
    """Manually trigger the Dream worker consolidation run."""
    from crystalium.config import Config
    from crystalium.dream.worker import DreamWorker
    from crystalium.dream.scheduler import DreamScheduler, _make_run_id
    from crystalium.enforcement import Enforcement
    from crystalium.gate import PromotionGate
    from crystalium.storage.relational import RelationalStore

    if config_path and config_path.exists():
        config = Config.from_yaml(config_path)
    else:
        config = Config.from_env()

    relational = RelationalStore(db_path=config.sqlite_path)
    enforcement = Enforcement(config)
    gate = PromotionGate(config, relational, enforcement)

    worker = DreamWorker(
        relational=relational,
        vector_store=None,
        graph_store=None,
        enforcement=enforcement,
        gate=gate,
        importance_fn=_select_importance_fn(config),
        persist_dynamics=config.evb_enabled,
        replay_evb=config.dream_replay_evb,
        interleave=config.dream_interleave,
        interleave_ratio=config.dream_interleave_ratio,
        stc=config.dream_stc,
        stc_threshold=config.stc_threshold,
        stc_window_s=config.stc_window_s,
    )

    if force:
        run_id = _make_run_id()
        click.echo(f"Forcing Dream run: {run_id}")
        worker.enqueue(run_id)
        worker.run_pending()
        click.echo("Dream run complete.")
    else:
        scheduler = DreamScheduler(config=config, worker=worker, store=relational)
        triggered = scheduler.on_session_end()
        if triggered:
            click.echo(f"Dream enqueued: {triggered}")
            worker.run_pending()
            click.echo("Dream run complete.")
        else:
            click.echo("Dream skipped: min_dream_gap not met. Use --force to override.")


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
)
def doctor(config_path: Optional[Path]) -> None:
    """Check CRYSTALIUM installation health.

    P0 checks (non-zero exit on failure):
      1. Core imports loadable
      2. Config loads without error
      3. JSON schemas parse
      4. data_dir writable

    Optional checks (warning only):
      5. sentence-transformers importable
      6. apscheduler importable
      7. lancedb importable
      8. kuzu importable
    """
    p0_ok = True

    def _check(label: str, fn):
        nonlocal p0_ok
        try:
            fn()
            click.echo(f"  [OK]   {label}")
        except Exception as exc:
            click.echo(f"  [FAIL] {label}: {exc}", err=True)
            p0_ok = False

    def _optional(label: str, fn):
        try:
            fn()
            click.echo(f"  [OK]   {label} (optional)")
        except Exception as exc:
            click.echo(f"  [WARN] {label} (optional): {exc}")

    click.echo("CRYSTALIUM doctor\n")

    # P0-1: core imports
    def _imports():
        import crystalium  # noqa: F401
        from crystalium.config import Config  # noqa: F401
        from crystalium.enforcement import Enforcement  # noqa: F401
        from crystalium.trust import Tier  # noqa: F401
        from crystalium.schemas import Crystal  # noqa: F401
        from crystalium.ecl import build_for_tool_result  # noqa: F401

    _check("core imports", _imports)

    # P0-2: config loads
    def _config():
        from crystalium.config import Config
        if config_path and Path(config_path).exists():
            Config.from_yaml(Path(config_path))
        else:
            Config.from_env()

    _check("config loads", _config)

    # P0-3: JSON schemas parse
    def _schemas():
        import json
        schema_dir = Path(__file__).parent.parent.parent.parent / "schemas"
        if not schema_dir.exists():
            # Try relative to package root
            schema_dir = Path(__file__).parent.parent.parent.parent.parent / "schemas"
        if schema_dir.exists():
            for schema_file in schema_dir.glob("*.json"):
                json.loads(schema_file.read_text())
        # If no schemas dir found, soft-pass (may be running from src tree)

    _check("JSON schemas parse", _schemas)

    # P0-4: data_dir writable
    def _data_dir():
        from crystalium.config import Config
        if config_path and Path(config_path).exists():
            cfg = Config.from_yaml(Path(config_path))
        else:
            cfg = Config.from_env()
        probe = cfg.data_dir / ".doctor_probe"
        probe.write_text("ok")
        probe.unlink()

    _check("data_dir writable", _data_dir)

    # Optional deps
    _optional("sentence-transformers", lambda: __import__("sentence_transformers"))
    _optional("apscheduler", lambda: __import__("apscheduler"))
    _optional("lancedb", lambda: __import__("lancedb"))
    _optional("kuzu", lambda: __import__("kuzu"))

    # v1.6 memory diagnostics — informational only; never affects the P0 exit
    # code. See MOTIVATING INCIDENT (CHANGELOG v1.6.0): a 9-crystal store
    # answering every recall with 0 records was undiagnosable pre-v1.6.
    click.echo("\nMemory diagnostics (v1.6):")

    def _memory_diagnostics() -> None:
        from crystalium.config import Config
        from crystalium.storage.relational import RelationalStore

        cfg = (
            Config.from_yaml(Path(config_path))
            if (config_path and Path(config_path).exists())
            else Config.from_env()
        )
        relational = RelationalStore(db_path=cfg.sqlite_path)
        stats = relational.diagnostics_summary()
        click.echo(
            f"  crystals: total={stats['total_crystals']} "
            f"active={stats['active']} embedded={stats['embedded']}"
        )
        click.echo(f"  by status: {stats['by_status']}")
        click.echo(f"  by project key: {stats['by_project']}")
        if len(stats["by_project"]) > 1:
            click.echo(
                "  [WARN] multiple distinct project keys present in one store — "
                "scoped recall silently partitions across them (v1.6 normalizes "
                "NEW writes to one canonical key; existing rows are not migrated)."
            )

        # Dense arm (embedding/vector store)
        try:
            from crystalium.storage.vector import VectorStore

            VectorStore(lance_dir=cfg.lance_path)
            click.echo("  dense arm: active")
        except Exception as exc:  # noqa: BLE001 — reporting, not raising
            click.echo(f"  dense arm: inactive (reason: {exc})")

        # Graph arm (kuzu store)
        try:
            from crystalium.storage.graph import GraphStore

            GraphStore(kuzu_dir=cfg.kuzu_path)
            click.echo("  graph arm: active")
        except Exception as exc:  # noqa: BLE001 — reporting, not raising
            click.echo(f"  graph arm: inactive (reason: {exc})")

    try:
        _memory_diagnostics()
    except Exception as exc:  # noqa: BLE001 — doctor must never crash on diagnostics
        click.echo(f"  [WARN] memory diagnostics unavailable: {exc}")

    click.echo()
    if p0_ok:
        click.echo("doctor: all P0 checks passed.")
        sys.exit(0)
    else:
        click.echo("doctor: P0 checks FAILED — see errors above.", err=True)
        sys.exit(1)


# ---------------------------------------------------------------------------
# canary
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--mode", default="both",
    type=click.Choice(["both", "on_only", "off_only"]),
    help="Which A/B arm(s) to run.",
)
@click.option("--no-write", is_flag=True, help="Do not persist a results JSON.")
def canary(mode: str, no_write: bool) -> None:
    """Run the canary suite memory-on/off A/B and print the headline.

    Dispatches to the evals bench (evals.ab_memory_onoff.run_all). The bench is a
    separate top-level package (evals/, not crystalium.evals); see also
    `python -m evals` for the ablation/axes/forget subcommands.
    """
    try:
        from evals.ab_memory_onoff import run_all
    except ImportError as exc:  # pragma: no cover - import-environment guard
        raise click.ClickException(
            f"evals package not importable ({exc}). Ensure PYTHONPATH includes the "
            "repo root (the container sets PYTHONPATH=/app/src:/app)."
        ) from exc

    result = run_all(mode=mode, write_results=not no_write)
    click.echo(json.dumps(result.get("headline", {}), indent=2, default=str))


# ---------------------------------------------------------------------------
# promote
# ---------------------------------------------------------------------------


@cli.group()
def promote() -> None:
    """Manage the pending promotion queue (G5 human-confirm path)."""


@promote.command("list")
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
)
@click.option("--layer", default=None, help="Filter by target layer.")
def promote_list(config_path: Optional[Path], layer: Optional[str]) -> None:
    """List pending promotions awaiting human review."""
    from crystalium.config import Config

    if config_path and Path(str(config_path)).exists():
        config = Config.from_yaml(Path(config_path))
    else:
        config = Config.from_env()

    relational = RelationalStore(db_path=config.sqlite_path)

    try:
        # Try with layer_filter kwarg first (v0.2+ RelationalStore extension)
        try:
            rows = relational.list_pending_promotions(layer_filter=layer)
        except TypeError:
            # RelationalStore.list_pending_promotions doesn't accept layer_filter yet;
            # fetch all and filter client-side
            all_rows = relational.list_pending_promotions()
            rows = [r for r in all_rows if layer is None or r.get("target_layer") == layer]
    except AttributeError:
        # Fallback if list_pending_promotions not yet on RelationalStore
        rows = []

    if not rows:
        click.echo("No pending promotions.")
        return

    click.echo(f"{'promotion_id':<38}  {'crystal_id':<38}  {'layer':<12}  {'proposed_at'}")
    click.echo("-" * 110)
    for row in rows:
        pid = row.get("promotion_id", "?")
        cid = row.get("crystal_id", "?")
        tgt = row.get("target_layer", "?")
        pat = row.get("proposed_at", "?")
        click.echo(f"{pid:<38}  {cid:<38}  {tgt:<12}  {pat}")


@promote.command("review")
@click.argument("promotion_id")
@click.option("--accept", "action", flag_value="accept", default=True)
@click.option("--reject", "action", flag_value="reject")
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=False, path_type=Path),
    default=None,
)
def promote_review(
    promotion_id: str,
    action: str,
    config_path: Optional[Path],
) -> None:
    """Accept or reject a pending promotion.

    PROMOTION_ID  UUID of the pending promotion to review.
    """
    from crystalium.config import Config

    if config_path and Path(str(config_path)).exists():
        config = Config.from_yaml(Path(config_path))
    else:
        config = Config.from_env()

    relational = RelationalStore(db_path=config.sqlite_path)
    enforcement = Enforcement(config)
    gate = PromotionGate(config, relational, enforcement)

    gate.process_pending(promotion_id, action)  # type: ignore[arg-type]
    click.echo(f"Promotion {promotion_id}: {action}ed.")


# ---------------------------------------------------------------------------
# quarantine — operator triage over validation_state='quarantined' (W6)
# ---------------------------------------------------------------------------


@cli.group()
def quarantine() -> None:
    """Operator triage queue for quarantined crystals (W6; T0-gated, audited)."""


@quarantine.command("list")
@click.option("--config", "config_path", type=click.Path(exists=False, path_type=Path), default=None)
@click.option("--layer", default=None, help="Filter by layer (default: all).")
def quarantine_list(config_path: Optional[Path], layer: Optional[str]) -> None:
    """List crystals awaiting quarantine triage (validation_state='quarantined')."""
    from crystalium.config import Config

    config = Config.from_yaml(config_path) if (config_path and config_path.exists()) else Config.from_env()
    relational = RelationalStore(db_path=config.sqlite_path)

    rows = relational.list_by_validation_state("quarantined", layer_filter=layer)
    if not rows:
        click.echo("No quarantined crystals.")
        return
    click.echo(f"{'crystal_id':<38}  {'layer':<10}  {'tier':<5}  {'summary'}")
    click.echo("-" * 100)
    for r in rows:
        click.echo(f"{r.get('id','?'):<38}  {r.get('layer','?'):<10}  "
                   f"{r.get('trust_tier','?'):<5}  {(r.get('summary') or '')[:48]}")


@quarantine.command("review")
@click.argument("crystal_id")
@click.option("--accept", "action", flag_value="accept", default=True,
              help="Clear quarantine (validation_state -> unverified).")
@click.option("--reject", "action", flag_value="reject",
              help="Soft-deprecate the crystal (status -> deprecated; not a hard-delete).")
@click.option("--reason", required=True, help="Audited reason for the decision.")
@click.option("--config", "config_path", type=click.Path(exists=False, path_type=Path), default=None)
@click.option("--yes", is_flag=True, default=False, help="Skip the interactive confirmation.")
def quarantine_review(
    crystal_id: str, action: str, reason: str, config_path: Optional[Path], yes: bool
) -> None:
    """Accept or reject a quarantined crystal (T0 operator, audited reason).

    CRYSTAL_ID  id of the quarantined crystal to triage.

    accept -> validation_state quarantined→unverified (crystal stays, active).
    reject -> status→deprecated (soft-delete; the row survives; P0-5 preserved).
    Both append a quarantine_audit row. Routes through the T0-only `review` op.
    """
    import datetime as _dt

    from crystalium.config import Config
    from crystalium.enforcement import Enforcement
    from crystalium.trust import Tier

    config = Config.from_yaml(config_path) if (config_path and config_path.exists()) else Config.from_env()
    relational = RelationalStore(db_path=config.sqlite_path)
    enforcement = Enforcement(config)

    crystal = relational.get_crystal(crystal_id)
    if crystal is None:
        raise click.ClickException(f"Crystal not found: {crystal_id!r}")
    if crystal.get("validation_state") != "quarantined":
        raise click.ClickException(
            f"Crystal {crystal_id!r} is not quarantined "
            f"(validation_state={crystal.get('validation_state')!r}); nothing to triage."
        )
    layer = crystal.get("layer", "episodic")

    # Operator gate THROUGH the chokepoint: review op is T0-only.
    try:
        enforcement.assert_tier_allowed("crystalium.review", layer, Tier.T0, "review")
    except Exception as exc:
        raise click.ClickException(f"review denied by enforcement: {exc}") from exc

    verb = "accept (clear quarantine)" if action == "accept" else "reject (deprecate)"
    if not yes:
        click.confirm(f"{verb} crystal {crystal_id!r} ({layer})?", abort=True)

    now = _dt.datetime.now(_dt.timezone.utc)
    if action == "accept":
        relational.set_validation_state(crystal_id, "unverified")
    else:
        relational.set_status(crystal_id, "deprecated")
    relational.record_quarantine_review(
        crystal_id, action, reason, actor_tier=str(Tier.T0), now=now
    )
    click.echo(f"Quarantine {action}ed: {crystal_id} (audited; reason={reason!r}).")


# ---------------------------------------------------------------------------
# Entry-point
# ---------------------------------------------------------------------------


def main() -> None:
    """CLI entry-point called by pyproject.toml [scripts] crystalium = ..."""
    cli()


if __name__ == "__main__":
    main()
