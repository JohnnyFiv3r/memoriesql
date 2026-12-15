"""Assess two captured statements separately from their original acceptance."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from memoriesql.application.relation_lifecycle import SupportedClaimCandidate
from memoriesql.application.stored_bead_inspection import InspectStoredBead, StoredBead
from memoriesql.infrastructure.results_broker import admin

if TYPE_CHECKING:
    from tests.runtime.query_host_engine_capture import member_worker
    from tests.runtime.query_host_engine_capture_correction import EngineCaptureHarness
else:
    from query_host_engine_capture import member_worker
    from query_host_engine_capture_correction import EngineCaptureHarness


class EngineCaptureAssessmentTests(EngineCaptureHarness):
    def test_separate_assessment_and_refused_reverse_preserve_both_claims(self) -> None:
        f = self.fixture
        decision = self.capture(
            "The Friday rollout plan limits Friday access to staff.",
            5,
            {"audience": "staff"},
        )
        summary = self.capture(
            "Briefing copied from the Friday rollout plan: staff only.",
            6,
            {"briefing": "staff only"},
        )
        original, copy = decision.bead_id, summary.bead_id

        self.authorize_reads()

        def accepted() -> list[tuple[StoredBead, SupportedClaimCandidate]]:
            # A fresh investigation is required at each cutoff. Legacy v1 relation
            # inspection refuses the whole bead once it has an assessed edge.
            run = self.start()["run_ref"]
            snapshots = []
            for event in (decision, summary):
                stored = self.inspection.inspect(
                    InspectStoredBead(bead_id=event.bead_id)
                ).bead
                assert stored is not None and stored.meaning is not None
                (claim,) = self.read(self.follow(event, run)).candidates
                self.assertEqual(claim.state, "current")
                snapshots.append((stored, claim))
            status, output = self.operator(admin.close_run, self.config_path, UUID(run))
            self.assertEqual(status, 0, output)
            return snapshots

        def propose(source: UUID, target: UUID) -> None:
            f.propose(
                lambda packet: [
                    f.proposal(
                        packet,
                        "derived_from",
                        f.endpoint(packet, source, 0),
                        f.endpoint(packet, target, 0),
                        basis="agent_inferred",
                    )
                ]
            )

        baseline = accepted()
        self.assertNotEqual(f.relation_policy, f.policies[self.source])
        for stored, claim in baseline:
            assert stored.meaning is not None
            (authored,) = f.inspect(stored.bead_id).claims
            self.assertEqual(str(authored.claim_id), claim.claim_id)
            self.assertEqual(authored.bead_version_id, stored.meaning.bead_version_id)
            view = f.read(stored.bead_id)
            self.assertEqual((view.relations, view.relation_tasks), ((), ()))

        activation = f.activate_relations(copy, (original,), key="briefing.assess")
        propose(copy, original)
        with member_worker(self):
            completed = f.run_relations()
        self.assertEqual(completed.task_id, activation.task_id)
        self.assertEqual([p["role"] for p in f.frames], ["author", "specialist"])
        for packet in f.frames:
            self.assertIn(decision.text, f.delivered(packet))
            self.assertIn(summary.text, f.delivered(packet))

        outgoing = f.read(copy)
        incoming = f.read(original)
        (task,) = outgoing.relation_tasks
        self.assertEqual((task.task_id, task.status), (activation.task_id, "succeeded"))
        (pair,) = [
            p for p in outgoing.pair_dispositions if p.first_bead_id != p.second_bead_id
        ]
        self.assertEqual((pair.task_id, pair.disposition), (task.task_id, "related"))
        self.assertEqual({pair.first_bead_id, pair.second_bead_id}, {copy, original})
        (edge,) = outgoing.relations
        (inverse,) = incoming.relations
        self.assertEqual(
            (edge.relation_id, edge.direction, inverse.direction),
            (inverse.relation_id, "outgoing", "incoming"),
        )
        self.assertEqual(
            (
                edge.kind,
                edge.relation_type.key,
                edge.source_bead_id,
                edge.target_bead_id,
            ),
            ("assessed", "derived_from", copy, original),
        )
        self.assertEqual(
            (edge.task_id, edge.acceptance, edge.state),
            (task.task_id, "accepted", "active"),
        )
        self.assertTrue(edge.support_eligible)
        self.assertNotEqual(edge.author_run_ref, edge.specialist_run_ref)
        self.assertTrue(edge.judgment.consistent)
        self.assertEqual(
            [s.statement_id for s in edge.source_statements],
            [summary.evidence.statement_id],
        )
        self.assertEqual(
            [s.statement_id for s in edge.target_statements],
            [decision.evidence.statement_id],
        )
        self.assertCountEqual(
            [
                (p.statement_id, p.source_unit_id, p.content_sha256)
                for p in edge.evidence
            ],
            [
                (e.statement_id, e.source_unit_id, e.content_hash)
                for e in (decision.evidence, summary.evidence)
            ],
        )
        for bead in (original, copy):
            legacy = f.inspect(bead)
            self.assertEqual((legacy.outcome, legacy.claims), ("unavailable", ()))
        self.assertEqual(accepted(), baseline)

        # Both scripted roles agree on a bad inverse. The canonical cycle check
        # must refuse this separate task without changing either source or link.
        reverse = f.activate_relations(original, (copy,), key="briefing.reverse")
        propose(original, copy)
        with member_worker(self):
            refused = f.run_relations(expect="failed_terminal")
        self.assertEqual(refused.task_id, reverse.task_id)
        self.assertEqual([p["role"] for p in f.frames], ["author", "specialist"])
        after = f.read(original)
        (failed,) = after.relation_tasks
        self.assertEqual(
            (failed.task_id, failed.status, failed.status_reason),
            (reverse.task_id, "failed_terminal", "worker.canonical_apply_refused"),
        )
        self.assertEqual(
            f.row(
                "SELECT sqlstate,message FROM memoriesql.semantic_attempt_refusals "
                "WHERE task_id=%s AND attempt_id=%s",
                (reverse.task_id, refused.attempt_id),
            ),
            ("22023", "relation_cycle_forbidden"),
        )
        self.assertEqual(after.relations, incoming.relations)
        self.assertEqual(after.pair_dispositions, incoming.pair_dispositions)
        self.assertEqual(f.read(copy).relations, outgoing.relations)
        self.assertEqual(accepted(), baseline)
