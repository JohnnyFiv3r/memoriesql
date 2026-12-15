"""A human corrects one claim after two fictional events reach the real author."""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from psycopg.errors import InsufficientPrivilege

from memoriesql.application.capture.contracts import KernelCaptureBinding
from memoriesql.application.engine_intake import EngineChunkSpan, EngineClaimChunkPin
from memoriesql.application.evidence_packages import digest
from memoriesql.application.relation_lifecycle import (
    AvailableClaimCandidates,
    DiscoverClaimStatements,
    DiscoveredClaimStatements,
    LifecycleEvidence,
    ReadClaimCandidates,
    RecordClaimEvent,
)
from memoriesql.application.source_enrollment import (
    ConfigureEnrollmentClaimRead,
    EnrollExactSource,
)
from memoriesql.application.stored_bead_inspection import InspectStoredBead
from memoriesql.infrastructure.postgres.engine_capture import PostgresEngineCapture
from memoriesql.infrastructure.postgres.relation_lifecycle import (
    PostgresRelationLifecycle,
)
from memoriesql.infrastructure.postgres.source_enrollment import (
    PostgresSourceEnrollment,
)
from memoriesql.infrastructure.postgres.stored_bead_inspection import (
    PostgresStoredBeadInspection,
)
from memoriesql.infrastructure.results_broker.wire import CLAIM_READ_UNAVAILABLE

if TYPE_CHECKING:
    from tests.runtime import agent_relation_fixtures
    from tests.runtime import query_host_acceptance as host
    from tests.runtime.query_host_engine_capture import (
        fictional_live_event,
        fixture_policy,
        member_worker,
    )
    from tests.runtime.test_authored_relations import VOCABULARY
else:
    import agent_relation_fixtures
    import query_host_acceptance as host
    from query_host_engine_capture import (
        fictional_live_event,
        fixture_policy,
        member_worker,
    )
    from test_authored_relations import VOCABULARY

SCOPE = "fictional-rollout"
WORKSPACE = "fictional-studio"


@dataclass(frozen=True)
class _Accepted:
    bead_id: UUID
    native_event: UUID
    chunk: EngineChunkSpan
    text: str
    evidence: LifecycleEvidence


