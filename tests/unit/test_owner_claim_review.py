"""Direct owner review never falls back from a broker or repeats a lost COMMIT."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from uuid import UUID

import psycopg

from memoriesql.application.assessed_relation_lifecycle import BeadRelationsInspectionV3
from memoriesql.application.relation_lifecycle import (
    InspectBeadRelations,
    OwnerClaimHistory,
)
from memoriesql.cli import main
from memoriesql.infrastructure.postgres.relation_lifecycle import (
    PostgresRelationLifecycle,
)

OWNER = {
    "MEMORIESQL_LOCAL_CREDENTIAL": "fictional-only-owner-session-long-enough",
    "MEMORIESQL_DATABASE_URL": "postgresql://fake.invalid/fictional",
    "MEMORIESQL_WORKSPACE_ID": str(UUID(int=7)),
}
BEAD = str(UUID(int=1))
PIN = {
    "statement_id": str(UUID(int=2)),
    "source_unit_id": str(UUID(int=3)),
    "content_hash": "a" * 64,
}
EVENT = {
    "action": "retract",
    "claim_id": str(UUID(int=4)),
    "reason": "withdraw this fictional claim",
    "idempotency_key": "fictional.key",
    "expected_last_event_id": None,
    "evidence": [PIN],
}


def run(*args: str) -> tuple[int, dict[str, Any]]:
    output = io.StringIO()
    with redirect_stdout(output):
        status = main([*args, "--json"])
    return status, json.loads(output.getvalue())


class ClaimReviewCLI(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "request.json"
        self.path.write_text(json.dumps(EVENT))
        self.record = ("claims", "record", BEAD, "--request-file", str(self.path))
        self.enterContext(patch.dict(os.environ, OWNER, clear=True))
        self.connect = self.enterContext(patch("memoriesql.cli.psycopg.connect"))

    def test_discovery_and_host_refusal_do_not_touch_database(self) -> None:
        status, capabilities = run("capabilities")
        self.assertEqual(status, 0)
        for command in (
            "claims inspect",
            "claims record",
            "relationship-review inspect",
            "relationship-review record",
            "claim-candidates",
            "relations",
        ):
            self.assertIn(command, capabilities["core_commands"])
        for env in ({}, {**OWNER, "MEMORIESQL_RESULTS_SOCKET": "/fictional"}):
            with patch.dict(os.environ, env, clear=True):
                for args in (("claims", "inspect", BEAD), (*self.record, "--confirm")):
                    self.assertEqual(
                        run(*args),
                        (
                            2,
                            {
                                "outcome": "unavailable",
                                "reason": "local_owner_required",
                            },
                        ),
                    )
        self.connect.assert_not_called()

    def test_owner_history_has_no_relation_or_root_assertion(self) -> None:
        ok = {
            "outcome": "available",
            "bead_id": BEAD,
            "contract_version": 1,
            "known_at": "2026-11-02T16:00:00Z",
            "claims": [],
            "authored_claim_events": [],
        }
        history = OwnerClaimHistory.model_validate(ok)
        self.assertEqual(history.bead_id, UUID(BEAD))
        extra: dict[str, Any]
        for extra in (
            {"relations": []},
            {"independent_root_count": 1},
            {"known_at": None},
            {"known_at": "2026-11-02T16:00:00"},
            {"outcome": "unavailable"},
        ):
            with self.subTest(change=extra), self.assertRaises(ValueError):
                OwnerClaimHistory.model_validate({**ok, **extra})

    def test_only_the_owner_projection_can_answer_and_only_for_the_requested_bead(
        self,
    ) -> None:
        lifecycle = PostgresRelationLifecycle(
            Mock(),
            credential_sha256="f" * 64,
            workspace_id=UUID(OWNER["MEMORIESQL_WORKSPACE_ID"]),
        )
        request = InspectBeadRelations(bead_id=UUID(BEAD))
        with patch(
            "memoriesql.infrastructure.postgres.relation_lifecycle.read_relation_projection"
        ) as read:
            read.return_value = {
                "contract_version": 1,
                "outcome": "available",
                "bead_id": str(UUID(int=6)),
                "known_at": "2026-11-02T16:00:00Z",
                "claims": [],
                "authored_claim_events": [],
            }
            with self.assertRaises(ValueError):
                lifecycle.inspect_owner_claims(request)
            self.assertEqual(
                read.call_args.kwargs["query"],
                "SELECT memoriesql.inspect_owner_claims_v1(%s)",
            )
            read.return_value["bead_id"] = BEAD
            read.return_value["relations"] = []
            with self.assertRaises(ValueError):
                lifecycle.inspect_owner_claims(request)
            read.side_effect = PermissionError("private evidence unavailable")
            self.assertEqual(
                lifecycle.inspect_owner_claims(request),
                OwnerClaimHistory(outcome="unavailable"),
            )
            self.assertEqual(read.call_count, 3)

    def test_unavailable_history_cannot_fall_back_for_a_change(self) -> None:
        with patch("memoriesql.cli.PostgresRelationLifecycle") as adapter:
            lifecycle = adapter.return_value
            lifecycle.inspect_owner_claims.return_value = OwnerClaimHistory(
                outcome="unavailable"
            )
            self.assertEqual(
                run(*self.record, "--confirm"),
                (2, {"outcome": "unavailable", "reason": "resource_unavailable"}),
            )
            lifecycle.record_owner_claim_event.assert_not_called()
            lifecycle.inspect_relations.assert_not_called()
            lifecycle.record_claim_event.assert_not_called()

    def test_no_unsigned_ambiguous_or_unpinned_change(self) -> None:
        self.assertEqual(
            run(*self.record)[1]["reason"], "claim_review_confirmation_required"
        )
        for rejected in (
            json.dumps({**EVENT, "evidence": []}),
            json.dumps(
                {k: v for k, v in EVENT.items() if k != "expected_last_event_id"}
            ),
            json.dumps({**EVENT, "effective_at": "2026-06-01T15:00:00"}),
            json.dumps(
                {**EVENT, "action": "supersede", "related_claim_id": str(UUID(int=6))}
            ),
            json.dumps({**EVENT, "workspace_id": BEAD}),
            '{"action":"reaffirm",' + json.dumps(EVENT)[1:],
            json.dumps(EVENT) + " " * 8192,
        ):
            with self.subTest(size=len(rejected)):
                self.path.write_text(rejected)
                self.assertEqual(
                    run(*self.record, "--confirm"),
                    (3, {"outcome": "failed", "reason": "invalid_claim_review"}),
                )
        self.connect.assert_not_called()

    def test_missing_commit_acknowledgement_is_redacted_and_never_retried(self) -> None:
        with patch("memoriesql.cli.PostgresRelationLifecycle") as adapter:
            lifecycle = adapter.return_value
            claim = Mock(
                claim_id=UUID(str(EVENT["claim_id"])),
                statements=[Mock(statement_id=UUID(PIN["statement_id"]))],
            )
            lifecycle.inspect_owner_claims.return_value = Mock(
                outcome="available", claims=[claim]
            )
            lifecycle.record_owner_claim_event.side_effect = psycopg.OperationalError(
                str(OWNER)
            )
            self.assertEqual(
                run(*self.record, "--confirm"),
                (3, {"outcome": "failed", "reason": "claim_review_outcome_unknown"}),
            )
            lifecycle.inspect_owner_claims.assert_called_once()
            lifecycle.inspect_relations.assert_not_called()
            lifecycle.record_claim_event.assert_not_called()
            lifecycle.record_owner_claim_event.assert_called_once()
            self.assertEqual(
                lifecycle.record_owner_claim_event.call_args.args[0].idempotency_key,
                EVENT["idempotency_key"],
            )


class RelationshipReviewCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.target = str(UUID(int=5))
        self.other = {
            **PIN,
            "statement_id": str(UUID(int=6)),
            "source_unit_id": str(UUID(int=7)),
        }
        self.body = {
            "contract_version": 1,
            "expected_schema_version": 30,
            "relation_id": str(UUID(int=8)),
            "expected_head_token": "e" * 64,
            "action": "dispute",
            "reason": "The evidence does not support this link.",
            "idempotency_key": "owner.check",
            "evidence": [PIN, self.other],
            "effective_at": None,
        }
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "review.json"
        self.path.write_text(json.dumps(self.body))
        self.record = (
            "relationship-review",
            "record",
            BEAD,
            "--request-file",
            str(self.path),
        )
        self.inspect = ("relationship-review", "inspect", BEAD)
        self.enterContext(patch.dict(os.environ, OWNER, clear=True))
        self.connect = self.enterContext(patch("memoriesql.cli.psycopg.connect"))
        adapter = self.enterContext(
            patch("memoriesql.cli.PostgresAssessedRelationLifecycle")
        )
        self.lifecycle = adapter.return_value

        def evidence(pin: dict[str, str]) -> Mock:
            return Mock(
                statement_id=UUID(pin["statement_id"]),
                source_unit_id=UUID(pin["source_unit_id"]),
                content_sha256=pin["content_hash"],
            )

        first, second = evidence(PIN), evidence(self.other)
        self.edge = Mock(
            kind="assessed",
            acceptance="accepted",
            relation_id=UUID(str(self.body["relation_id"])),
            source_bead_id=UUID(BEAD),
            target_bead_id=UUID(self.target),
            basis_statements=[],
            source_statements=[first],
            target_statements=[second],
            evidence=[first, second],
        )
        self.lifecycle.inspect_relations.return_value = Mock(
            spec=BeadRelationsInspectionV3, relations=[self.edge]
        )

    def test_never_falls_back_to_paired_host(self) -> None:
        for env in ({}, {**OWNER, "MEMORIESQL_RESULTS_SOCKET": "/fictional"}):
            with patch.dict(os.environ, env, clear=True):
                for args in (self.inspect, (*self.record, "--confirm")):
                    self.assertEqual(
                        run(*args),
                        (
                            2,
                            {
                                "outcome": "unavailable",
                                "reason": "local_owner_required",
                            },
                        ),
                    )
        self.connect.assert_not_called()

    def test_requires_confirmation_reason_exact_head_and_single_meaning(self) -> None:
        self.assertEqual(
            run(*self.record)[1]["reason"], "relationship_review_confirmation_required"
        )
        for rejected in (
            json.dumps({**self.body, "evidence": []}),
            json.dumps({**self.body, "reason": "  "}),
            json.dumps({**self.body, "idempotency_key": " "}),
            json.dumps({**self.body, "action": "supersede"}),
            json.dumps({**self.body, "expected_head_token": None}),
            json.dumps({**self.body, "effective_at": "2026-01-02T10:00:00"}),
            json.dumps({**self.body, "effective_at": "0001-01-01T00:00:00+14:00"}),
            json.dumps({**self.body, "effective_at": "9999-12-31T23:59:59-14:00"}),
            json.dumps({**self.body, "actor": "human"}),
            json.dumps(self.body).replace(
                '"statement_id":', '"statement_id":null,"statement_id":'
            ),
            json.dumps(self.body) + " " * 8192,
        ):
            with self.subTest(size=len(rejected)):
                self.path.write_text(rejected)
                self.assertEqual(
                    run(*self.record, "--confirm"),
                    (3, {"outcome": "failed", "reason": "invalid_relationship_review"}),
                )
        self.connect.assert_not_called()

    def test_owner_cannot_turn_an_unaccepted_proposal_into_support(self) -> None:
        change: dict[str, Any]
        for change in (
            {"kind": "authored"},
            {"acceptance": "not_accepted"},
            {"source_bead_id": UUID(int=11)},
            {"relation_id": UUID(int=12)},
            {"target_statements": []},
            {"source_statements": []},
            {"evidence": []},
            {
                "evidence": [
                    self.edge.evidence[0],
                    Mock(
                        statement_id=UUID(self.other["statement_id"]),
                        source_unit_id=UUID(self.other["source_unit_id"]),
                        content_sha256="b" * 64,
                    ),
                ]
            },
        ):
            with self.subTest(change=change), patch.multiple(self.edge, **change):
                self.assertEqual(
                    run(*self.record, "--confirm"),
                    (2, {"outcome": "unavailable", "reason": "resource_unavailable"}),
                )
        self.lifecycle.record_event.assert_not_called()

    def test_exact_original_groups_and_only_missing_endpoint_supplements(self) -> None:
        basis = {
            **PIN,
            "statement_id": str(UUID(int=13)),
            "source_unit_id": str(UUID(int=14)),
        }
        basis_pin = Mock(
            statement_id=UUID(basis["statement_id"]),
            source_unit_id=UUID(basis["source_unit_id"]),
            content_sha256=basis["content_hash"],
        )
        self.edge.basis_statements = [basis_pin]
        first, second = self.edge.evidence
        refused = (2, {"outcome": "unavailable", "reason": "resource_unavailable"})
        for original in (
            [first],
            [second],
            [basis_pin],
            [first, basis_pin],
            [first, second, basis_pin],
        ):
            self.edge.evidence = original
            include_basis = basis_pin in original
            pins = [PIN, self.other] + ([basis] if include_basis else [])
            if include_basis:
                self.path.write_text(json.dumps(self.body))
                self.assertEqual(run(*self.record, "--confirm"), refused)
            self.path.write_text(
                json.dumps(
                    {
                        **self.body,
                        "evidence": [
                            *pins,
                            {**basis, "statement_id": str(UUID(int=15))},
                        ],
                    }
                )
            )
            self.assertEqual(run(*self.record, "--confirm"), refused)
            self.lifecycle.record_event.assert_not_called()
            self.path.write_text(json.dumps({**self.body, "evidence": pins}))
            self.lifecycle.record_event.side_effect = psycopg.OperationalError()
            self.assertEqual(
                run(*self.record, "--confirm")[1]["reason"],
                "relationship_review_outcome_unknown",
            )
            self.lifecycle.record_event.assert_called_once()
            self.lifecycle.record_event.reset_mock()

    def test_unconfirmed_commit_preserves_key_and_never_retries(self) -> None:
        self.lifecycle.record_event.side_effect = psycopg.OperationalError(str(OWNER))
        self.assertEqual(
            run(*self.record, "--confirm"),
            (3, {"outcome": "failed", "reason": "relationship_review_outcome_unknown"}),
        )
        self.assertTrue(self.lifecycle.inspect_relations.call_args.kwargs["owner_only"])
        self.lifecycle.record_event.assert_called_once()
        command = self.lifecycle.record_event.call_args
        self.assertTrue(command.kwargs["owner_only"])
        self.assertEqual(command.args[0].idempotency_key, self.body["idempotency_key"])
