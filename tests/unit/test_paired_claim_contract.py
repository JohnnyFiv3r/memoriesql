"""The paired read uses one delivered citation and discloses only a closed reply."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import UUID

from psycopg.pq import TransactionStatus

from memoriesql.application.relation_lifecycle import (
    AvailableClaimCandidates,
    ReadClaimCandidates,
)
from memoriesql.application.semantic_task_contracts import canonical_json_bytes
from memoriesql.application.source_enrollment import ConfigureEnrollmentClaimRead
from memoriesql.cli import main
from memoriesql.infrastructure.postgres.source_enrollment import (
    PostgresSourceEnrollment,
)
from memoriesql.infrastructure.results_broker.client import BrokerTransport
from memoriesql.infrastructure.results_broker.readers import read_core
from memoriesql.infrastructure.results_broker.server import Server
from memoriesql.infrastructure.results_broker.wire import (
    CLAIM_READ_UNAVAILABLE,
    UNAVAILABLE_REPLY,
    FrameError,
    decode_header,
    encode_header,
)

WORKSPACE = UUID(int=1)
SECRET = "fixture-paired-credential-for-a-claim-read"
RESULT = {"result_id": str(UUID(int=2)), "content_digest": "a" * 64}
SOURCE = {
    "kind": "source",
    "ref": str(UUID(int=3)),
    "unit_ref": str(UUID(int=4)),
    "content_sha256": "b" * 64,
}
REQUEST = {
    "contract_version": 1,
    "run_ref": str(UUID(int=5)),
    "origin": {"result": RESULT, "access": {"kind": "standalone"}},
    "source_object_id": str(UUID(int=6)),
    "statement_id": str(UUID(int=7)),
    "source": SOURCE,
}
SETTING = {
    "contract_version": 1,
    "source_object_id": REQUEST["source_object_id"],
    "pairing_grant_id": str(UUID(int=8)),
}
SUPPORT = {
    "statement_id": REQUEST["statement_id"],
    "source_unit_id": SOURCE["unit_ref"],
    "content_sha256": SOURCE["content_sha256"],
}
CANDIDATE = {
    "claim_id": str(UUID(int=9)),
    "subject": "Orchard",
    "slot": "day",
    "value": "Monday",
    "applicability": "field visit",
    "state": "current",
    "support": [SUPPORT],
    "revisions": [],
}
AVAILABLE = {
    "contract_version": 1,
    "outcome": "available",
    "known_at": "2026-01-01T12:00:00Z",
    "candidates": [CANDIDATE],
}


class PairedClaimContractTests(unittest.TestCase):
    def test_request_and_response_are_closed_and_bound(self) -> None:
        selection = ReadClaimCandidates.model_validate(REQUEST)
        assert AvailableClaimCandidates.model_validate(AVAILABLE).matches_source(
            selection
        )
        for request in (
            REQUEST | {"contract_version": True},
            REQUEST | {"principal_id": str(WORKSPACE)},
            REQUEST | {"source": {"rust_chunk_id": SOURCE["unit_ref"]}},
            {key: value for key, value in REQUEST.items() if key != "origin"},
        ):
            with self.subTest(request=request), self.assertRaises(ValueError):
                ReadClaimCandidates.model_validate(request)
        for reply in (
            AVAILABLE | {"known_at": 3},
            AVAILABLE | {"candidates": [CANDIDATE] * 17},
            AVAILABLE | {"candidates": [CANDIDATE | {"support": [SUPPORT] * 65}]},
            AVAILABLE | {"candidates": [CANDIDATE | {"source_text": "hidden"}]},
        ):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                AvailableClaimCandidates.model_validate(reply)

    def test_paired_read_preserves_the_fenced_request_and_never_releases_partial_content(
        self,
    ) -> None:
        connection = MagicMock()
        connection.__enter__.return_value = connection
        projection = "memoriesql.infrastructure.postgres.relation_lifecycle.read_relation_projection"
        for response, expected in (
            (AVAILABLE, canonical_json_bytes(AVAILABLE)),
            (
                AVAILABLE
                | {
                    "candidates": [
                        CANDIDATE,
                        CANDIDATE
                        | {"support": [SUPPORT | {"content_sha256": "c" * 64}]},
                    ]
                },
                CLAIM_READ_UNAVAILABLE,
            ),
            (AVAILABLE | {"unexpected": True}, CLAIM_READ_UNAVAILABLE),
            ({"contract_version": 1, "outcome": "unavailable"}, CLAIM_READ_UNAVAILABLE),
        ):
            with (
                self.subTest(response=response),
                patch(projection, return_value=response) as read,
            ):
                wire = read_core(
                    "claim_candidates",
                    canonical_json_bytes(REQUEST),
                    lambda: connection,
                    credential_sha256="f" * 64,
                    workspace_id=WORKSPACE,
                )
                self.assertEqual(wire, expected)
                read.assert_called_once_with(
                    connection,
                    credential_sha256="f" * 64,
                    workspace_id=WORKSPACE,
                    query="SELECT memoriesql.read_claim_candidates_v1(%s)",
                    payload=REQUEST,
                )
        with patch(projection, side_effect=PermissionError("private diagnostic")):
            self.assertEqual(
                read_core(
                    "claim_candidates",
                    canonical_json_bytes(REQUEST),
                    lambda: connection,
                    credential_sha256="f" * 64,
                    workspace_id=WORKSPACE,
                ),
                CLAIM_READ_UNAVAILABLE,
            )

    def test_host_requires_paired_agent_and_matching_workspace_before_read(
        self,
    ) -> None:
        host = MagicMock()
        host.config.workspace_id = WORKSPACE
        with patch("memoriesql.infrastructure.results_broker.server.os.lstat"):
            server = Server(host, MagicMock())
        for workspace, paired in ((UUID(int=99), True), (WORKSPACE, False)):
            host.paired_agent.return_value = paired
            header = decode_header(encode_header("claim_candidates", SECRET, workspace))
            with patch(
                "memoriesql.infrastructure.results_broker.server.read_core"
            ) as read:
                self.assertEqual(
                    server._dispatch(header, canonical_json_bytes(REQUEST)),
                    CLAIM_READ_UNAVAILABLE,
                )
                read.assert_not_called()
        with self.assertRaises(FrameError):
            encode_header("set_enrollment_claim_read", SECRET, WORKSPACE)

    def test_client_malformed_unsupported_and_old_host_refusals_are_identical(
        self,
    ) -> None:
        client = BrokerTransport(Path("/fictional/socket"), SECRET, WORKSPACE)
        valid_request = canonical_json_bytes(REQUEST)
        for reply in (
            UNAVAILABLE_REPLY,
            b"{}",
            b"\xff",
            canonical_json_bytes(AVAILABLE | {"extra": "hidden"}),
        ):
            with (
                self.subTest(reply=reply),
                patch.object(client, "_exchange", return_value=reply) as exchange,
            ):
                self.assertEqual(
                    client.read("claim_candidates", valid_request),
                    CLAIM_READ_UNAVAILABLE,
                )
                exchange.assert_called_once()
        with patch.object(
            client, "_exchange", return_value=canonical_json_bytes(AVAILABLE)
        ) as exchange:
            self.assertEqual(
                client.read("claim_candidates", b"{}"), CLAIM_READ_UNAVAILABLE
            )
            exchange.assert_not_called()
            self.assertEqual(
                client.read("claim_candidates", valid_request),
                canonical_json_bytes(AVAILABLE),
            )

    def test_owner_readback_and_compare_and_set_share_one_authenticated_command(
        self,
    ) -> None:
        connection = MagicMock()
        connection.info.transaction_status = TransactionStatus.IDLE
        authority = PostgresSourceEnrollment(
            connection, credential_sha256="f" * 64, workspace_id=WORKSPACE
        )
        for change, enabled, revision in (
            ({}, False, 0),
            ({"enabled": True, "expected_revision": 0}, True, 1),
            ({"enabled": False, "expected_revision": 1}, False, 2),
        ):
            request = SETTING | change
            result = {
                "contract_version": 1,
                "outcome": "configured",
                "enabled": enabled,
                "revision": revision,
            }
            connection.execute.return_value.fetchone.return_value = (result,)
            with patch.object(authority, "_begin") as begin:
                receipt = authority.configure_claim_read(
                    ConfigureEnrollmentClaimRead.model_validate(request)
                )
            self.assertEqual(receipt.model_dump(mode="json"), result)
            begin.assert_called_once()
            query, params = connection.execute.call_args.args
            self.assertEqual(
                query, "SELECT memoriesql.set_enrollment_claim_read_v1(%s)"
            )
            self.assertEqual(params[0].obj, request)
        for invalid_change in (
            {"enabled": None},
            {"expected_revision": 0},
            {"enabled": 1, "expected_revision": 0},
        ):
            with self.subTest(change=invalid_change), self.assertRaises(ValueError):
                ConfigureEnrollmentClaimRead.model_validate(SETTING | invalid_change)
        connection.execute.return_value.fetchone.return_value = (
            {"contract_version": 1, "outcome": "unavailable"},
        )
        with patch.object(authority, "_begin"), self.assertRaises(PermissionError):
            authority.configure_claim_read(
                ConfigureEnrollmentClaimRead.model_validate(SETTING)
            )

    def test_paired_cli_only_uses_socket_even_if_database_is_configured(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request.json"
            path.write_bytes(canonical_json_bytes(REQUEST))
            environment = {
                "MEMORIESQL_DATABASE_URL": "fixture://not-for-agent-use",
                "MEMORIESQL_LOCAL_CREDENTIAL": SECRET,
                "MEMORIESQL_WORKSPACE_ID": str(WORKSPACE),
            }
            for socket, expected in (
                ({}, CLAIM_READ_UNAVAILABLE),
                (
                    {"MEMORIESQL_RESULTS_SOCKET": "/fixture/socket"},
                    canonical_json_bytes(AVAILABLE),
                ),
            ):
                with (
                    patch.dict(os.environ, environment | socket, clear=True),
                    patch("memoriesql.cli.psycopg.connect", side_effect=AssertionError),
                    patch.object(
                        BrokerTransport,
                        "_exchange",
                        return_value=canonical_json_bytes(AVAILABLE),
                    ) as exchange,
                    redirect_stdout(io.StringIO()) as output,
                ):
                    code = main(
                        ["claim-candidates", "--request-file", str(path), "--json"]
                    )
                self.assertEqual(json.loads(output.getvalue()), json.loads(expected))
                self.assertEqual(code, 0 if socket else 2)
                self.assertEqual(exchange.call_count, int(bool(socket)))

    def test_owner_cli_uses_local_authority_and_preserves_absent_change_fields(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "setting.json"
            path.write_bytes(canonical_json_bytes(SETTING))
            connection = MagicMock()
            connection.__enter__.return_value = connection
            connection.info.transaction_status = TransactionStatus.IDLE
            receipt = {
                "contract_version": 1,
                "outcome": "configured",
                "enabled": False,
                "revision": 0,
            }
            connection.execute.return_value.fetchone.return_value = (receipt,)
            with (
                patch.dict(
                    os.environ,
                    {
                        "MEMORIESQL_DATABASE_URL": "fictional",
                        "MEMORIESQL_LOCAL_CREDENTIAL": SECRET,
                        "MEMORIESQL_WORKSPACE_ID": str(WORKSPACE),
                    },
                    clear=True,
                ),
                patch("memoriesql.cli.psycopg.connect", return_value=connection),
                patch.object(PostgresSourceEnrollment, "_begin"),
                patch.object(BrokerTransport, "_exchange", side_effect=AssertionError),
                redirect_stdout(io.StringIO()) as output,
            ):
                code = main(
                    ["sources", "claim-read", "--request-file", str(path), "--json"]
                )
            self.assertEqual(code, 0)
            self.assertEqual(
                json.loads(output.getvalue()),
                {"outcome": "available", "receipt": receipt},
            )
