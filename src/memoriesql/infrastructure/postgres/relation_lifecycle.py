"""Short authorized transactions for claim/relation lifecycle, vocabulary and reads."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg import Connection, Error
from psycopg.errors import (
    InsufficientPrivilege,
    InvalidAuthorizationSpecification,
    LockNotAvailable,
    NoDataFound,
    QueryCanceled,
)
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from memoriesql.application.relation_lifecycle import (
    CLAIM_CANDIDATES_MAX_BYTES,
    AvailableClaimCandidates,
    BeadRelationsInspection,
    ClaimCandidatesUnavailable,
    ClaimEventReceipt,
    DecideRelationType,
    InspectBeadRelations,
    OwnerClaimHistory,
    ProposeRelationType,
    ReadClaimCandidates,
    RecordClaimEvent,
    RecordRelationEvent,
    RelationEventReceipt,
    RelationTypeDecisionReceipt,
    RelationTypeProposalReceipt,
)
from memoriesql.application.semantic_task_contracts import canonical_json_bytes
from memoriesql.infrastructure.postgres.authorization import PostgresAuthorizationPort
from memoriesql.infrastructure.postgres.relation_projection import (
    read_relation_projection,
)
from memoriesql.infrastructure.postgres.transient_retry import run_owned

INSPECTION_RESPONSE_BYTES = 262144
COMMAND_RESPONSE_BYTES = 16384


class PostgresRelationLifecycle:
    """Every call is one fresh application-role transaction under the caller's context."""

    def __init__(
        self, connection: Connection[Any], *, credential_sha256: str, workspace_id: UUID
    ) -> None:
        self._connection = connection
        self._credential = credential_sha256
        self._workspace = workspace_id

    def record_claim_event(self, command: RecordClaimEvent) -> ClaimEventReceipt:
        return self._command(
            "SELECT memoriesql.record_claim_event_v1(%s)", command, ClaimEventReceipt
        )

    def record_owner_claim_event(self, command: RecordClaimEvent) -> ClaimEventReceipt:
        """Commit only after rechecking both full claim histories in the write."""
        return self._command(
            "SELECT memoriesql.record_owner_claim_event_v1(%s)",
            command,
            ClaimEventReceipt,
        )

    def record_relation_event(
        self, command: RecordRelationEvent
    ) -> RelationEventReceipt:
        return self._command(
            "SELECT memoriesql.record_relation_event_v1(%s)",
            command,
            RelationEventReceipt,
        )

    def propose_relation_type(
        self, command: ProposeRelationType
    ) -> RelationTypeProposalReceipt:
        return self._command(
            "SELECT memoriesql.propose_relation_type_v1(%s)",
            command,
            RelationTypeProposalReceipt,
        )

    def decide_relation_type(
        self, command: DecideRelationType
    ) -> RelationTypeDecisionReceipt:
        return self._command(
            "SELECT memoriesql.decide_relation_type_v1(%s)",
            command,
            RelationTypeDecisionReceipt,
        )

    def read_claim_candidates(
        self, request: ReadClaimCandidates
    ) -> AvailableClaimCandidates | ClaimCandidatesUnavailable:
        """Read through the paired principal's own result in a protected snapshot."""
        unavailable = ClaimCandidatesUnavailable(
            contract_version=1, outcome="unavailable"
        )
        try:
            command = ReadClaimCandidates.model_validate(
                request.model_dump(mode="json")
            )
            payload = read_relation_projection(
                self._connection,
                credential_sha256=self._credential,
                workspace_id=self._workspace,
                query="SELECT memoriesql.read_claim_candidates_v1(%s)",
                payload=command.model_dump(mode="json"),
            )
            if len(canonical_json_bytes(payload)) > CLAIM_CANDIDATES_MAX_BYTES:
                return unavailable
            result = AvailableClaimCandidates.model_validate(payload)
            return result if result.matches_source(command) else unavailable
        except (PermissionError, Error, ValueError):
            return unavailable

    def inspect_owner_claims(self, request: InspectBeadRelations) -> OwnerClaimHistory:
        """Always use the fenced owner-only read for display and review."""
        try:
            payload = read_relation_projection(
                self._connection,
                credential_sha256=self._credential,
                workspace_id=self._workspace,
                query="SELECT memoriesql.inspect_owner_claims_v1(%s)",
                payload=request.model_dump(mode="json"),
            )
            if len(canonical_json_bytes(payload)) > INSPECTION_RESPONSE_BYTES:
                return OwnerClaimHistory(outcome="budget_exhausted")
            history = OwnerClaimHistory.model_validate(payload)
            if history.outcome == "available" and (
                history.bead_id != request.bead_id
                or (
                    request.known_at is not None
                    and history.known_at != request.known_at
                )
            ):
                raise ValueError("owner history mismatch")
            return history
        except (
            PermissionError,
            InsufficientPrivilege,
            InvalidAuthorizationSpecification,
            NoDataFound,
        ):
            return OwnerClaimHistory(outcome="unavailable")
        except (QueryCanceled, LockNotAvailable):
            return OwnerClaimHistory(outcome="budget_exhausted")

    def inspect_relations(
        self, request: InspectBeadRelations, *, owner_only: bool = False
    ) -> BeadRelationsInspection:
        query = "SELECT memoriesql.inspect_bead_relations_v1(%s)"
        if owner_only:
            # Check the caller in the very same fenced snapshot as the read.
            # A service with raw access still cannot act as the human owner.
            query += (
                " FROM memoriesql.current_authorization_context() AS actor"
                " WHERE actor.principal_kind = 'human'"
                " AND memoriesql.current_context_has_capability('source.raw.read')"
                " AND memoriesql.current_context_has_capability('memory.maintain')"
            )
        try:
            return self._transaction(
                query,
                request,
                BeadRelationsInspection,
                bound=INSPECTION_RESPONSE_BYTES,
                statement_timeout_ms=2500,
            )
        except (
            PermissionError,
            InsufficientPrivilege,
            InvalidAuthorizationSpecification,
            NoDataFound,
        ):
            return BeadRelationsInspection(outcome="unavailable")
        except (QueryCanceled, LockNotAvailable):
            return BeadRelationsInspection(outcome="budget_exhausted")

    def _command[ResultT: BaseModel](
        self, query: str, command: BaseModel, result_type: type[ResultT]
    ) -> ResultT:
        return self._transaction(
            query,
            command,
            result_type,
            bound=COMMAND_RESPONSE_BYTES,
            statement_timeout_ms=2000,
        )

    def _transaction[ResultT: BaseModel](
        self,
        query: str,
        request: BaseModel,
        result_type: type[ResultT],
        *,
        bound: int,
        statement_timeout_ms: int,
    ) -> ResultT:
        payload = type(request).model_validate(request.model_dump(mode="json"))
        if self._connection.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("relation lifecycle requires transaction ownership")
        if "inspect_bead_relations" in query:
            projected = read_relation_projection(
                self._connection,
                credential_sha256=self._credential,
                workspace_id=self._workspace,
                query=query,
                payload=payload.model_dump(mode="json"),
            )
            if len(canonical_json_bytes(projected)) > bound:
                raise ValueError("relation inspection response exceeds bound")
            return result_type.model_validate(projected)

        def attempt() -> ResultT:
            with self._connection.transaction():
                self._connection.execute(
                    "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
                )
                self._connection.execute(
                    f"SET LOCAL statement_timeout='{int(statement_timeout_ms)}ms'"
                )
                self._connection.execute("SET LOCAL lock_timeout='500ms'")
                self._connection.execute("SET LOCAL ROLE memoriesql_application")
                PostgresAuthorizationPort(self._connection).begin_context(
                    credential_sha256=self._credential,
                    requested_workspace_id=self._workspace,
                )
                row = self._connection.execute(
                    query, (Jsonb(payload.model_dump(mode="json")),)
                ).fetchone()
                if row is None or row[0] is None:
                    raise PermissionError("relation lifecycle unavailable")
                if len(canonical_json_bytes(row[0])) > bound:
                    raise ValueError("relation lifecycle response exceeds bound")
                result = result_type.model_validate(row[0])
            return result

        return run_owned(attempt)