class EngineCaptureHarness(host.QueryHostHarness):
    """One enrolled source with fictional authorship and separate operator reads."""

    def setUp(self) -> None:
        super().setUp()
        f = self.fixture
        self.owner = PostgresSourceEnrollment(
            self.db, credential_sha256=f.secret_hash, workspace_id=f.workspace
        )
        enrolled = self.owner.enroll(
            EnrollExactSource(
                request_id=uuid4(),
                source_system="core-memory",
                object_kind="engine_scope",
                external_object_id=SCOPE,
                source_schema_version=1,
                exact_source_confirmed=True,
            )
        )
        self.scope, self.source = agent_relation_fixtures.explicit_scope(
            self.db, f, enrolled=(enrolled.access_scope_id, enrolled.source_object_id)
        )
        self.producer = PostgresEngineCapture(
            self.db,
            credential_sha256=f.secret_hash,
            binding=KernelCaptureBinding(
                tenant_id=f.tenant,
                workspace_id=f.workspace,
                access_scope_id=self.scope,
                source_object_id=self.source,
                expected_source_object_schema_version=1,
            ),
            producer_policy_id=fixture_policy(self.db, f, self.source),
            engine_workspace=WORKSPACE,
            engine_scope=SCOPE,
        )
        self.inspection = PostgresStoredBeadInspection(
            self.db, credential_sha256=f.secret_hash, workspace_id=f.workspace
        )

    def capture(
        self,
        text: str,
        day: int,
        claims: dict[str, str],
        *,
        prior: _Accepted | None = None,
    ) -> _Accepted:
        f = self.fixture
        native_event = uuid4()
        chunk = EngineChunkSpan(
            chunk_id=uuid4(),
            byte_start=0,
            char_start=0,
            byte_end=len(text.encode()),
            char_end=len(text),
            chunk_sha256=digest(text.encode()),
        )
        event: dict[str, Any] = dict(
            event_id=native_event,
            text=text,
            event_sha256=chunk.chunk_sha256,
            chunks=(chunk,),
            occurred_at=datetime(2026, 10, day, 12, tzinfo=UTC),
        )
        fictional_live_event(self.db, self.source, WORKSPACE, native_event, text)
        bound = self.producer.submit(**event)
        f.activation = self.producer.activate(
            bound,
            dispatch_policy_id=f.policies[self.source],
            vocabulary=VOCABULARY,
            candidates=(prior.bead_id,) if prior else (),
        )

        # The fictional model describes a later note and its source relationship.
        # It makes no judgment about whether an earlier claim should end.
        def author(extras: Any, bead: Any, candidates: Any) -> None:
            for slot, value in claims.items():
                f.add_claim(extras, bead, "Friday rollout", slot, value)
            if prior:
                (original,) = candidates
                f.relate(extras, bead, original, "associated_with")

        f.statement_text, f.plan, f.mentions, f.steps = text, author, [], []
        with member_worker(self):
            worker = asyncio.run(f.worker().run_once())
        self.assertEqual(worker.task_status, "succeeded", worker)
        self.assertEqual(self.producer.bind_accepted(**event), "bound")

        # Select the owner's exact accepted unit pin. Its canonical content hash
        # need not equal the engine's normalized text digest.
        stored = self.inspection.inspect(InspectStoredBead(bead_id=bound.bead_id)).bead
        assert stored is not None and stored.meaning is not None
        (statement,) = stored.meaning.statements
        (unit,) = statement.evidence
        self.assertEqual(statement.text, text)
        self.assertEqual(
            (unit.event_id, unit.source_unit_id), (bound.event_id, bound.source_unit_id)
        )
        evidence = LifecycleEvidence(
            statement_id=statement.statement_id,
            source_unit_id=unit.source_unit_id,
            content_hash=unit.content_sha256,
        )
        return _Accepted(bound.bead_id, native_event, chunk, text, evidence)

    def authorize_reads(self) -> ConfigureEnrollmentClaimRead:
        self.grant, self.agent_secret = self.pair_agent(host.AGENT_CAPABILITIES)
        preference = ConfigureEnrollmentClaimRead(
            contract_version=1,
            source_object_id=self.source,
            pairing_grant_id=self.grant,
            enabled=True,
            expected_revision=0,
        )
        self.owner.configure_claim_read(preference)
        self.bridge = secrets.token_hex(32)
        self.serve_in_process(
            self.config.model_copy(
                update={"claim_bridge_sha256": digest(self.bridge.encode())}
            )
        )
        return preference

    def follow(self, event: _Accepted, run: str) -> ReadClaimCandidates:
        request = DiscoverClaimStatements(
            contract_version=1,
            run_ref=run,
            step_key=str(uuid4()),
            source_object_id=str(self.source),
            engine_scope=SCOPE,
            engine_workspace=WORKSPACE,
            engine_event_id=str(event.native_event),
            event_sha256=event.chunk.chunk_sha256,
            chunks=(
                EngineClaimChunkPin(
                    chunk_id=str(event.chunk.chunk_id),
                    content_sha256=event.chunk.chunk_sha256,
                ),
            ),
        )
        reply = self.transport().discover_claim_statements(
            request.model_dump_json().encode(), bridge_secret=self.bridge
        )
        (row,) = DiscoveredClaimStatements.model_validate_json(reply).statements
        self.assertEqual(row.text, event.text)
        self.assertEqual(row.anchor.statement_id, str(event.evidence.statement_id))
        self.assertEqual(row.anchor.source.unit_ref, str(event.evidence.source_unit_id))
        self.assertEqual(row.anchor.source.content_sha256, event.evidence.content_hash)
        return row.anchor

    def read(self, anchor: ReadClaimCandidates) -> AvailableClaimCandidates:
        data = self.transport().read(
            "claim_candidates", anchor.model_dump_json().encode()
        )
        return AvailableClaimCandidates.model_validate_json(data)


