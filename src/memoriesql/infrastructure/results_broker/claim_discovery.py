"""Resolve an enrolled complete Rust event privately, then deliver canonical statement rows."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

from psycopg import Connection, Error
from psycopg.types.json import Jsonb

from memoriesql.application.engine_intake import (
    EngineClaimSourcePin,
    ResolveEngineClaimSource,
)
from memoriesql.application.investigation_contracts import (
    ResultAccess,
    SourceEvidence,
)
from memoriesql.application.relation_lifecycle import (
    CLAIM_CANDIDATES_MAX_BYTES,
    DiscoverClaimStatements,
    DiscoveredClaimStatement,
    DiscoveredClaimStatements,
    ReadClaimCandidates,
)
from memoriesql.application.semantic_task_contracts import canonical_json_bytes
from memoriesql.infrastructure.postgres.engine_intake import PostgresEngineIntake
from memoriesql.infrastructure.postgres.relation_projection import (
    relation_projection_frame,
)
from memoriesql.infrastructure.results_broker.wire import CLAIM_READ_UNAVAILABLE
from memoriesql.query_client import query_request

# One additional row distinguishes a complete answer from the output bound.
_STATEMENTS = """SELECT s.statement_id, s.bead_version_id, s.text,
       ss.evidence_ref, ss.source_unit_id, ss.content_sha256
FROM memory_v1.statement_sources ss
JOIN memory_v1.statements s ON s.statement_id = ss.statement_id
WHERE ss.source_unit_id = $1 AND ss.content_sha256 = $2
ORDER BY s.statement_id
LIMIT 17"""


def _delivered_statements(
    data: bytes, request: DiscoverClaimStatements, binding: EngineClaimSourcePin
) -> tuple[ResultAccess, DiscoveredClaimStatements]:
    reply = json.loads(data)
    if (
        reply.get("outcome") != "available"
        or reply.get("run_ref") != request.run_ref
        or reply.get("step_key") != request.step_key
        or not reply.get("access_receipt_ref")
        or not reply.get("receipt_ref")
    ):
        raise ValueError("discovery unavailable")
    metadata, page = reply["result"], reply["page"]
    rows = page["rows"]
    if (
        metadata["originating_run_ref"] != request.run_ref
        or metadata["coverage"]["query_result"] != "complete"
        or page["has_more"] is not False
        or page["next_cursor"] is not None
        or not isinstance(rows, list)
        or len(rows) > 16
        or metadata["total_rows"] != str(len(rows))
        or len(reply["access_bases"]) != 1
        or reply["access_bases"][0]["context"] != {"kind": "standalone"}
    ):
        raise ValueError("incomplete statement page")
    origin = ResultAccess.model_validate(
        {
            "result": {
                "result_id": metadata["result_id"],
                "content_digest": metadata["content_digest"],
            },
            "access": reply["access_bases"][0]["context"],
        }
    )
    statements = []
    for row in rows:
        statement, version, text, evidence, unit, digest = row["values"]
        source = SourceEvidence(
            kind="source", ref=evidence, unit_ref=unit, content_sha256=digest
        )
        if (
            unit != binding.source_unit_id
            or digest != binding.content_sha256
            or source.model_dump(mode="json") not in row["evidence_refs"]
            or {"kind": "statement", "ref": statement, "version_ref": version}
            not in row["evidence_refs"]
        ):
            raise ValueError("statement evidence unavailable")
        anchor = ReadClaimCandidates(
            contract_version=1,
            run_ref=request.run_ref,
            source_object_id=request.source_object_id,
            origin=origin,
            statement_id=statement,
            source=source,
        )
        statements.append(DiscoveredClaimStatement(text=text, anchor=anchor))
    return origin, DiscoveredClaimStatements(
        contract_version=1,
        outcome="available",
        request_sha256=request.request_sha256(),
        statements=tuple(statements),
    )


def discover_claim_statements(
    body: bytes,
    handle: Callable[[bytes], bytes],
    connect: Callable[[], Connection[Any]],
    *,
    credential_sha256: str,
    workspace_id: UUID,
) -> bytes:
    """The host witness has already been authenticated. The paired credential owns all Core work."""
    try:
        request = DiscoverClaimStatements.model_validate_json(body)
        selection = ResolveEngineClaimSource.model_validate(
            request.model_dump(exclude={"step_key"})
        )
        with connect() as connection:
            intake = PostgresEngineIntake(
                connection,
                credential_sha256=credential_sha256,
                workspace_id=workspace_id,
            )
            binding = intake.resolve_claim_source(selection)
        if binding is None:
            return CLAIM_READ_UNAVAILABLE
        query = query_request(
            {
                "run_ref": request.run_ref,
                "default_known_at": binding.default_known_at,
            },
            sql=_STATEMENTS,
            parameters=[
                {
                    "position": 1,
                    "type": "source_unit_ref",
                    "value": binding.source_unit_id,
                },
                {"position": 2, "type": "text", "value": binding.content_sha256},
            ],
            known_at=None,
            view="historical",
            intent="discover",
            page_size=17,
            step_key=lambda: UUID(request.step_key),
        )
        # The executor accounts, commits and discloses this exact step under its own pairing.
        # A lost response is retried by its caller with the original step key.
        origin, result = _delivered_statements(handle(query), request, binding)
        encoded = canonical_json_bytes(result.model_dump(mode="json"))
        if len(encoded) > CLAIM_CANDIDATES_MAX_BYTES:
            return CLAIM_READ_UNAVAILABLE
        with connect() as connection:
            # Cached deliveries and zero-row replies require the same current acceptance.
            # Recheck the complete artifact and its enrollment in the same fenced snapshot.
            with relation_projection_frame(
                connection,
                credential_sha256=credential_sha256,
                workspace_id=workspace_id,
                query_access=True,
            ) as frame:
                delivered = origin.result.model_dump(mode="json") | {
                    "step_key": request.step_key
                }
                checked = frame.execute(
                    "SELECT memoriesql.resolve_enrolled_engine_claim_source_v1(%s,%s)",
                    (Jsonb(selection.model_dump(mode="json")), Jsonb(delivered)),
                ).fetchone()
                if checked is None or checked[0] != binding.model_dump(mode="json"):
                    return CLAIM_READ_UNAVAILABLE
            return encoded
    except (
        Error,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RuntimeError,
    ):
        return CLAIM_READ_UNAVAILABLE
