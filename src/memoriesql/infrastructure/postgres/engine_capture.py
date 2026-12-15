"""Deliver a complete, enrolled Core Memory event to the canonical worker.

The trusted connector supplies bytes freshly read under its Rust enrollment.
A claim, a model permission and a source grant are never inferred from them.
Each phase commits through its original SQL contract, with deterministic keys
so a crash between commits can be reconciled by replaying the same event.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid5

from psycopg import Connection
from psycopg.pq import TransactionStatus

from memoriesql.application.authored_relations import (
    ActivateRelatedAuthorship,
    RelatedActivationReceipt,
    RelationTypePin,
)
from memoriesql.application.canonical_transactions import SourceType
from memoriesql.application.capture.contracts import (
    CaptureSurface,
    KernelCaptureBinding,
)
from memoriesql.application.capture.host_protocol import FileIdentity
from memoriesql.application.capture.source_range import (
    SourceRangePolicyReferences,
    build_capture_source_range_command,
)
from memoriesql.application.engine_intake import (
    BindEngineEventEvidence,
    EngineChunkSpan,
)
from memoriesql.application.evidence_packages import (
    PACKAGE_MAX_PARTS,
    PACKAGE_MAX_UTF8_BYTES,
    PART_MAX_UTF8_BYTES,
    AppendEvidencePart,
    CreateEvidencePackage,
    EvidencePart,
    InspectEvidencePackage,
    NativeFacts,
    PackageDeclaration,
    RawEvidenceSlice,
    SealEvidencePackage,
    SourceQualification,
    digest,
    inventory_digest,
)
from memoriesql.application.logical_unit_materialization import (
    LogicalEventDeclaration,
    LogicalUnitMaterializationReceipt,
    MaterializeLogicalUnit,
)
from memoriesql.application.semantic_task_contracts import canonical_sha256
from memoriesql.application.stored_bead_inspection import InspectStoredBead, StoredBead
from memoriesql.infrastructure.postgres.authorization import PostgresAuthorizationPort
from memoriesql.infrastructure.postgres.complete_input_execution import (
    PostgresCompleteInput,
)
from memoriesql.infrastructure.postgres.engine_intake import PostgresEngineIntake
from memoriesql.infrastructure.postgres.evidence_packages import (
    PostgresEvidencePackages,
)
from memoriesql.infrastructure.postgres.logical_unit_materialization import (
    PostgresLogicalUnitMaterialization,
)
from memoriesql.infrastructure.postgres.source_range import (
    PostgresAuthorizedSourceRangeSession,
)
from memoriesql.infrastructure.postgres.stored_bead_inspection import (
    PostgresStoredBeadInspection,
)
from memoriesql.infrastructure.postgres.transient_retry import run_owned

QUALIFICATION = "core-memory.complete-text-event.v2"
NORMALIZATION = "core-memory.normalized-utf8.v2"


def _checked_bytes(
    text: str, event_sha256: str, chunks: tuple[EngineChunkSpan, ...]
) -> bytes:
    if (
        not isinstance(text, str)
        or not text
        or "\x00" in text
        or len(text) > PACKAGE_MAX_UTF8_BYTES
    ):
        raise ValueError("invalid normalized engine text")
    raw = text.encode()
    if (
        len(raw) > PACKAGE_MAX_UTF8_BYTES
        or digest(raw) != event_sha256
        or not 1 <= len(chunks) <= 256
    ):
        raise ValueError("engine event integrity mismatch")
    byte_pos = char_pos = 0
    seen: set[UUID] = set()
    for span in chunks:
        if type(span) is not EngineChunkSpan:
            raise ValueError("invalid engine span")
        span = EngineChunkSpan.model_validate(span.model_dump(mode="json"))
        if (
            span.chunk_id in seen
            or span.byte_start != byte_pos
            or span.char_start != char_pos
            or not byte_pos < span.byte_end <= len(raw)
            or not char_pos < span.char_end <= len(text)
        ):
            raise ValueError("invalid engine chunk partition")
        part = raw[byte_pos : span.byte_end]
        if (
            digest(part) != span.chunk_sha256
            or text[char_pos : span.char_end].encode() != part
        ):
            raise ValueError("invalid engine chunk integrity")
        seen.add(span.chunk_id)
        byte_pos, char_pos = span.byte_end, span.char_end
    if (byte_pos, char_pos) != (len(raw), len(text)):
        raise ValueError("partial engine event")
    return raw


def _pages(raw: bytes) -> tuple[tuple[int, bytes], ...]:
    """Physical package pages never invent new observations or engine chunks."""
    pages: list[tuple[int, bytes]] = []
    start = 0
    while start < len(raw):
        end = min(start + PART_MAX_UTF8_BYTES, len(raw))
        while end < len(raw) and raw[end] & 0xC0 == 0x80:
            end -= 1
        pages.append((start, raw[start:end]))
        start = end
    if len(pages) > PACKAGE_MAX_PARTS:
        raise ValueError("normalized event exceeds evidence inventory")
    return tuple(pages)


class PostgresEngineCapture:
    def __init__(
        self,
        connection: Connection[Any],
        *,
        credential_sha256: str,
        binding: KernelCaptureBinding,
        producer_policy_id: UUID,
        engine_scope: str,
        engine_workspace: str,
    ) -> None:
        if not (
            engine_scope.strip()
            and engine_workspace.strip()
            and len(engine_workspace) <= 128
            and len(engine_scope) <= 4096
            and "\x00" not in engine_scope + engine_workspace
        ):
            raise ValueError("invalid engine enrollment")
        self._db = connection
        self._credential = credential_sha256
        self._binding = KernelCaptureBinding.model_validate(
            binding.model_dump(mode="json")
        )
        self._policy = producer_policy_id
        self._scope = engine_scope
        self._workspace = engine_workspace

    def _check_source(self) -> None:
        """A legitimate grant for another source does not qualify this enrollment."""
        b = self._binding
        if self._db.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("engine capture requires transaction ownership")

        # This is only the read-only enrollment check. Retrying it never
        # replays submission, worker activation or an uncertain commit.
        def attempt() -> None:
            with self._db.transaction():
                self._db.execute("SET LOCAL statement_timeout = '2500ms'")
                self._db.execute("SET LOCAL lock_timeout = '500ms'")
                self._db.execute("SET LOCAL ROLE memoriesql_application")
                PostgresAuthorizationPort(self._db).begin_context(
                    credential_sha256=self._credential,
                    requested_workspace_id=b.workspace_id,
                )
                row = self._db.execute(
                    """
                    SELECT 1 FROM memoriesql.source_objects s
                    WHERE s.tenant_id=%s AND s.workspace_id=%s AND s.access_scope_id=%s
                      AND s.source_object_id=%s AND s.schema_version=%s
                      AND s.source_system='core-memory' AND s.object_kind='engine_scope'
                      AND s.installation_key='' AND s.external_object_id=%s
                      AND memoriesql.current_context_source_authorized(
                        s.access_scope_id,s.source_object_id,'engine.records.deliver','write')
                      AND memoriesql.current_context_source_authorized(
                        s.access_scope_id,s.source_object_id,'source.read','read')
                    """,
                    (
                        b.tenant_id,
                        b.workspace_id,
                        b.access_scope_id,
                        b.source_object_id,
                        b.expected_source_object_schema_version,
                        self._scope,
                    ),
                ).fetchone()
                if row is None:
                    raise PermissionError("engine source unavailable")

        run_owned(attempt)

    def submit(
        self,
        *,
        event_id: UUID,
        text: str,
        event_sha256: str,
        chunks: tuple[EngineChunkSpan, ...],
        occurred_at: datetime | None = None,
    ) -> LogicalUnitMaterializationReceipt:
        """Seal one observation and enqueue the policy-paused task. No model call."""
        if type(event_id) is not UUID or type(chunks) is not tuple:
            raise ValueError("invalid engine event")
        if occurred_at is not None:
            if occurred_at.utcoffset() is None:
                raise ValueError("an event time requires a timezone")
            occurred_at = occurred_at.astimezone(UTC)
        raw = _checked_bytes(text, event_sha256, chunks)
        pages = _pages(raw)
        b = self._binding
        native_id = f"core-memory.v2:{self._workspace}:{event_id}"
        native = NativeFacts(native_id=native_id, occurred_at=occurred_at)
        key = digest(native_id.encode())
        prefix = f"engine.capture.{b.source_object_id.hex}.{key}"
        span_hash = canonical_sha256([s.model_dump(mode="json") for s in chunks])
        # A virtual origin addresses the immutable engine event. The complete
        # native identity, not an OS inode or the text digest, keys the revision.
        identity = FileIdentity(platform="engine", device=0, inode=int(key[:15], 16))
        self._check_source()
        ranges = PostgresAuthorizedSourceRangeSession(
            self._db, credential_sha256=self._credential, workspace_id=b.workspace_id
        )
        parts = []
        for ordinal, (offset, payload) in enumerate(pages):
            cmd = build_capture_source_range_command(
                payload=payload,
                binding=b,
                capability_id="engine.capture",
                connector_id="engine.text",
                observed_connector_version="2",
                capture_surface=CaptureSurface.IMPORT,
                source_revision_key=native_id,
                file_identity=identity,
                observed_source_format_version="core_memory.record.v2",
                byte_start=offset,
                checkpoint_key=f"engine.{key}",
                expected_checkpoint_sequence=ordinal,
                policies=SourceRangePolicyReferences(
                    capture_policy_id="engine.capture",
                    retention_policy_ref="engine.source",
                ),
            )
            receipt = ranges.capture(cmd, recorded_at=datetime.now(UTC))
            parts.append(
                EvidencePart(
                    part_id=uuid5(b.source_object_id, f"{key}:{span_hash}:{ordinal}"),
                    ordinal=ordinal,
                    component_key="engine.message",
                    component_offset=offset,
                    kind="message",
                    native=native,
                    derivation="producer_normalized",
                    lineage=(
                        RawEvidenceSlice(
                            source_range_receipt_id=receipt.source_range_receipt_id,
                            byte_start=offset,
                            byte_end_exclusive=offset + len(payload),
                            source_bytes_sha256=digest(payload),
                        ),
                    ),
                    content=payload.decode(),
                    content_sha256=digest(payload),
                )
            )
        inventory = inventory_digest(tuple(parts))
        declaration = PackageDeclaration(
            source_object_id=b.source_object_id,
            source_revision_key=native_id,
            occurrence_key=key,
            occurrence_identity_basis="native",
            normalization_policy_version=NORMALIZATION,
            native=native,
            qualification=SourceQualification(
                qualification_ref=QUALIFICATION,
                boundary="qualified_native_unit",
                boundary_basis="Complete normalized engine event with ordered chunk coverage",
                physical_records="complete",
                topology="unknown",
                normalized_input="complete",
                source_completeness="producer_attested",
            ),
            expected_parts=len(parts),
            expected_characters=len(text),
            expected_utf8_bytes=len(raw),
            expected_inventory_sha256=inventory,
        )
        packages = PostgresEvidencePackages(
            self._db, credential_sha256=self._credential, workspace_id=b.workspace_id
        )
        self._check_source()
        created = packages.write(
            CreateEvidencePackage(
                idempotency_key=prefix + ".create", declaration=declaration
            )
        )
        for part in parts:
            packages.write(
                AppendEvidencePart(
                    idempotency_key=f"{prefix}.append.{part.ordinal}",
                    package_id=created.package_id,
                    part=part,
                )
            )
        packages.write(
            SealEvidencePackage(
                idempotency_key=prefix + ".seal", package_id=created.package_id
            )
        )
        self._check_source()
        return PostgresLogicalUnitMaterialization(
            self._db, credential_sha256=self._credential, workspace_id=b.workspace_id
        ).materialize(
            MaterializeLogicalUnit(
                idempotency_key=prefix + ".materialize",
                package_id=created.package_id,
                expected_inventory_sha256=inventory,
                producer_policy_id=self._policy,
                expected_source_object_schema_version=b.expected_source_object_schema_version,
                event=LogicalEventDeclaration(
                    event_key=key,
                    identity_basis="native",
                    source_type=SourceType.TRANSCRIPT,
                    native=native,
                    expected_units=1,
                ),
            )
        )

    def _stored(self, bead_id: UUID, source_unit_id: UUID, task_id: UUID) -> StoredBead:
        """Prevent substituting another authorized task from the same workspace."""
        result = PostgresStoredBeadInspection(
            self._db,
            credential_sha256=self._credential,
            workspace_id=self._binding.workspace_id,
        ).inspect(InspectStoredBead(bead_id=bead_id))
        bead = result.bead
        if (
            bead is None
            or bead.bead_id != bead_id
            or bead.source_object_id != self._binding.source_object_id
            or bead.source_unit_id != source_unit_id
            or bead.binding_task_id != task_id
            or bead.package is None
        ):
            raise PermissionError("engine evidence unavailable")
        return bead

    def _inspection(self, receipt: LogicalUnitMaterializationReceipt) -> StoredBead:
        bead = self._stored(receipt.bead_id, receipt.source_unit_id, receipt.task_id)
        if bead.event_id != receipt.event_id or bead.package != receipt.bound_package:
            raise PermissionError("engine evidence unavailable")
        return bead

    def activate_pending(
        self,
        *,
        engine_event_id: UUID,
        bead_id: UUID,
        source_unit_id: UUID,
        task_id: UUID,
        dispatch_policy_id: UUID,
        vocabulary: tuple[RelationTypePin, ...],
        candidates: tuple[UUID, ...] = (),
    ) -> RelatedActivationReceipt:
        """Approve a pending Desktop receipt without a second producer submission.

        Only use the IDs on the protected handoff. The task, scope, native event
        and exact evidence must still agree. M0018 checks the original producer
        policy and the selected dispatch policy again under the attestor.
        """
        self.inspect_pending(
            engine_event_id=engine_event_id,
            bead_id=bead_id,
            source_unit_id=source_unit_id,
            task_id=task_id,
        )
        return self._schedule(task_id, dispatch_policy_id, vocabulary, candidates)

    def inspect_pending(
        self,
        *,
        engine_event_id: UUID,
        bead_id: UUID,
        source_unit_id: UUID,
        task_id: UUID,
    ) -> StoredBead:
        """Validate all four durable identifiers before reporting a terminal state."""
        if any(
            type(i) is not UUID
            for i in (engine_event_id, bead_id, source_unit_id, task_id)
        ):
            raise ValueError("invalid engine receipt")
        self._check_source()
        bead = self._stored(bead_id, source_unit_id, task_id)
        self._verify_package(bead, engine_event_id)
        return bead

    def activate(
        self,
        bound: LogicalUnitMaterializationReceipt,
        *,
        dispatch_policy_id: UUID,
        vocabulary: tuple[RelationTypePin, ...],
        candidates: tuple[UUID, ...] = (),
    ) -> RelatedActivationReceipt:
        """Schedule only under the attestor's existing approved dispatch policy.

        The attestor credential may differ from the producer's. SQL resolves both
        the binding and the current authority, even for repeated activation.
        """
        self._check_source()
        bead = self._inspection(bound)
        self._verify_package(bead, None)
        return self._schedule(bound.task_id, dispatch_policy_id, vocabulary, candidates)

    def _verify_package(self, bead: StoredBead, engine_event_id: UUID | None) -> None:
        pin = bead.package
        if pin is None:
            raise PermissionError("engine evidence unavailable")
        package = PostgresEvidencePackages(
            self._db,
            credential_sha256=self._credential,
            workspace_id=self._binding.workspace_id,
        ).inspect(InspectEvidencePackage(package_id=pin.package_id))
        doc = package.declaration
        native = doc.native.native_id
        if (
            not package.sealed
            or package.inventory_sha256 != pin.inventory_sha256
            or doc.source_object_id != self._binding.source_object_id
            or doc.normalization_policy_version != NORMALIZATION
            or doc.qualification.qualification_ref != QUALIFICATION
            or not native
            or doc.source_revision_key != native
            or doc.occurrence_identity_basis != "native"
            or doc.occurrence_key != digest(native.encode())
            or native
            != f"core-memory.v2:{self._workspace}:{engine_event_id or UUID(native.rsplit(':', 1)[-1])}"
        ):
            raise PermissionError("engine evidence unavailable")

    def _schedule(
        self,
        task_id: UUID,
        dispatch_policy_id: UUID,
        vocabulary: tuple[RelationTypePin, ...],
        candidates: tuple[UUID, ...],
    ) -> RelatedActivationReceipt:
        return PostgresCompleteInput(
            self._db,
            credential_sha256=self._credential,
            workspace_id=self._binding.workspace_id,
        ).activate_related(
            ActivateRelatedAuthorship(
                idempotency_key=f"engine.author.{task_id.hex}",
                binding_task_id=task_id,
                dispatch_policy_id=dispatch_policy_id,
                relation_candidates=candidates,
                relation_vocabulary=vocabulary,
            )
        )

    def bind_accepted(
        self,
        *,
        event_id: UUID,
        text: str,
        event_sha256: str,
        chunks: tuple[EngineChunkSpan, ...],
        occurred_at: datetime | None = None,
        expected_bead_id: UUID | None = None,
        expected_source_unit_id: UUID | None = None,
        expected_task_id: UUID | None = None,
    ) -> Literal[
        "bound", "already_bound", "pending", "failed", "no_supported_statement"
    ]:
        """Resolve a worker result without trusting a supplied statement ID.

        Re-present the immutable input to recover the original task after a
        restart. Only an accepted statement with actual unit evidence can bind.
        """
        expected = (expected_bead_id, expected_source_unit_id, expected_task_id)
        if expected != (None, None, None):
            if (
                expected_bead_id is None
                or expected_source_unit_id is None
                or expected_task_id is None
            ):
                raise ValueError("incomplete expected receipt")
            self.inspect_pending(
                engine_event_id=event_id,
                bead_id=expected_bead_id,
                source_unit_id=expected_source_unit_id,
                task_id=expected_task_id,
            )
        receipt = self.submit(
            event_id=event_id,
            text=text,
            event_sha256=event_sha256,
            chunks=chunks,
            occurred_at=occurred_at,
        )
        if expected_bead_id is not None and expected != (
            receipt.bead_id,
            receipt.source_unit_id,
            receipt.task_id,
        ):
            raise PermissionError("engine receipt mismatch")
        bead = self._inspection(receipt)
        if bead.execution_status == "policy_paused":
            return "pending"
        if bead.lifecycle == "failed":
            return "failed"
        if bead.meaning is None:
            return "pending"
        for statement in bead.meaning.statements:
            if any(
                e.event_id == receipt.event_id
                and e.source_unit_id == receipt.source_unit_id
                for e in statement.evidence
            ):
                return PostgresEngineIntake(
                    self._db,
                    credential_sha256=self._credential,
                    workspace_id=self._binding.workspace_id,
                ).bind_event_evidence(
                    BindEngineEventEvidence(
                        source_object_id=self._binding.source_object_id,
                        engine_workspace=self._workspace,
                        engine_event_id=event_id,
                        event_sha256=event_sha256,
                        source_unit_id=receipt.source_unit_id,
                        statement_id=statement.statement_id,
                        chunks=chunks,
                    )
                )
        return "no_supported_statement"
