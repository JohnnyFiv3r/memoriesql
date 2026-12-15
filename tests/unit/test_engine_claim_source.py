"""The trusted broker's complete group and private canonical query parameters."""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID

from psycopg.errors import InsufficientPrivilege
from pydantic import ValidationError

from memoriesql.application.engine_intake import (
    EngineClaimSourcePin,
    ResolveEngineClaimSource,
)
from memoriesql.infrastructure.postgres.engine_intake import PostgresEngineIntake


def ref(number: int) -> str:
    return str(UUID(int=number))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def witness() -> dict[str, Any]:
    return {
        "contract_version": 1,
        "run_ref": ref(1),
        "source_object_id": ref(2),
        "engine_workspace": "fictional",
        "engine_scope": "study",
        "engine_event_id": ref(3),
        "event_sha256": digest("é犬"),
        "chunks": [
            {"chunk_id": ref(4), "content_sha256": digest("é")},
            {"chunk_id": ref(5), "content_sha256": digest("犬")},
        ],
    }


class EnrolledEngineClaimSourceTests(unittest.TestCase):
    def test_opened_group_is_ordered_bounded_and_closed(self) -> None:
        data = witness()
        pins = data["chunks"]
        self.assertEqual(
            ResolveEngineClaimSource.model_validate(data).model_dump(mode="json"), data
        )
        reversed_group = ResolveEngineClaimSource.model_validate(
            data | {"chunks": pins[::-1]}
        )
        self.assertEqual(reversed_group.chunks[0].chunk_id, ref(5))
        all_pins = [
            {"chunk_id": ref(i), "content_sha256": digest("repeated")}
            for i in range(257)
        ]
        self.assertEqual(
            len(
                ResolveEngineClaimSource.model_validate(
                    data | {"chunks": all_pins[:256]}
                ).chunks
            ),
            256,
        )
        invalid: tuple[dict[str, object], ...] = (
            {"chunks": []},
            {"chunks": all_pins},
            {"chunks": pins + pins[:1]},
            {"chunks": [pins[0] | {"text": "é"}]},
            {"source_unit_id": ref(6)},
            {"event_sha256": "X" * 64},
            {"contract_version": True},
        )
        for changes in invalid:
            with self.subTest(fields=list(changes)), self.assertRaises(ValidationError):
                ResolveEngineClaimSource.model_validate(data | changes)

    def test_delivery_clock_includes_nonselected_dependencies_even_for_empty_pages(self) -> None:
        sql = (
            Path(__file__).resolve().parents[2]
            / "migrations/0069_enrolled_engine_claim_source.sql"
        ).read_text()
        # The production predicate must cover the complete sealed manifest, even
        # when the returned page contains no statement or source ref. A missing
        # event still contributes a NULL scope to the fail-closed clock test.
        closure, collect, check, release = (
            sql.index("PERFORM memoriesql.query_result_access_v1("),
            sql.index("SELECT array_agg(DISTINCT ev.access_scope_id) INTO scopes"),
            sql.index("checked_at := clock_timestamp()"),
            sql.index("RETURN pin;"),
        )
        self.assertLess(closure, collect)
        self.assertLess(collect, check)
        self.assertLess(check, release)
        self.assertIn("jsonb_array_elements(manifest)", sql[collect:check])
        self.assertIn("LEFT JOIN memoriesql.source_events", sql[collect:check])
        self.assertNotIn("row_count", sql[closure:check])
        for predicate in (
            "unnest(scopes)",
            "current_context_scope_time_authorized(s.scope_id,'read',checked_at) IS NOT TRUE",
            "current_context_scope_time_authorized(src.access_scope_id,'read',checked_at)",
            "result_ends<=checked_at",
        ):
            self.assertIn(predicate, sql[check:release])

    def test_adapter_uses_protected_frame_and_minimal_reply(self) -> None:
        connection = MagicMock()
        workspace = UUID(int=11)
        adapter = PostgresEngineIntake(
            connection, credential_sha256="a" * 64, workspace_id=workspace
        )
        request = ResolveEngineClaimSource.model_validate(witness())
        canonical = {
            "source_unit_id": ref(17),
            "content_sha256": digest("canonical unit encoding"),
            "default_known_at": "2026-11-30T00:00:00Z",
        }
        with patch(
            "memoriesql.infrastructure.postgres.engine_intake.relation_projection_frame"
        ) as framed:
            frame = framed.return_value.__enter__.return_value
            frame.execute.return_value.fetchone.return_value = (canonical,)
            self.assertEqual(
                adapter.resolve_claim_source(request),
                EngineClaimSourcePin.model_validate(canonical),
            )
            framed.assert_called_once_with(
                connection,
                credential_sha256="a" * 64,
                workspace_id=workspace,
                query_access=True,
            )
            sql, params = frame.execute.call_args.args
            self.assertEqual(
                sql, "SELECT memoriesql.resolve_enrolled_engine_claim_source_v1(%s)"
            )
            self.assertEqual(params[0].obj, witness())
            for answer in (
                None,
                (None,),
                (canonical | {"claim_id": ref(19)},),
                ({"source_unit_id": ref(17)},),
            ):
                frame.execute.return_value.fetchone.return_value = answer
                self.assertIsNone(adapter.resolve_claim_source(request))
            frame.execute.side_effect = InsufficientPrivilege(
                "internal database diagnostic"
            )
            self.assertIsNone(adapter.resolve_claim_source(request))
