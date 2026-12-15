"""The dual-authority bridge commits a real query and follows only its delivered refs."""

from __future__ import annotations

import copy
import hashlib
import json
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID

from memoriesql.application.agent_sql_admission import admit_query
from memoriesql.application.agent_sql_catalog import SqlParameter
from memoriesql.application.engine_intake import EngineClaimSourcePin
from memoriesql.application.relation_lifecycle import (
    DiscoveredClaimStatements,
    ReadClaimCandidates,
)
from memoriesql.application.semantic_task_contracts import canonical_json_bytes
from memoriesql.infrastructure.results_broker.claim_discovery import (
    discover_claim_statements,
)
from memoriesql.infrastructure.results_broker.client import BrokerTransport
from memoriesql.infrastructure.results_broker.server import Server
from memoriesql.infrastructure.results_broker.wire import (
    CLAIM_READ_UNAVAILABLE,
    DISCOVER_CLAIM_STATEMENTS,
    RequestHeader,
)

WORKSPACE = UUID(int=1)
PROOF = "e" * 64
REQUEST = {
    "contract_version": 1,
    "source_object_id": str(UUID(int=2)),
    "run_ref": str(UUID(int=3)),
    "step_key": str(UUID(int=4)),
    "engine_workspace": "work",
    "engine_scope": "scope",
    "engine_event_id": str(UUID(int=5)),
    "event_sha256": "a" * 64,
    "chunks": [{"chunk_id": str(UUID(int=6)), "content_sha256": "b" * 64}],
}
BINDING = EngineClaimSourcePin(
    source_unit_id=str(UUID(int=7)),
    content_sha256="f" * 64,
    default_known_at="2026-01-01T12:00:00Z",
)
PAIR_CREDENTIAL = "fictional-discovery-paired-credential-0001"


def make_reply(count: int = 2) -> dict[str, Any]:
    rows = []
    for n in range(count):
        statement, version, source = (str(UUID(int=100 + n * 3 + k)) for k in range(3))
        refs = [
            {"kind": "statement", "ref": statement, "version_ref": version},
            {
                "kind": "source",
                "ref": source,
                "unit_ref": BINDING.source_unit_id,
                "content_sha256": BINDING.content_sha256,
            },
        ]
        rows.append(
            {
                "values": [
                    statement,
                    version,
                    f"fictional statement {n}",
                    source,
                    BINDING.source_unit_id,
                    BINDING.content_sha256,
                ],
                "evidence_refs": refs,
            }
        )
    return {
        "contract_version": 1,
        "outcome": "available",
        "run_ref": REQUEST["run_ref"],
        "step_key": REQUEST["step_key"],
        "receipt_ref": str(UUID(int=9)),
        "access_receipt_ref": str(UUID(int=10)),
        "result": {
            "result_id": str(UUID(int=11)),
            "content_digest": "d" * 64,
            "originating_run_ref": REQUEST["run_ref"],
            "coverage": {"query_result": "complete"},
            "total_rows": str(count),
        },
        "page": {"rows": rows, "has_more": False, "next_cursor": None},
        "access_bases": [{"context": {"kind": "standalone"}}],
    }


class EngineClaimDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = MagicMock()
        self.resolver = self.enterContext(
            patch(
                "memoriesql.infrastructure.results_broker.claim_discovery.PostgresEngineIntake"
            )
        ).return_value.resolve_claim_source
        self.final_frame = self.enterContext(
            patch(
                "memoriesql.infrastructure.results_broker.claim_discovery.relation_projection_frame",
            )
        )
        self.final_sql = self.final_frame.return_value.__enter__.return_value.execute
        self.final_row = self.final_sql.return_value.fetchone
        self.final_row.return_value = (BINDING.model_dump(mode="json"),)
        self.handle = MagicMock()
        self.resolver.return_value = BINDING

    def discover(self, reply: dict[str, Any]) -> bytes:
        self.handle.return_value = canonical_json_bytes(reply)
        return discover_claim_statements(
            canonical_json_bytes(REQUEST),
            self.handle,
            self.db,
            credential_sha256="1" * 64,
            workspace_id=WORKSPACE,
        )

    def test_discovery_uses_run_owned_typed_query_and_exact_visible_statement_pins(
        self,
    ) -> None:
        response = make_reply()

        def deliver(_: bytes) -> bytes:
            # The bridge must release its resolver login before the executor
            # opens its own restricted reader and control connections.
            connection = self.db.return_value
            self.assertEqual(
                connection.__enter__.call_count, connection.__exit__.call_count
            )
            return canonical_json_bytes(response)

        self.handle.side_effect = deliver
        output = self.discover(response)
        available = DiscoveredClaimStatements.model_validate_json(output)
        self.assertEqual(len(available.statements), 2)
        for record, row in zip(
            available.statements, response["page"]["rows"], strict=True
        ):
            anchor = ReadClaimCandidates.model_validate(record.anchor)
            self.assertEqual(
                anchor.origin.result.result_id, response["result"]["result_id"]
            )
            self.assertEqual(
                anchor.source.model_dump(mode="json"), row["evidence_refs"][1]
            )
            self.assertEqual(anchor.statement_id, row["evidence_refs"][0]["ref"])
            self.assertEqual(record.text, row["values"][2])
        self.resolver.assert_called_once()
        self.assertNotIn("step_key", self.resolver.call_args.args[0].model_dump())
        query_bytes = self.handle.call_args.args[0]
        query = json.loads(query_bytes)
        self.assertEqual(query["scope"]["known_at"], BINDING.default_known_at)
        self.assertEqual(query["scope"]["view"], "historical")
        self.assertEqual(query["run_ref"], REQUEST["run_ref"])
        self.assertEqual(query["step_key"], REQUEST["step_key"])
        self.assertEqual(
            query["parameters"],
            [
                {
                    "position": 1,
                    "type": "source_unit_ref",
                    "value": BINDING.source_unit_id,
                },
                {"position": 2, "type": "text", "value": BINDING.content_sha256},
            ],
        )
        admit_query(
            query["sql"],
            tuple(
                SqlParameter(p["position"], p["type"], p["value"])
                for p in query["parameters"]
            ),
            admitted_anchors=frozenset({("source_unit_ref", BINDING.source_unit_id)}),
        )
        self.assertEqual(self.discover(response), output)
        self.assertEqual(self.handle.call_args.args, (query_bytes,))
        selected, delivered = self.final_sql.call_args.args[1]
        self.assertEqual(
            selected.obj, {k: v for k, v in REQUEST.items() if k != "step_key"}
        )
        self.assertEqual(
            delivered.obj,
            {
                "result_id": response["result"]["result_id"],
                "content_digest": response["result"]["content_digest"],
                "step_key": REQUEST["step_key"],
            },
        )
        self.assertTrue(self.final_frame.call_args.kwargs["query_access"])
        self.assertEqual(
            self.final_sql.call_args.args[0],
            "SELECT memoriesql.resolve_enrolled_engine_claim_source_v1(%s,%s)",
        )

    def test_unavailable_and_over_limit_results_release_no_rows(self) -> None:
        original = make_reply()
        missing_ref = copy.deepcopy(original)
        missing_ref["page"]["rows"][1]["evidence_refs"] = []
        mismatch = copy.deepcopy(original)
        mismatch["page"]["rows"][0]["values"][-1] = "e" * 64
        too_large = copy.deepcopy(original)
        too_large["page"]["rows"][0]["values"][2] = "v" * 65536
        for reply in (
            missing_ref,
            mismatch,
            too_large,
            make_reply(17),
            original | {"step_key": str(WORKSPACE)},
            original
            | {"page": original["page"] | {"has_more": True, "next_cursor": "cursor"}},
            {"outcome": "settlement_pending", "private": "content"},
        ):
            with self.subTest(keys=list(reply)):
                self.assertEqual(self.discover(reply), CLAIM_READ_UNAVAILABLE)

    def test_zero_rows_still_require_current_result_source_and_opt_in(self) -> None:
        self.assertEqual(json.loads(self.discover(make_reply(0)))["statements"], [])
        self.final_row.return_value = (None,)
        self.assertEqual(self.discover(make_reply(0)), CLAIM_READ_UNAVAILABLE)
        self.resolver.side_effect = [None]
        self.handle.reset_mock()
        self.assertEqual(self.discover(make_reply(0)), CLAIM_READ_UNAVAILABLE)
        self.handle.assert_not_called()
        self.resolver.side_effect = [BINDING]
        self.final_row.side_effect = PermissionError("hidden")
        self.assertEqual(self.discover(make_reply(0)), CLAIM_READ_UNAVAILABLE)

    def test_desktop_proof_is_required_before_sql_and_stripped_before_workflow(
        self,
    ) -> None:
        host = MagicMock()
        host.config.workspace_id = WORKSPACE
        host.config.claim_bridge_sha256 = hashlib.sha256(PROOF.encode()).hexdigest()
        host.paired_agent.return_value = True
        with patch("memoriesql.infrastructure.results_broker.server.os.lstat"):
            server = Server(host, MagicMock())
        body = canonical_json_bytes(REQUEST)
        authorized = PROOF.encode() + b"\n" + body
        header = RequestHeader(DISCOVER_CLAIM_STATEMENTS, PAIR_CREDENTIAL, WORKSPACE)
        with patch(
            "memoriesql.infrastructure.results_broker.server.discover_claim_statements",
            return_value=b"done",
        ) as workflow:
            for refused in (
                body,
                b"f" * 64 + b"\n" + body,
                PROOF.encode() + b"!" + body,
            ):
                self.assertEqual(
                    server._dispatch(header, refused), CLAIM_READ_UNAVAILABLE
                )
            host.paired_agent.assert_not_called()
            host.config.claim_bridge_sha256 = None
            self.assertEqual(
                server._dispatch(header, authorized), CLAIM_READ_UNAVAILABLE
            )
            host.config.claim_bridge_sha256 = hashlib.sha256(PROOF.encode()).hexdigest()
            host.paired_agent.return_value = False
            self.assertEqual(
                server._dispatch(header, authorized), CLAIM_READ_UNAVAILABLE
            )
            workflow.assert_not_called()
            host.paired_agent.return_value = True
            with patch.object(server, "_recover"):
                self.assertEqual(server._dispatch(header, authorized), b"done")
            self.assertEqual(workflow.call_args.args[0], body)

    def test_client_confines_private_secret_to_authenticated_discovery_exchange(
        self,
    ) -> None:
        broker = BrokerTransport(
            Path("/fictional-query-host"), PAIR_CREDENTIAL, WORKSPACE
        )
        request = canonical_json_bytes(REQUEST)
        expected = self.discover(make_reply())
        with patch.object(broker, "_exchange", return_value=expected) as exchange:
            self.assertEqual(
                broker.read(DISCOVER_CLAIM_STATEMENTS, request), CLAIM_READ_UNAVAILABLE
            )
            self.assertEqual(
                broker.discover_claim_statements(request, bridge_secret="bad"),
                CLAIM_READ_UNAVAILABLE,
            )
            exchange.assert_not_called()
            self.assertEqual(
                broker.discover_claim_statements(request, bridge_secret=PROOF), expected
            )
            exchange.assert_called_once_with(
                DISCOVER_CLAIM_STATEMENTS,
                PROOF.encode() + b"\n" + request,
                CLAIM_READ_UNAVAILABLE,
            )
            altered = json.loads(expected)
            altered["statements"][0]["anchor"]["run_ref"] = str(WORKSPACE)
            exchange.return_value = canonical_json_bytes(altered)
            self.assertEqual(
                broker.discover_claim_statements(request, bridge_secret=PROOF),
                CLAIM_READ_UNAVAILABLE,
            )
            empty = self.discover(make_reply(0))
            exchange.return_value = empty
            other_step = canonical_json_bytes(REQUEST | {"step_key": str(UUID(int=88))})
            self.assertEqual(
                broker.discover_claim_statements(other_step, bridge_secret=PROOF),
                CLAIM_READ_UNAVAILABLE,
            )