class EngineCaptureCorrectionTests(EngineCaptureHarness):
    def test_only_reviewed_changes_alter_the_rollout(self) -> None:
        f = self.fixture
        original = self.capture(
            "Friday’s rollout is for all customers. Staging started. Notify by email.",
            5,
            {"audience": "all customers", "progress": "started", "notice": "email"},
        )
        initial = {c.slot: c for c in f.inspect(original.bead_id).claims}
        audience = initial["audience"].claim_id
        decision = f.lifecycle.record_claim_event(
            RecordClaimEvent(
                idempotency_key="rollout.approve",
                claim_id=audience,
                action="reaffirm",
                reason="The rollout owner approved the original Friday audience.",
                evidence=(original.evidence,),
            )
        )
        preference = self.authorize_reads()
        earlier = self.follow(original, self.start()["run_ref"])
        saved = self.read(earlier)
        self.assertEqual({c.state for c in saved.candidates}, {"current"})

        update = self.capture(
            "Staging finished. Correction to Friday’s rollout. Staff only on Friday. "
            "Customers start Monday. Operations lists SMS instead of email.",
            6,
            {
                "audience": "staff only",
                "progress": "finished",
                "notice": "SMS",
                "customer start": "Monday",
            },
            prior=original,
        )
        before = f.inspect(original.bead_id)
        later = f.inspect(update.bead_id)
        old = {c.slot: c for c in before.claims}
        new = {c.slot: c for c in later.claims}
        self.assertEqual(
            {c.state for c in (*before.claims, *later.claims)}, {"current"}
        )
        self.assertEqual(old["progress"], initial["progress"])
        self.assertEqual(old["notice"], initial["notice"])
        self.assertEqual(later.authored_claim_events, ())
        (approval,) = old["audience"].events
        self.assertEqual(approval.event_id, decision.claim_event_id)
        (link,) = later.relations
        self.assertEqual(
            (link.source_bead_id, link.target_bead_id),
            (update.bead_id, original.bead_id),
        )
        evidence = (original.evidence, update.evidence)
        self.assertCountEqual(
            [
                (e.statement_id, e.source_unit_id, e.content_sha256)
                for e in link.evidence
            ],
            [(e.statement_id, e.source_unit_id, e.content_hash) for e in evidence],
        )

        correction = RecordClaimEvent(
            idempotency_key="rollout.correct-audience",
            claim_id=audience,
            related_claim_id=new["audience"].claim_id,
            expected_last_event_id=approval.event_id,
            action="supersede",
            reason="The owner confirmed staff only on Friday. Customers start Monday.",
            evidence=evidence,
        )
        worker = PostgresRelationLifecycle(
            self.db, credential_sha256=f.worker_secret, workspace_id=f.workspace
        )
        with self.assertRaises(InsufficientPrivilege):
            worker.record_claim_event(correction)
        self.assertEqual(f.inspect(original.bead_id).claims, before.claims)
        conflict = f.lifecycle.record_claim_event(
            RecordClaimEvent(
                idempotency_key="rollout.notice-dispute",
                claim_id=old["notice"].claim_id,
                related_claim_id=new["notice"].claim_id,
                action="dispute",
                reason="The two notification plans conflict. Neither has been selected.",
                evidence=evidence,
            )
        )
        applied = f.lifecycle.record_claim_event(correction)
        self.assertFalse(applied.replayed)
        self.assertEqual(
            f.lifecycle.record_claim_event(correction),
            applied.model_copy(update={"replayed": True}),
        )

        current = f.inspect(original.bead_id)
        revised = f.inspect(update.bead_id)
        self.assertEqual(current.relations, before.relations)
        self.assertEqual(revised.relations, later.relations)
        prior = {c.slot: c for c in current.claims}
        now = {c.slot: c for c in revised.claims}
        self.assertEqual(prior["progress"], initial["progress"])
        self.assertEqual(now["progress"], new["progress"])
        self.assertEqual(
            (now["audience"].state, now["customer start"].state), ("current", "current")
        )
        ended = prior["audience"]
        self.assertEqual(
            (ended.value, ended.state, ended.superseded_by),
            ("all customers", "superseded", (now["audience"].claim_id,)),
        )
        first, change = ended.events
        self.assertEqual(first, approval)
        self.assertEqual(
            (change.event_id, change.origin, change.reason),
            (applied.claim_event_id, "governed", correction.reason),
        )
        for here, there in ((prior, now), (now, prior)):
            disputed = here["notice"]
            self.assertEqual(
                (disputed.state, disputed.disputed_with),
                ("disputed", (there["notice"].claim_id,)),
            )
            self.assertEqual(
                [e.event_id for e in disputed.events], [conflict.claim_event_id]
            )

        # The old delivery remains an as-of result. A fresh investigation must
        # derive the corrected view and authenticate both sources again.
        self.assertEqual(self.read(earlier), saved)
        run = self.start()["run_ref"]
        fresh = self.follow(original, run)
        left = {c.slot: c for c in self.read(fresh).candidates}
        right = {c.slot: c for c in self.read(self.follow(update, run)).candidates}
        self.assertEqual(
            (left["audience"].state, right["audience"].state), ("superseded", "current")
        )
        self.assertEqual(
            (left["notice"].state, right["notice"].state), ("disputed", "disputed")
        )
        for slot, action in (("audience", "supersede"), ("notice", "dispute")):
            outgoing = left[slot].revisions[-1]
            (incoming,) = right[slot].revisions
            for edge, direction, other in (
                (outgoing, "outgoing", right[slot]),
                (incoming, "incoming", left[slot]),
            ):
                self.assertEqual(
                    (edge.action, edge.direction, edge.related_claim_id),
                    (action, direction, other.claim_id),
                )
                self.assertEqual(edge.related_support, other.support)
                self.assertCountEqual(
                    edge.evidence, left[slot].support + right[slot].support
                )

        # Lose only the support for the later correction. Cached anchors
        # and the old owner view must not revive the superseded statement.
        self.db.execute(
            "DELETE FROM memoriesql_claim_guard.fixture WHERE engine_event_id=%s",
            (update.native_event,),
        )
        for bead in (original.bead_id, update.bead_id):
            denied = f.inspect(bead)
            self.assertEqual((denied.outcome, denied.claims), ("unavailable", ()))
        self.assertEqual(
            self.transport().read("claim_candidates", fresh.model_dump_json().encode()),
            CLAIM_READ_UNAVAILABLE,
        )
        fictional_live_event(
            self.db, self.source, WORKSPACE, update.native_event, update.text
        )
        self.assertEqual({c.slot: c for c in self.read(fresh).candidates}, left)

        self.owner.configure_claim_read(
            preference.model_copy(update={"enabled": False, "expected_revision": 1})
        )
        for anchor in (earlier, fresh):
            self.assertEqual(
                self.transport().read(
                    "claim_candidates", anchor.model_dump_json().encode()
                ),
                CLAIM_READ_UNAVAILABLE,
            )
