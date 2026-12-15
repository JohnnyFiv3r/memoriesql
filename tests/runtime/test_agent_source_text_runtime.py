"""Agent source text view (read_source_text); execute only in an assigned DB slot.

Fictional data, no model or provider. A paired agent holding only
memory.inspect, memory.query and source.read reads exactly the unit text the
query exception serves, for refs delivered to it in the same run.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import unittest
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

import memoriesql.infrastructure.postgres.agent_sql_results as results_module
from memoriesql.application.agent_sql_results import remaining_after
from memoriesql.application.engine_intake import (
    BindEngineEventEvidence,
    EngineChunkEvidence,
    EngineChunkSpan,
)
from memoriesql.application.evidence_packages import SourceQualification
from memoriesql.application.investigation_contracts import SourceTextEntry
from memoriesql.application.logical_unit_materialization import LogicalEventDeclaration
from memoriesql.application.relation_lifecycle import InspectBeadRelations
from memoriesql.application.source_enrollment import (
    ConfigureEnrollmentClaimRead,
    EnrollExactSource,
    RevokeExactSource,
)
from memoriesql.infrastructure.postgres.agent_sql_results import PostgresAgentSqlResults
from memoriesql.infrastructure.postgres.authorization import PostgresAuthorizationPort
from memoriesql.infrastructure.postgres.engine_intake import (
    EngineIntakeBusy,
    PostgresEngineIntake,
)
from memoriesql.infrastructure.postgres.migration_runner import discover_migrations
from memoriesql.infrastructure.postgres.relation_lifecycle import (
    PostgresRelationLifecycle,
)
from memoriesql.infrastructure.postgres.relation_projection import (
    relation_projection_frame,
)
from memoriesql.infrastructure.postgres.source_enrollment import (
    PostgresSourceEnrollment,
)
from memoriesql.infrastructure.results_broker.readers import read_core

if TYPE_CHECKING:
    from tests.runtime import agent_relation_fixtures as relation_agents
    from tests.runtime import test_agent_sql_results as fixtures
    from tests.runtime.test_postgres_runtime import migrate
else:
    import agent_relation_fixtures as relation_agents
    import test_agent_sql_results as fixtures
    from test_postgres_runtime import migrate

AGENT = ["memory.inspect", "memory.query", "source.read"]
UNAVAILABLE = "engine evidence is unavailable"
UNAVAILABLE_ONLY = "^" + UNAVAILABLE + "$"
CONFLICT = "engine event evidence conflict"
INVALID_REQUEST = "invalid engine event evidence"
INVALID_SPAN = "invalid engine chunk span"
SPAN_MISMATCH = "engine chunk span does not match normalized source"
NOT_READ_COMMITTED = "engine evidence requires read committed"
SOURCES = (
    "SELECT ss.evidence_ref,u.source_unit_id,u.content_sha256,u.text_state,"
    "u.search_text FROM memory_v1.statement_sources ss "
    "JOIN memory_v1.source_units u ON u.source_unit_id=ss.source_unit_id "
    "ORDER BY ss.evidence_ref"
)
STATEMENT_CANDIDATES = """SELECT s.bead_id, s.bead_version_id, s.statement_id, s.text,
       ss.evidence_ref, ss.source_unit_id, ss.content_sha256
FROM memory_v1.statement_sources ss
JOIN memory_v1.statements s ON s.statement_id = ss.statement_id
WHERE ss.source_unit_id = $1 AND ss.content_sha256 = $2
ORDER BY s.statement_id"""
PROTECTED_KEYS = (
    "evidence_pin",
    "package",
    "part",
    "lineage",
    "native",
    "qualification",
    "bytes_base64",
    "required_characters",
    "byte_start",
    "inventory_sha256",
)
# A relation, its TOAST table and every index of either (the facts suite's own).
RELATIONS = (
    "SELECT array_agg(rel) FROM ("
    "SELECT %s::regclass::oid rel "
    "UNION SELECT reltoastrelid FROM pg_class WHERE oid=%s::regclass "
    "UNION SELECT indexrelid FROM pg_index WHERE indrelid IN ("
    "%s::regclass,(SELECT reltoastrelid FROM pg_class WHERE oid=%s::regclass))"
    ") r WHERE rel<>0"
)
PARTS = "memoriesql.evidence_package_parts"
# Query-path audit comes only from the owner-mode relation closure (a paired
# agent's checks write none), so these cases read as the owner over a
# workspace that holds an assessed relation.
AUDITED = {
    "test_source_text_audit_is_attributed_both_ways_and_charged_to_its_allowance",
    "test_entries_sharing_a_delivering_result_check_its_closure_once",
    "test_checkpoint_context_audit_is_checked_once_per_result_and_context",
}


def filler(key: str, size: int) -> str:
    """Exactly `size` bytes of fictional ASCII raw capture."""
    line = "Fictional RAW orchard capture " + key + ". "
    return (line * (size // len(line) + 1))[:size]


@unittest.skipUnless(
    os.environ.get("N1_TEST_DATABASE_URL"), "assigned disposable PostgreSQL required"
)
class AgentSourceTextRuntime(unittest.TestCase):
    TEXT = "Fictional normalized harvest: α pears in the orchard. " * 32
    RAW = "Fictional RAW harvest [alpha pears]; original captured bytes. " * 32
    WIDE = (
        "Fictional astral pears: "
        + "🍐" * 4100
        + " Fictional accented pears: "
        + "é" * 8200
        + " Fictional CJK pears: "
        + "中" * 5462
        + " End of the fictional wide harvest."
    )
    WIDE_RAW = "Fictional RAW wide harvest; original captured bytes. " * 320

    def setUp(self) -> None:
        self.r = fixtures.AgentSqlResults(methodName="runTest")
        self.addCleanup(self.r.doCleanups)
        self.r.setUp()
        self.db, self.fixture = self.r.db, self.r.fixture
        self.scope, scope_source = relation_agents.explicit_scope(self.db, self.fixture)
        self.normalized = self.r.normalized_bead(
            self.TEXT,
            "text-normalized",
            raw=self.RAW,
            source=scope_source,
            scope=self.scope,
        )
        self.wide = self.r.normalized_bead(
            "Fictional wide harvest of astral and accented pears.",
            "text-wide",
            raw=self.WIDE_RAW,
            source=scope_source,
            scope=self.scope,
            retained=self.WIDE,
        )
        with self.r.in_scope(self.scope):
            # Default fixture parts are identity (raw) packages: no agent text.
            self.identity = self.fixture.bead(
                "Fictional identity-captured pears.",
                key="text-identity",
                source=scope_source,
            )
        # An owner-private bead no paired agent can see.
        self.private = self.fixture.bead(
            "Fictional private orchard note.", key="text-private"
        )
        self.scope_source = scope_source
        if self._testMethodName in AUDITED:
            self.fixture.assertion()
        self.grant, self.agent = self.r.pair_agent(self.scope, AGENT, label="text")
        # The view's number is the next free one at landing: ask the installed
        # stream rather than hard-coding it.
        self.view_version = next(
            migration.version
            for migration in discover_migrations()
            if migration.name == "agent_source_text_view"
        )
        migrate(self.db, expected_current_version=43, target_version=self.view_version)

    # -- helpers ---------------------------------------------------------------

    def scalar(self, statement: str, values: tuple[Any, ...] = ()) -> Any:
        return self.r.h.scalar(statement, values)

    def unit_of(self, bead: UUID) -> str:
        unit = self.scalar(
            "SELECT e.evidence_source_unit_id::text FROM memoriesql.bead_semantic_statements s "
            "JOIN memoriesql.bead_semantic_statement_evidence e "
            "ON e.tenant_id=s.tenant_id AND e.statement_id=s.statement_id "
            "WHERE s.bead_id=%s ORDER BY e.evidence_source_unit_id LIMIT 1",
            (bead,),
        )
        self.assertIsNotNone(unit)
        return str(unit)

    def cited(
        self,
        run: dict[str, Any],
        *,
        secret: str | None = None,
        view: str = "historical",
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        """Deliver source refs the only way an agent can: a statement_sources query."""
        _, reply = self.r.query(
            run, SOURCES, page_size=50, secret=secret or self.agent, view=view
        )
        self.assertEqual(reply["outcome"], "available", reply)
        return reply, self.units_of(reply)

    def units_of(self, reply: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """The source refs a statement_sources page delivered, by unit."""
        self.assertFalse(reply["page"]["has_more"], reply)
        units: dict[str, dict[str, Any]] = {}
        for row in reply["page"]["rows"]:
            evidence, unit, digest, state, text = row["values"]
            units[unit] = {
                "source": {
                    "kind": "source",
                    "ref": evidence,
                    "unit_ref": unit,
                    "content_sha256": digest,
                },
                "text_state": state,
                "search_text": text,
            }
        return units

    def request(
        self,
        run: dict[str, Any],
        *entries: dict[str, Any],
        max_bytes: int = 65536,
        step: str | None = None,
    ) -> dict[str, Any]:
        return {
            "contract_version": 1,
            "run_ref": run["run_ref"],
            "step_key": step or str(uuid4()),
            "kind": "read_source_text",
            "entries": list(entries),
            "max_bytes": max_bytes,
            "cursor": None,
        }

    @staticmethod
    def entry(
        unit: dict[str, Any], start: int, end: int, origin: Any = None
    ) -> dict[str, Any]:
        return {"source": unit["source"], "start": start, "end": end, "origin": origin}

    def send(
        self,
        request: dict[str, Any],
        *,
        secret: str | None = None,
        control: Any = None,
    ) -> tuple[bytes, dict[str, Any]]:
        raw = self.r.service(secret or self.agent, control=control).handle(
            json.dumps(request).encode()
        )
        return raw, json.loads(raw)

    def available(self, raw: bytes, reply: dict[str, Any]) -> None:
        self.assertEqual(reply["outcome"], "available", reply)
        self.assertIsNone(reply.get("error"))
        self.assertNotIn("result", reply)
        row = self.db.execute(
            "SELECT d.state,d.outcome,d.charged_db_ms,d.charged_transport,"
            "x.result_id,x.content_digest,x.response_sha256,x.delivered_refs,"
            "a.content_bytes FROM memoriesql.query_deliveries d "
            "JOIN memoriesql.query_disclosures x USING(tenant_id,delivery_ref) "
            "JOIN memoriesql.query_steps s USING(tenant_id,run_ref,step_key) "
            "JOIN memoriesql.result_preparation_artifacts a "
            "ON a.tenant_id=s.tenant_id AND a.artifact_ref=s.helper_artifact_ref "
            "WHERE d.delivery_ref=%s",
            (reply["access_receipt_ref"],),
        ).fetchone()
        assert row is not None
        self.assertEqual(row[:2], ("settled", "available"))
        self.assertEqual(row[2], reply["work"]["charged_ms"])
        self.assertEqual(row[3], len(raw))
        self.assertIsNone(row[4])
        self.assertEqual(row[5], hashlib.sha256(bytes(row[8])).hexdigest())
        self.assertEqual(row[6], hashlib.sha256(raw).hexdigest())
        self.assertEqual(reply["visibility"]["new_refs"], [])
        self.assertEqual(reply["visibility"]["hydration_required"], [])
        self.assertEqual(
            set(row[7]),
            {
                json.dumps(
                    ref, ensure_ascii=True, sort_keys=True, separators=(",", ":")
                )
                for ref in reply["visibility"]["previous_refs"]
            },
        )
        self.no_protected_metadata(reply)

    def no_protected_metadata(self, reply: dict[str, Any]) -> None:
        text = json.dumps(reply)
        # A delivered ref's content_sha256 is the agent-visible unit digest the
        # query exception already served; a single-part package's part digest
        # equals it. Only that field of a delivered ref is exempt.
        for ref in reply.get("visibility", {}).get("previous_refs", []):
            self.assertEqual(
                ref["content_sha256"],
                self.scalar(
                    "SELECT content_hash FROM memoriesql.source_units "
                    "WHERE source_unit_id=%s",
                    (ref["unit_ref"],),
                ),
            )
            text = text.replace(
                '"content_sha256": "' + ref["content_sha256"] + '"',
                '"content_sha256": "delivered"',
            )
        for key in PROTECTED_KEYS:
            self.assertNotIn('"' + key + '"', text)
        for value in (self.RAW, self.WIDE_RAW):
            self.assertNotIn(json.dumps(value[:40])[1:-1], text)
        hidden = self.db.execute(
            "SELECT p.package_id::text,p.inventory_hash,pp.part_id::text,"
            "pp.inventory->>'content_sha256' FROM memoriesql.evidence_packages p "
            "JOIN memoriesql.evidence_package_parts pp USING(tenant_id,package_id)"
        ).fetchall()
        for row in hidden:
            for value in row:
                if value:
                    self.assertNotIn(value, text)

    def unavailable(self, reply: dict[str, Any]) -> None:
        self.assertEqual(
            (reply["outcome"], reply["error"]),
            ("unavailable", {"code": "unavailable"}),
            reply,
        )
        for field in ("source_text", "visibility", "result", "hydration", "inspection"):
            self.assertNotIn(field, reply)
        self.assertNotIn("unit_characters", json.dumps(reply))
        self.assertNotIn(self.TEXT[:40], json.dumps(reply))

    def disclosures(self) -> int:
        return int(self.scalar("SELECT count(*) FROM memoriesql.query_disclosures"))

    def revoke_source(self, bead: UUID) -> None:
        self.db.execute(
            "UPDATE memoriesql.protected_resources SET status='revoked',revoked_at=clock_timestamp() "
            "WHERE resource_kind='source' AND resource_id=("
            "SELECT e.source_object_id FROM memoriesql.beads b JOIN memoriesql.source_events e "
            "ON e.tenant_id=b.tenant_id AND e.event_id=b.event_id WHERE b.bead_id=%s)",
            (bead,),
        )

    def expire_results(self, run: dict[str, Any]) -> None:
        self.db.execute(
            "ALTER TABLE memoriesql.query_result_creations DISABLE TRIGGER "
            "query_result_creations_no_update"
        )
        try:
            self.db.execute(
                "UPDATE memoriesql.query_result_creations c SET "
                "created_at=x.at-interval '720 hours',expires_at=x.at "
                "FROM memoriesql.result_preparation_operations o,"
                "(SELECT clock_timestamp()-interval '1 second' AS at) x "
                "WHERE o.tenant_id=c.tenant_id AND o.operation_ref=c.operation_ref "
                "AND o.run_ref=%s",
                (run["run_ref"],),
            )
        finally:
            self.db.execute(
                "ALTER TABLE memoriesql.query_result_creations ENABLE TRIGGER "
                "query_result_creations_no_update"
            )

    # -- positive ----------------------------------------------------------------

    def test_agent_reads_exactly_the_query_exceptions_unit_text(self) -> None:
        # Cases 1, 4 and 7's path: query, statement_sources, read; section 6.
        run = self.r.start(self.agent)
        delivering, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        self.assertEqual(unit["text_state"], "available")
        served = unit["search_text"]
        self.assertTrue(served.startswith("Fictional normalized"))
        raw, reply = self.send(self.request(run, self.entry(unit, 30, 90)))
        self.available(raw, reply)
        (piece,) = reply["source_text"]["slices"]
        self.assertEqual(piece["source"], unit["source"])
        self.assertEqual(piece["text_state"], "available")
        self.assertEqual(piece["text"], served[30:90])
        self.assertIn("α", piece["text"])
        self.assertEqual(piece["unit_characters"], len(served))
        self.assertEqual(
            piece["returned_sha256"], hashlib.sha256(served[30:90].encode()).hexdigest()
        )
        self.assertEqual(
            piece["frame"],
            {
                "known_at": run["default_known_at"],
                "view": "historical",
            },
        )
        version = self.scalar(
            "SELECT p.declaration->>'normalization_policy_version' "
            "FROM memoriesql.logical_unit_materializations m JOIN memoriesql.evidence_packages p "
            "USING(tenant_id,package_id) WHERE m.source_unit_id=%s",
            (unit["source"]["unit_ref"],),
        )
        self.assertIn(
            "normalized_projection:" + version,
            reply["source_text"]["source_text_labels"],
        )
        self.assertTrue(reply["source_text"]["selection_complete"])
        self.assertEqual(reply["visibility"]["previous_refs"], [unit["source"]])
        (basis,) = reply["access_bases"]
        self.assertEqual(basis["context"], {"kind": "standalone"})
        self.assertEqual(basis["end_condition"], "standalone_expiry")
        self.assertEqual(basis["valid_until"], delivering["result"]["expires_at"])

    def test_two_sources_from_two_frames_keep_their_own_frames(self) -> None:
        # Case 2: one artifact, request order, per-slice frames.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        resolved, again = self.cited(run, view="resolved")
        text, wide = (
            units[self.unit_of(self.normalized)],
            units[self.unit_of(self.wide)],
        )
        origin = {
            "result": {
                key: resolved["result"][key] for key in ("result_id", "content_digest")
            },
            "access": {"kind": "standalone"},
        }
        raw, reply = self.send(
            self.request(
                run,
                self.entry(wide, 0, 10),
                self.entry(again[text["source"]["unit_ref"]], 0, 10, origin),
            )
        )
        self.available(raw, reply)
        first, second = reply["source_text"]["slices"]
        self.assertEqual(first["source"], wide["source"])
        self.assertEqual(first["frame"]["view"], "historical")
        self.assertEqual(second["frame"]["view"], "resolved")
        self.assertEqual(second["text"], text["search_text"][:10])
        self.assertEqual(
            self.scalar(
                "SELECT count(DISTINCT helper_artifact_ref) FROM memoriesql.query_steps "
                "WHERE kind='read_source_text'"
            ),
            1,
        )

    def test_successive_intervals_page_the_whole_served_text(self) -> None:
        # Case 3: concatenation equals SQL search_text; unit_characters bounds it.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        served = unit["search_text"]
        pieces: list[str] = []
        for start in range(0, len(served), 700):
            raw, reply = self.send(
                self.request(
                    run, self.entry(unit, start, min(start + 700, len(served)))
                )
            )
            self.available(raw, reply)
            (piece,) = reply["source_text"]["slices"]
            self.assertEqual(piece["unit_characters"], len(served))
            pieces.append(piece["text"])
        self.assertEqual("".join(pieces), served)

    def test_exact_replay_charges_canonically_and_never_reprepares(self) -> None:
        # Case 5.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        request = self.request(
            run, self.entry(units[self.unit_of(self.normalized)], 0, 40)
        )
        raw, first = self.send(request)
        self.available(raw, first)
        artifacts = self.scalar(
            "SELECT count(*) FROM memoriesql.result_preparation_artifacts"
        )
        trace: list[str] = []

        class Traced(psycopg.Connection[Any]):
            def execute(self, *args: Any, **kwargs: Any) -> Any:
                trace.append(str(args[0]))
                return super().execute(*args, **kwargs)

        def control() -> psycopg.Connection[Any]:
            return Traced.connect(
                make_conninfo(self.fixture.admin, dbname=self.fixture.database),
                autocommit=True,
            )

        raw, again = self.send(request, control=control)
        self.available(raw, again)
        self.assertEqual(again["source_text"], first["source_text"])
        self.assertEqual(again["receipt_ref"], first["receipt_ref"])
        self.assertNotEqual(again["access_receipt_ref"], first["access_receipt_ref"])
        self.assertEqual(
            again["remaining"]["accesses"], first["remaining"]["accesses"] - 1
        )
        self.assertEqual(
            again["remaining"],
            remaining_after(
                first["remaining"],
                db_ms=again["work"]["charged_ms"],
                transport_bytes=len(raw),
            ),
        )
        for function in (
            "prepare_query_helper_v1",
            "reserve_result_preparation_v1",
            "seal_result_preparation_v1",
        ):
            self.assertFalse(
                any(s.startswith("SELECT memoriesql." + function + "(") for s in trace),
                function,
            )
        self.assertEqual(
            self.scalar("SELECT count(*) FROM memoriesql.result_preparation_artifacts"),
            artifacts,
        )

    def test_lost_commit_ack_replays_the_original_reading(self) -> None:
        # Case 6.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        request = self.request(
            run, self.entry(units[self.unit_of(self.normalized)], 0, 40)
        )
        lost: list[int] = []

        class LostAck(psycopg.Connection[Any]):
            recorded = False

            def execute(self, *args: Any, **kwargs: Any) -> Any:
                result = super().execute(*args, **kwargs)
                if str(args[0]).startswith(
                    "SELECT memoriesql.record_query_helper_disclosure_v1("
                ):
                    self.recorded = True
                return result

            @contextmanager
            def transaction(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
                with super().transaction(*args, **kwargs) as transaction:
                    yield transaction
                if self.recorded and not lost:
                    lost.append(self.info.backend_pid)
                    raise psycopg.OperationalError(
                        "fictional lost commit acknowledgement"
                    )

        def control() -> psycopg.Connection[Any]:
            return LostAck.connect(
                make_conninfo(self.fixture.admin, dbname=self.fixture.database),
                autocommit=True,
            )

        _, pending = self.send(request, control=control)
        self.assertEqual(
            (pending["outcome"], pending["error"]),
            ("settlement_pending", {"code": "settlement"}),
        )
        self.assertNotIn("source_text", pending)
        original = self.db.execute(
            "SELECT artifact_ref,artifact_sha256 FROM memoriesql.result_preparation_artifacts "
            "ORDER BY artifact_ref"
        ).fetchall()
        raw, replay = self.send(request)
        self.available(raw, replay)
        self.assertEqual(replay["receipt_ref"], pending["receipt_ref"])
        self.assertEqual(
            self.db.execute(
                "SELECT artifact_ref,artifact_sha256 FROM memoriesql.result_preparation_artifacts "
                "ORDER BY artifact_ref"
            ).fetchall(),
            original,
        )

    # -- refusals and non-disclosure ----------------------------------------------

    def test_only_refs_this_run_received_are_readable(self) -> None:
        # Cases 8, 9, 10, 13, 22 and 34: one unavailable shape, nothing disclosed.
        run = self.r.start(self.agent)
        _, observations = self.r.query(
            run,
            "SELECT o.bead_id FROM memory_v1.observations o ORDER BY o.bead_id",
            secret=self.agent,
            page_size=50,
        )
        _, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        owner = self.r.start()
        _, owner_units = self.cited(owner, secret=self.fixture.secret_hash)
        private = owner_units[self.unit_of(self.private)]
        # A workspace holds at most two open runs: every other run is closed
        # once it has served its part.
        self.r.close(owner, self.fixture.secret_hash)
        before = self.disclosures()
        fabricated = {
            "kind": "source",
            "ref": str(uuid4()),
            "unit_ref": unit["source"]["unit_ref"],
            "content_sha256": unit["source"]["content_sha256"],
        }
        wrong_hash = dict(unit["source"], content_sha256="0" * 64)
        not_delivering = {
            "result": {
                key: observations["result"][key]
                for key in ("result_id", "content_digest")
            },
            "access": {"kind": "standalone"},
        }
        refusals = []
        # Delivered to this agent, but read in another run; and the agent's ref
        # read by the owner in a run that never received it.
        for secret in (self.agent, self.fixture.secret_hash):
            other = self.r.start(secret)
            _, reply = self.send(
                self.request(other, self.entry(unit, 0, 4)), secret=secret
            )
            self.unavailable(reply)
            refusals.append(reply)
            self.r.close(other, secret)
        for entries, secret, target in (
            # Never delivered: a ref built from a unit and hash, not received.
            (
                [{"source": fabricated, "start": 0, "end": 4, "origin": None}],
                self.agent,
                run,
            ),
            # The delivered value's content hash, changed.
            (
                [{"source": wrong_hash, "start": 0, "end": 4, "origin": None}],
                self.agent,
                run,
            ),
            # Delivered to another principal only (owner-private bead).
            ([self.entry(private, 0, 4)], self.agent, run),
            # An explicit origin whose result did not deliver this ref.
            ([self.entry(unit, 0, 4, not_delivering)], self.agent, run),
            # One undelivered entry withholds the whole reply.
            (
                [
                    self.entry(unit, 0, 4),
                    {"source": fabricated, "start": 0, "end": 4, "origin": None},
                ],
                self.agent,
                run,
            ),
        ):
            _, reply = self.send(self.request(target, *entries), secret=secret)
            self.unavailable(reply)
            refusals.append(reply)
        self.assertEqual(len({frozenset(reply) for reply in refusals}), 1)
        self.assertEqual(self.disclosures(), before)

    def test_revocation_precedes_offsets_and_blocks_exact_replay(self) -> None:
        # Cases 11, 12 and 26.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        request = self.request(run, self.entry(unit, 0, 40))
        raw, first = self.send(request)
        self.available(raw, first)
        before = self.disclosures()
        self.revoke_source(self.normalized)
        _, replay = self.send(request)
        _, offsets = self.send(self.request(run, self.entry(unit, 10**6, 10**6 + 4)))
        _, missing = self.send(
            self.request(
                run,
                {
                    "source": dict(unit["source"], ref=str(uuid4())),
                    "start": 0,
                    "end": 4,
                    "origin": None,
                },
            )
        )
        for reply in (replay, offsets, missing):
            self.unavailable(reply)
            self.assertEqual(set(reply), set(missing))
        self.assertEqual(self.disclosures(), before)

    def test_authority_is_the_full_source_text_predicate_now(self) -> None:
        # Cases 17 and 18: losing source.read refuses; raw authority never widens.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        owner = self.r.start()
        _, owner_units = self.cited(owner, secret=self.fixture.secret_hash)
        raw, owners = self.send(
            self.request(
                owner, self.entry(owner_units[unit["source"]["unit_ref"]], 0, 40)
            ),
            secret=self.fixture.secret_hash,
        )
        self.available(raw, owners)
        raw, agents = self.send(self.request(run, self.entry(unit, 0, 40)))
        self.available(raw, agents)
        for field in ("text", "unit_characters", "returned_sha256", "text_state"):
            self.assertEqual(
                owners["source_text"]["slices"][0][field],
                agents["source_text"]["slices"][0][field],
            )
        self.assertEqual(set(owners), set(agents))
        self.assertEqual(
            set(owners["source_text"]["slices"][0]),
            set(agents["source_text"]["slices"][0]),
        )
        with self.db.transaction():
            self.fixture.begin()
            self.db.execute(
                "SELECT memoriesql.revise_pairing_grant(%s,1,%s,%s,'active',%s,%s,%s)",
                (
                    self.grant,
                    ["memory.inspect", "memory.query"],
                    [self.scope],
                    self.fixture.now,
                    self.fixture.now + timedelta(hours=1),
                    self.fixture.now,
                ),
            )
        _, reply = self.send(self.request(run, self.entry(unit, 0, 40)))
        self.unavailable(reply)

    def test_request_bounds_and_content_byte_limits(self) -> None:
        # Cases 19, 20 and 31.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit, wide = (
            units[self.unit_of(self.normalized)],
            units[self.unit_of(self.wide)],
        )
        served = wide["search_text"]
        astral, accented = served.index("🍐"), served.index("é")
        cjk = served.index("中")
        # Each at exactly 16384 UTF-8 bytes; the CJK one starts on an ASCII space.
        for start, end in (
            (astral, astral + 4096),
            (accented, accented + 8192),
            (cjk - 1, cjk + 5461),
        ):
            raw, reply = self.send(self.request(run, self.entry(wide, start, end)))
            self.available(raw, reply)
            self.assertEqual(
                len(reply["source_text"]["slices"][0]["text"].encode()), 16384
            )
        before = self.disclosures()
        for entries, max_bytes, expected in (
            (
                [self.entry(wide, astral, astral + 4097)],
                65536,
                ("invalid_request", "binding"),
            ),
            (
                [self.entry(wide, accented - 1, accented + 8192)],
                65536,
                ("invalid_request", "binding"),
            ),
            (
                [self.entry(wide, cjk - 2, cjk + 5461)],
                65536,
                ("invalid_request", "binding"),
            ),
            (
                [self.entry(unit, 0, len(unit["search_text"]) + 1)],
                65536,
                ("invalid_request", "binding"),
            ),
            ([self.entry(unit, 0, 40)], 39, ("budget_exhausted", "storage")),
        ):
            _, reply = self.send(self.request(run, *entries, max_bytes=max_bytes))
            self.assertEqual(
                (reply["outcome"], reply["error"]["code"]), expected, reply
            )
            self.assertNotIn("source_text", reply)
        # One available slice larger than the whole-reply cap: transport refusal.
        with patch.object(results_module, "MAX_RESPONSE_BYTES", 2048):
            _, reply = self.send(
                self.request(run, self.entry(wide, astral, astral + 1000))
            )
        self.assertEqual(
            (reply["outcome"], reply["error"]),
            ("budget_exhausted", {"code": "transport"}),
        )
        self.assertEqual(self.disclosures(), before)

    def test_identity_packages_are_unsupported_and_never_measured(self) -> None:
        # Cases 27 and 45 (N-5).
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        identity, text = (
            units[self.unit_of(self.identity)],
            units[self.unit_of(self.normalized)],
        )
        self.assertEqual(
            (identity["text_state"], identity["search_text"]), ("unsupported", None)
        )
        # Exactly the shown slice's bytes: measuring the unsupported entry at
        # all would exceed it.
        budget = len(text["search_text"][:40].encode())
        replies = []
        for start, end in ((0, 4), (10**6, 10**6 + 16384)):
            raw, reply = self.send(
                self.request(
                    run,
                    self.entry(identity, start, end),
                    self.entry(text, 0, 40),
                    max_bytes=budget,
                )
            )
            self.available(raw, reply)
            hidden, shown = reply["source_text"]["slices"]
            self.assertEqual(
                {
                    k: hidden[k]
                    for k in (
                        "text_state",
                        "unit_characters",
                        "text",
                        "returned_sha256",
                    )
                },
                {
                    "text_state": "unsupported",
                    "unit_characters": None,
                    "text": None,
                    "returned_sha256": None,
                },
            )
            self.assertEqual(shown["text"], text["search_text"][:40])
            self.assertFalse(reply["source_text"]["selection_complete"])
            replies.append(reply)
        for reply in replies:
            for slice_ in reply["source_text"]["slices"]:
                slice_.pop("start")
                slice_.pop("end")
        self.assertEqual(replies[0]["source_text"], replies[1]["source_text"])

    def test_a_newer_representation_is_never_read(self) -> None:
        # Case 23 (decision 2): only the pinned package's text is served.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        source = self.scalar(
            "SELECT e.source_object_id FROM memoriesql.beads b JOIN memoriesql.source_events e "
            "ON e.tenant_id=b.tenant_id AND e.event_id=b.event_id WHERE b.bead_id=%s",
            (self.normalized,),
        )
        self.r.newer_representation(
            "Fictional NEWER representation text.",
            "text-normalized",
            source,
            self.scope,
        )
        raw, reply = self.send(self.request(run, self.entry(unit, 0, 40)))
        self.available(raw, reply)
        self.assertEqual(
            reply["source_text"]["slices"][0]["text"], unit["search_text"][:40]
        )
        self.assertNotIn("NEWER", json.dumps(reply))

    def test_run_expiry_expired_results_and_checkpoint_origins(self) -> None:
        # Cases 24, 32 and 34 (a checkpoint origin that delivered nothing here).
        run = self.r.start(self.agent)
        delivering, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        checkpoint = {
            "result": {
                key: delivering["result"][key]
                for key in ("result_id", "content_digest")
            },
            "access": {
                "kind": "checkpoint",
                "checkpoint_id": str(uuid4()),
                "manifest_digest": "c" * 64,
                "root": {
                    key: delivering["result"][key]
                    for key in ("result_id", "content_digest")
                },
                "basis": {"kind": "automatic"},
            },
        }
        _, reply = self.send(self.request(run, self.entry(unit, 0, 4, checkpoint)))
        self.unavailable(reply)
        self.expire_results(run)
        _, reply = self.send(self.request(run, self.entry(unit, 0, 4)))
        self.unavailable(reply)
        self.r.age(run["run_ref"], timedelta(minutes=31), results=False)
        _, reply = self.send(self.request(run, self.entry(unit, 0, 4)))
        self.assertEqual(
            (reply["outcome"], reply["error"]), ("budget_exhausted", {"code": "time"})
        )

    def test_losing_any_dependency_of_the_delivering_result_refuses_all(self) -> None:
        # Case 35: whole-closure recheck, no salvage of an unaffected source.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        self.revoke_source(self.identity)
        _, reply = self.send(self.request(run, self.entry(unit, 0, 40)))
        self.unavailable(reply)

    def test_cursor_and_step_bindings(self) -> None:
        # Cases 25, 38 and 39.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit, wide = (
            units[self.unit_of(self.normalized)],
            units[self.unit_of(self.wide)],
        )
        request = self.request(run, self.entry(unit, 0, 40), self.entry(wide, 0, 40))
        # A one-slice reply is about 1.8-2 KiB; the second slice adds well over
        # 400 bytes (slice, ref, basis), a cursor far less.
        single = max(
            len(self.send(self.request(run, self.entry(each, 0, 40)))[0])
            for each in (unit, wide)
        )
        with patch.object(results_module, "MAX_RESPONSE_BYTES", single + 400):
            raw, first = self.send(request)
            self.available(raw, first)
            self.assertTrue(first["has_more"], first)
            cursor = first["next_cursor"]
            raw, page = self.send(dict(request, step_key=str(uuid4()), cursor=cursor))
            self.available(raw, page)
            self.assertEqual(page["source_text"]["slices"][0]["source"], wide["source"])
            _, changed = self.send(
                dict(request, step_key=str(uuid4()), cursor=cursor, max_bytes=65535)
            )
            self.assertEqual(
                (changed["outcome"], changed["error"]),
                ("invalid_request", {"code": "binding"}),
            )
            _, tampered = self.send(
                dict(request, step_key=str(uuid4()), cursor=str(uuid4()))
            )
            self.assertEqual(
                (tampered["outcome"], tampered["error"]),
                ("invalid_request", {"code": "cursor"}),
            )
        _, conflict = self.send(dict(request, entries=[self.entry(unit, 0, 41)]))
        self.assertEqual(
            (conflict["outcome"], conflict["error"]),
            ("idempotency_conflict", {"code": "idempotency"}),
        )

    def test_server_cancellation_rolls_back_and_cleanup_releases_everything(
        self,
    ) -> None:
        # Cases 40 and 41.
        run = self.r.start(self.agent)
        delivering, units = self.cited(run)
        request = self.request(
            run, self.entry(units[self.unit_of(self.normalized)], 0, 40)
        )
        fired: list[str] = []

        class CancelAfterRecord(psycopg.Connection[Any]):
            def execute(self, *args: Any, **kwargs: Any) -> Any:
                result = super().execute(*args, **kwargs)
                if (
                    not fired
                    and "SELECT memoriesql.record_query_helper_disclosure_v1("
                    in str(args[0])
                ):
                    fired.append("statement")
                    super().execute("SET LOCAL statement_timeout='100ms'")
                    super().execute("SELECT pg_sleep(1)")
                return result

        def control() -> psycopg.Connection[Any]:
            return CancelAfterRecord.connect(
                make_conninfo(self.fixture.admin, dbname=self.fixture.database),
                autocommit=True,
            )

        before = self.disclosures()
        _, cancelled = self.send(request, control=control)
        self.assertEqual(fired, ["statement"])
        self.assertEqual(
            (cancelled["outcome"], cancelled["error"]),
            ("budget_exhausted", {"code": "time"}),
        )
        self.assertEqual(self.disclosures(), before)
        raw, fresh = self.send(dict(request, step_key=str(uuid4())))
        self.available(raw, fresh)
        self.r.age(run["run_ref"], timedelta(minutes=31), results=False)
        cleanup = json.loads(self.r.service().cleanup_expired())
        self.assertEqual(cleanup["outcome"], "available", cleanup)
        for table in ("query_helper_cursors", "query_visible_refs"):
            self.assertEqual(
                self.scalar("SELECT count(*) FROM memoriesql." + table), 0, table
            )
        self.assertEqual(
            self.scalar(
                "SELECT count(*) FROM memoriesql.query_steps WHERE purged_at IS NULL"
            ),
            0,
        )
        # Only the delivering query's saved result remains, until its own
        # 720-hour expiry: its disclosure, its artifact and its sealed operation.
        result = delivering["result"]["result_id"]
        self.assertEqual(
            self.db.execute(
                "SELECT result_id::text FROM memoriesql.query_disclosures"
            ).fetchall(),
            [(result,)],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT artifact_ref::text FROM memoriesql.result_preparation_artifacts"
            ).fetchall(),
            [(result,)],
        )
        self.assertEqual(
            self.scalar(
                "SELECT count(*) FROM memoriesql.result_preparation_operations o "
                "WHERE (o.state<>'discarded' OR o.allocation_bytes<>8192) "
                "AND NOT EXISTS(SELECT 1 FROM memoriesql.query_result_creations c "
                "WHERE c.tenant_id=o.tenant_id AND c.operation_ref=o.operation_ref "
                "AND c.result_id=%s)",
                (result,),
            ),
            0,
        )

    # -- fixtures for package shapes and other workspaces --------------------------

    @contextmanager
    def tampering(self) -> Iterator[None]:
        """Fixture-only edits of rows the product never mutates (triggers off)."""
        with self.db.transaction():
            self.db.execute("SET LOCAL session_replication_role=replica")
            yield

    def qualified_bead(self, text: str, key: str) -> UUID:
        """A producer-normalized bead whose package declares an exclusion.

        Materialization refuses a package with declared unresolved coverage, so
        a cited unit never carries one; its label is the population's own code.
        """
        original = self.fixture.create
        qualification = SourceQualification(
            qualification_ref="orchard.fictional-qualification.v1",
            boundary="qualified_native_unit",
            boundary_basis="Explicit fictional unit-end record.",
            physical_records="complete",
            topology="unknown",
            normalized_input="complete",
            source_completeness="producer_attested",
            exclusions=("orchard.attachments",),
        )

        def create(parts: Any, **updates: Any) -> Any:
            return original(parts, **(updates | {"qualification": qualification}))

        with patch.object(self.fixture, "create", create):
            return self.r.normalized_bead(
                text, key, raw=self.RAW, source=self.scope_source, scope=self.scope
            )

    def mixed_bead(self, text: str, key: str) -> UUID:
        """One unit whose package holds a normalized part and an identity part."""
        fixture = self.fixture
        original_part, original_create = fixture.part, fixture.create
        original_append = fixture.append
        tail: list[Any] = []

        def part(content: str, *args: Any, **kwargs: Any) -> Any:
            head = original_part(content, *args, **kwargs)
            tail.append(original_part("Fictional mixed identity tail.", 1))
            return head

        part.__module__ = original_part.__module__

        def create(parts: Any, **updates: Any) -> Any:
            (head,) = parts
            tail[0] = tail[0].model_copy(
                update={
                    "component_key": head.component_key,
                    "component_offset": len(head.content),
                }
            )
            return original_create((head, tail[0]), **updates)

        def append(package: Any, item: Any, key: str | None = None) -> Any:
            result = original_append(package, item, key)
            if tail and item.ordinal == 0:
                original_append(package, tail[0])
            return result

        with (
            patch.object(fixture, "part", part),
            patch.object(fixture, "create", create),
            patch.object(fixture, "append", append),
        ):
            return self.r.normalized_bead(
                text, key, raw=self.RAW, source=self.scope_source, scope=self.scope
            )

    def repoint(self, unit: str, package: UUID) -> None:
        """Bind a unit to another sealed package (fixture tamper of an immutable pin)."""
        with self.tampering():
            self.db.execute(
                "UPDATE memoriesql.logical_unit_materializations m SET package_id=p.package_id,"
                "package_pin=m.package_pin||jsonb_build_object('inventory_sha256',p.inventory_hash) "
                "FROM memoriesql.evidence_packages p WHERE p.package_id=%s AND m.source_unit_id=%s",
                (package, unit),
            )

    def elsewhere(self) -> PostgresAgentSqlResults:
        """The same owner, authenticated into a second workspace of the tenant."""
        fixture, workspace, scope, policy = self.fixture, uuid4(), uuid4(), uuid4()
        tenant, user, principal, now = (
            fixture.tenant,
            fixture.user,
            fixture.principal,
            fixture.now,
        )
        rows = (
            ("workspaces", (tenant, workspace, "personal_local", user, "active", now)),
            (
                "workspace_memberships",
                (
                    tenant,
                    workspace,
                    principal,
                    "personal_owner",
                    "active",
                    1,
                    now,
                    now,
                    None,
                ),
            ),
            (
                "access_scopes",
                (
                    tenant,
                    workspace,
                    scope,
                    user,
                    "owner_private",
                    policy,
                    "active",
                    now,
                ),
            ),
            (
                "access_policy_revisions",
                (
                    tenant,
                    workspace,
                    scope,
                    policy,
                    1,
                    "owner_private",
                    user,
                    "Fictional second workspace",
                    principal,
                    now,
                ),
            ),
        )
        with self.db.transaction():
            for table, values in rows:
                self.db.execute(
                    sql.SQL("INSERT INTO memoriesql.{} VALUES ({})").format(
                        sql.Identifier(table),
                        sql.SQL(",").join(sql.Placeholder() for _ in values),
                    ),
                    values,
                )
        return PostgresAgentSqlResults(
            control_factory=self.fixture.connection,
            reader_factory=self.r.reader_connection,
            authority_profile=self.r.profile,
            credential_sha256=self.fixture.secret_hash,
            workspace_id=workspace,
        )

    # -- package shapes, pins, withdrawal, workspaces, refusal shape -------------

    def test_a_mixed_package_is_unsupported(self) -> None:
        # Case 28: identity plus producer-normalized parts serve no text.
        mixed = self.mixed_bead("Fictional mixed harvest of pears.", "text-mixed")
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(mixed)]
        self.assertEqual(
            (unit["text_state"], unit["search_text"]), ("unsupported", None)
        )
        raw, reply = self.send(self.request(run, self.entry(unit, 0, 4)))
        self.available(raw, reply)
        (piece,) = reply["source_text"]["slices"]
        self.assertEqual(
            (piece["text_state"], piece["text"], piece["unit_characters"]),
            ("unsupported", None, None),
        )
        self.assertEqual(reply["source_text"]["source_text_labels"], [])
        self.assertNotIn("identity tail", json.dumps(reply))

    def test_retained_unit_text_is_served_without_a_projection_label(self) -> None:
        # Case 29 (fixture tamper: retained text exists only on units older than
        # materialization; 0037 serves it first when present). A materialized
        # logical unit may not hold it, so this test's own database drops that
        # check before the edit.
        unit_ref = self.unit_of(self.identity)
        retained = "Fictional retained unit text: pears, α and 🍐."
        with self.tampering():
            self.db.execute(
                "ALTER TABLE memoriesql.source_units "
                "DROP CONSTRAINT source_units_kind_supported"
            )
            self.db.execute(
                "UPDATE memoriesql.source_units SET content_text=%s WHERE source_unit_id=%s",
                (retained, unit_ref),
            )
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[unit_ref]
        self.assertEqual(
            (unit["text_state"], unit["search_text"]), ("available", retained)
        )
        raw, reply = self.send(self.request(run, self.entry(unit, 0, len(retained))))
        self.available(raw, reply)
        self.assertEqual(reply["source_text"]["slices"][0]["text"], retained)
        self.assertEqual(reply["source_text"]["source_text_labels"], [])

    def test_declared_coverage_limits_are_labelled(self) -> None:
        # Case 30.
        qualified = self.qualified_bead(
            "Fictional qualified harvest of pears.", "text-qualified"
        )
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(qualified)]
        raw, reply = self.send(self.request(run, self.entry(unit, 0, 10)))
        self.available(raw, reply)
        labels = reply["source_text"]["source_text_labels"]
        self.assertEqual(
            labels,
            [
                "normalized_projection:orchard.normalization.v1",
                "package_exclusion:orchard.attachments",
            ],
        )
        self.assertFalse(
            any("raw" in label or "sanitized" in label for label in labels)
        )

    def test_a_changed_package_pin_after_delivery_refuses_the_whole_reply(self) -> None:
        # Case 23 (fixture tamper: materialization pins are immutable in product).
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        request = self.request(run, self.entry(unit, 0, 40))
        raw, first = self.send(request)
        self.available(raw, first)
        newer = self.r.newer_representation(
            "Fictional NEWER pinned representation.",
            "text-normalized",
            self.scope_source,
            self.scope,
        )
        self.repoint(unit["source"]["unit_ref"], newer.package_id)
        before = self.disclosures()
        _, fresh = self.send(self.request(run, self.entry(unit, 0, 40)))
        _, replay = self.send(request)
        for reply in (fresh, replay):
            self.unavailable(reply)
            self.assertNotIn("NEWER", json.dumps(reply))
        self.assertEqual(self.disclosures(), before)

    def test_withdrawal_after_delivery_refuses_reads_and_replays(self) -> None:
        # Case 36 (withdrawal of the cited source).
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(self.wide)]
        request = self.request(run, self.entry(unit, 0, 16))
        raw, first = self.send(request)
        self.available(raw, first)
        self.revoke_source(self.wide)
        _, replay = self.send(request)
        _, fresh = self.send(self.request(run, self.entry(unit, 0, 16)))
        for reply in (replay, fresh):
            self.unavailable(reply)

    def test_another_workspace_never_reads_this_workspaces_refs(self) -> None:
        # Case 37 (workspace): refs and runs are bound to their workspace.
        run = self.r.start()
        _, units = self.cited(run, secret=self.fixture.secret_hash)
        unit = units[self.unit_of(self.normalized)]
        raw, here = self.send(
            self.request(run, self.entry(unit, 0, 8)), secret=self.fixture.secret_hash
        )
        self.available(raw, here)
        elsewhere = self.elsewhere()
        started = json.loads(elsewhere.start_run())
        self.assertEqual(started["outcome"], "available", started)
        other = started["run"]
        replies = [
            json.loads(
                elsewhere.handle(
                    json.dumps(self.request(other, self.entry(unit, 0, 8))).encode()
                )
            ),
            json.loads(
                elsewhere.handle(
                    json.dumps(self.request(run, self.entry(unit, 0, 8))).encode()
                )
            ),
        ]
        for reply in replies:
            self.assertEqual(reply["outcome"], "unavailable", reply)
            self.assertNotIn("source_text", reply)
            self.assertNotIn(self.TEXT[:20], json.dumps(reply))
        # The other workspace's run is refused at admission, exactly as an
        # unknown run is: decided before any data lookup.
        unknown = dict(run, run_ref=str(uuid4()))
        standard = json.loads(
            elsewhere.handle(
                json.dumps(self.request(unknown, self.entry(unit, 0, 8))).encode()
            )
        )
        self.assertEqual(set(replies[1]), set(standard))
        self.assertEqual(
            (replies[1]["outcome"], replies[1]["error"]),
            (standard["outcome"], standard["error"]),
        )

    def test_every_refusal_cause_has_one_shape(self) -> None:
        # Case 44: one unavailable shape, no unit_characters, charged as sent.
        run = self.r.start(self.agent)
        _, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        owner = self.r.start()
        _, owner_units = self.cited(owner, secret=self.fixture.secret_hash)
        private = owner_units[self.unit_of(self.private)]
        # A workspace holds at most two open runs: every other run is closed
        # once it has served its part.
        self.r.close(owner, self.fixture.secret_hash)
        elsewhere = self.elsewhere()
        other = json.loads(elsewhere.start_run())["run"]
        refusals: list[tuple[str, bytes, dict[str, Any]]] = []

        def refuse(
            cause: str, request: dict[str, Any], secret: str | None = None
        ) -> None:
            raw, reply = self.send(request, secret=secret)
            refusals.append((cause, raw, reply))

        missing = dict(unit["source"], ref=str(uuid4()))
        refuse(
            "missing",
            self.request(
                run, {"source": missing, "start": 0, "end": 4, "origin": None}
            ),
        )
        refuse(
            "hash mismatch",
            self.request(
                run,
                {
                    "source": dict(unit["source"], content_sha256="0" * 64),
                    "start": 0,
                    "end": 4,
                    "origin": None,
                },
            ),
        )
        fresh = self.r.start(self.agent)
        refuse("another run", self.request(fresh, self.entry(unit, 0, 4)))
        self.r.close(fresh, self.agent)
        refuse("another principal", self.request(run, self.entry(private, 0, 4)))
        raw = elsewhere.handle(
            json.dumps(self.request(other, self.entry(unit, 0, 4))).encode()
        )
        refusals.append(("another workspace", raw, json.loads(raw)))
        expired = self.r.start(self.agent)
        _, expired_units = self.cited(expired)
        self.expire_results(expired)
        refuse(
            "standalone expired",
            self.request(
                expired, self.entry(expired_units[unit["source"]["unit_ref"]], 0, 4)
            ),
        )
        self.r.close(expired, self.agent)
        self.revoke_source(self.identity)
        refuse("lost dependency", self.request(run, self.entry(unit, 0, 4)))
        self.revoke_source(self.normalized)
        refuse("revoked", self.request(run, self.entry(unit, 10**6, 10**6 + 4)))
        with self.db.transaction():
            self.fixture.begin()
            self.db.execute(
                "SELECT memoriesql.revise_pairing_grant(%s,1,%s,%s,'active',%s,%s,%s)",
                (
                    self.grant,
                    ["memory.inspect", "memory.query"],
                    [self.scope],
                    self.fixture.now,
                    self.fixture.now + timedelta(hours=1),
                    self.fixture.now,
                ),
            )
        refuse("denied", self.request(run, self.entry(unit, 0, 4)))
        shapes = set()
        for cause, raw, reply in refusals:
            with self.subTest(cause=cause):
                self.assertEqual(reply["outcome"], "unavailable", reply)
                self.assertEqual(reply["error"], {"code": "unavailable"})
                self.assertNotIn("unit_characters", raw.decode())
                self.assertNotIn("source_text", reply)
                shapes.add(frozenset(reply))
                charged = self.scalar(
                    "SELECT charged_transport FROM memoriesql.query_deliveries "
                    "WHERE delivery_ref=%s",
                    (reply.get("access_receipt_ref"),),
                )
                if charged is not None:
                    self.assertEqual(charged, len(raw))
        # Every cause is refused after admission, in one shape.
        self.assertEqual(len(shapes), 1)

    def test_a_later_correction_follows_the_delivering_results_closure(self) -> None:
        # Case 36, v1 erratum 1: after a correction of the citing statement the
        # read's outcome equals reusing the delivering result; if served, it is
        # the original pinned unit text, never the correcting statement's.
        run = self.r.start(self.agent)
        delivering, units = self.cited(run)
        unit = units[self.unit_of(self.normalized)]
        local = self.fixture.source
        self.fixture.source = self.scope_source
        try:
            with self.r.in_scope(self.scope):
                corrected = self.fixture.correction(self.normalized)
        finally:
            self.fixture.source = local
        corrections = [
            str(text)
            for (text,) in self.db.execute(
                "SELECT statement_text FROM memoriesql.bead_semantic_statements "
                "WHERE bead_id=%s",
                (corrected,),
            ).fetchall()
        ]
        self.assertTrue(corrections)
        reused = self.r.reuse(
            run, delivering["result"], page_size=50, secret=self.agent
        )
        raw, reply = self.send(self.request(run, self.entry(unit, 0, 40)))
        self.assertEqual(reply["outcome"], reused["outcome"], (reply, reused))
        if reply["outcome"] == "available":
            self.available(raw, reply)
            self.assertEqual(
                reply["source_text"]["slices"][0]["text"], unit["search_text"][:40]
            )
            for text in corrections:
                self.assertNotIn(json.dumps(text)[1:-1], raw.decode())
        else:
            self.unavailable(reply)

    # -- authorization audit (owner option A; separate audit allowance) ------------

    ATTRIBUTED = (
        "SELECT a.authorization_audit_event_id,a.resource_id,a.capability_key,"
        "a.decision,a.recorded_at,e.delivery_ref,e.workspace_id,e.expires_at "
        "FROM memoriesql.query_audit_events e JOIN memoriesql.authorization_audit_events a "
        "USING(tenant_id,authorization_audit_event_id)"
    )

    def attributed(self, delivery: str | None = None) -> list[tuple[Any, ...]]:
        if delivery is None:
            return self.db.execute(self.ATTRIBUTED).fetchall()
        return self.db.execute(
            self.ATTRIBUTED + " WHERE e.delivery_ref=%s", (delivery,)
        ).fetchall()

    def audit_rows(self) -> int:
        return int(
            self.scalar("SELECT count(*) FROM memoriesql.authorization_audit_events")
        )

    def test_source_text_audit_is_attributed_both_ways_and_charged_to_its_allowance(
        self,
    ) -> None:
        # Case 42: every audit row a read writes names its own delivery, no row
        # outside a live delivery is attributed, rows are retained 30 days and
        # charged per row to the workspace's separate audit allowance. A paired
        # agent's checks write no audit; the owner's relation closure does.
        before = self.audit_rows()
        agent_run = self.r.start(self.agent)
        _, agent_units = self.cited(agent_run)
        raw, agent_read = self.send(
            self.request(
                agent_run, self.entry(agent_units[self.unit_of(self.normalized)], 0, 40)
            )
        )
        self.available(raw, agent_read)
        self.assertEqual(self.audit_rows(), before)
        self.r.close(agent_run, self.agent)
        owner = self.fixture.secret_hash
        run = self.r.start()
        delivering, units = self.cited(run, secret=owner)
        unit = units[self.unit_of(self.normalized)]
        raw, reply = self.send(self.request(run, self.entry(unit, 0, 40)), secret=owner)
        self.available(raw, reply)
        rows = self.attributed()
        per_delivery = Counter(str(row[5]) for row in rows)
        self.assertGreater(per_delivery[reply["access_receipt_ref"]], 0)
        self.assertEqual(
            set(per_delivery),
            {delivering["access_receipt_ref"], reply["access_receipt_ref"]},
        )
        self.assertEqual(self.audit_rows() - before, len(rows))
        for *_head, recorded, _ref, space, expires in rows:
            self.assertEqual(space, self.fixture.workspace)
            self.assertEqual(expires - recorded, timedelta(days=30))
        row_bytes = int(self.scalar("SELECT memoriesql.query_audit_row_bytes_v1()"))
        status = json.loads(self.r.service().cleanup_status())["audit_retention"]
        self.assertEqual(
            status["retained"],
            {"audit_rows": len(rows), "charged_bytes": len(rows) * row_bytes},
        )
        # The allowance, not the content allocation, bounds it: shrink it to what
        # is retained and the next read is refused before admission, writing
        # no audit and disclosing nothing.
        self.db.execute(
            "CREATE OR REPLACE FUNCTION memoriesql.query_audit_allowance_bytes_v1() "
            "RETURNS bigint LANGUAGE sql IMMUTABLE SET search_path=pg_catalog "
            f"AS $$ SELECT {len(rows) * row_bytes}::bigint $$"
        )
        audit = self.audit_rows()
        _, refused = self.send(self.request(run, self.entry(unit, 0, 40)), secret=owner)
        self.assertEqual(
            (refused["outcome"], refused["error"]),
            ("budget_exhausted", {"code": "storage"}),
            refused,
        )
        self.assertIsNone(refused["access_receipt_ref"])
        self.assertNotIn("source_text", refused)
        self.assertEqual(self.audit_rows(), audit)

    def test_entries_sharing_a_delivering_result_check_its_closure_once(self) -> None:
        # Case 43: eight entries from one delivering result write no more audit
        # than one entry: its closure is checked once per call (as the owner,
        # whose relation closure audits).
        owner = self.fixture.secret_hash
        run = self.r.start()
        _, units = self.cited(run, secret=owner)
        unit = units[self.unit_of(self.normalized)]
        raw, one = self.send(self.request(run, self.entry(unit, 0, 8)), secret=owner)
        self.available(raw, one)
        raw, eight = self.send(
            self.request(run, *(self.entry(unit, i * 8, i * 8 + 8) for i in range(8))),
            secret=owner,
        )
        self.available(raw, eight)
        single = len(self.attributed(one["access_receipt_ref"]))
        many = len(self.attributed(eight["access_receipt_ref"]))
        print(
            json.dumps(
                {"source_text_audit_rows": {"one_entry": single, "eight_entries": many}}
            )
        )
        self.assertGreater(single, 0)
        self.assertEqual(many, single)

    # -- hidden part count never reaches the read (N-2; case 45's charges) -------

    def part_relations(self) -> list[int]:
        found: list[int] = self.scalar(RELATIONS, (PARTS,) * 4)
        self.assertGreaterEqual(len(found), 3)
        return found

    def settled_blocks(self, relations: list[int]) -> int:
        """Blocks every finished backend fetched from these relations, once flushed.

        Service connections close after each request, and a backend flushes its
        statistics as it exits; this connection flushes on request.
        """
        deadline = time.monotonic() + 15
        while self.scalar(
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND pid<>pg_backend_pid() AND backend_type='client backend'"
        ):
            if time.monotonic() > deadline:
                break
            time.sleep(0.05)
        self.db.execute("SELECT pg_stat_force_next_flush()")
        previous = None
        while True:
            self.db.execute("SELECT pg_stat_clear_snapshot()")
            current = int(
                self.scalar(
                    "SELECT sum(pg_stat_get_blocks_fetched(r)) FROM unnest(%s::oid[]) r",
                    (relations,),
                )
            )
            if current == previous:
                return current
            previous = current
            time.sleep(0.5)

    def fragmented_bead(
        self, statement: str, key: str, *, raw: str, parts: tuple[tuple[str, str], ...]
    ) -> UUID:
        """A cited bead whose unit's package holds `parts` over one capture of raw.

        Each part is (derivation, content): a producer_normalized part holds its
        content, an identity_utf8 part its own raw slice; every lineage is an
        exact sub-slice of the one capture (the facts suite's construction).
        """
        fixture = self.fixture
        original, create, append = fixture.part, fixture.create, fixture.append
        fragments: dict[UUID, tuple[Any, ...]] = {}

        def digest(data: bytes) -> str:
            return hashlib.sha256(data).hexdigest()

        def captured(content: str, *args: Any, **kwargs: Any) -> Any:
            return original(raw, *args, **kwargs)

        def fragmented(declared: tuple[Any, ...], **updates: Any) -> Any:
            (part,) = declared
            (whole,) = part.lineage
            size = -(-len(raw) // len(parts))
            built, characters = [], 0
            for ordinal, (derivation, content) in enumerate(parts):
                data = raw.encode()[ordinal * size : (ordinal + 1) * size]
                self.assertTrue(data)
                body = data.decode() if derivation == "identity_utf8" else content
                built.append(
                    type(part).model_validate(
                        part.model_dump()
                        | {
                            "part_id": uuid4(),
                            "ordinal": ordinal,
                            "component_offset": characters,
                            "derivation": derivation,
                            "content": body,
                            "content_sha256": digest(body.encode()),
                            "lineage": [
                                whole.model_dump()
                                | {
                                    "byte_start": whole.byte_start + ordinal * size,
                                    "byte_end_exclusive": whole.byte_start
                                    + ordinal * size
                                    + len(data),
                                    "source_bytes_sha256": digest(data),
                                }
                            ],
                        }
                    )
                )
                characters += len(body)
            fragments[part.part_id] = tuple(built)
            return create(fragments[part.part_id], **updates)

        def appended(package: Any, part: Any, key: str | None = None) -> Any:
            for piece in fragments[part.part_id]:
                result = append(package, piece)
            return result

        captured.__module__ = original.__module__
        with (
            self.r.in_scope(self.scope),
            patch.object(fixture, "part", captured),
            patch.object(fixture, "create", fragmented),
            patch.object(fixture, "append", appended),
        ):
            bead: UUID = fixture.bead(statement, key=key, source=self.scope_source)
        return bead

    def charges(self, reply: dict[str, Any]) -> tuple[Any, ...]:
        """The step's sealed bytes and allocation, as recorded (no time in them)."""
        row = self.db.execute(
            "SELECT o.encoded_bytes,o.allocation_bytes,"
            "octet_length(a.content_bytes) FROM memoriesql.query_deliveries d "
            "JOIN memoriesql.query_steps s USING(tenant_id,run_ref,step_key) "
            "JOIN memoriesql.result_preparation_artifacts a "
            "ON a.tenant_id=s.tenant_id AND a.artifact_ref=s.helper_artifact_ref "
            "JOIN memoriesql.result_preparation_operations o "
            "ON o.tenant_id=a.tenant_id AND o.operation_ref=a.operation_ref "
            "WHERE d.delivery_ref=%s",
            (reply["access_receipt_ref"],),
        ).fetchone()
        assert row is not None
        return tuple(row)

    def test_reads_touch_no_part_row_once_unit_facts_are_sealed(self) -> None:
        # N-2 (sealed-facts review) and case 45's charges. The view reads a unit
        # only through query_unit_package_v1 and the unit records, which sealed
        # unit facts answer from one row: the agent's whole read path then
        # fetches no block of the part heap, its TOAST or any index, whatever
        # the hidden part count. Two identity units of very different hidden
        # size give byte-identical slices and equal bytes and allocation (time
        # is the block count's proxy); two normalized units of equal text in 1
        # and 64 parts read identically.
        facts = next(
            (
                migration.version
                for migration in discover_migrations()
                if migration.name == "sealed_unit_query_facts"
            ),
            None,
        )
        if facts is None:
            self.skipTest("sealed unit facts are not in this stream")
        statement = "Fictional fragmented pears were counted."
        text = "Fictional sealed orchard ledger line. " * 8
        base, extra = divmod(len(text), 64)
        bounds = [i * base + min(i, extra) for i in range(65)]
        chunks = tuple(text[bounds[i] : bounds[i + 1]] for i in range(64))
        self.assertEqual("".join(chunks), text)
        beads = {
            "short": self.fragmented_bead(
                statement,
                "text-frag-a",
                raw=filler("text-frag-a", 64),
                parts=(("identity_utf8", ""),),
            ),
            "long": self.fragmented_bead(
                statement,
                "text-frag-b",
                raw=filler("text-frag-b", 64 * 512),
                parts=(("identity_utf8", ""),) * 64,
            ),
            "one": self.fragmented_bead(
                statement,
                "text-frag-c",
                raw=filler("text-frag-c", 640),
                parts=(("producer_normalized", text),),
            ),
            "many": self.fragmented_bead(
                statement,
                "text-frag-d",
                raw=filler("text-frag-d", 640),
                parts=tuple(("producer_normalized", chunk) for chunk in chunks),
            ),
        }
        self.assertEqual(
            [
                self.scalar(
                    "SELECT count(*) FROM memoriesql.logical_unit_materializations m "
                    "JOIN memoriesql.evidence_package_parts pp "
                    "ON pp.tenant_id=m.tenant_id AND pp.package_id=m.package_id "
                    "WHERE m.bead_id=%s",
                    (bead,),
                )
                for bead in beads.values()
            ],
            [1, 64, 1, 64],
        )
        units = {name: self.unit_of(bead) for name, bead in beads.items()}
        # Settled counters must not include maintenance reads of the parts.
        self.db.execute(
            f"ALTER TABLE {PARTS} SET (autovacuum_enabled=false,"
            "toast.autovacuum_enabled=false)"
        )
        relations = self.part_relations()
        # Sealed unit facts precede the view, so there is no view read without
        # them. Control: the same settled measure sees a finished backend's part
        # reads. Hidden length's record builder, which the facts writer still
        # uses, reads every part row of the 64-part unit.
        self.assertLess(facts, self.view_version)
        before = self.settled_blocks(relations)
        with psycopg.connect(
            make_conninfo(self.fixture.admin, dbname=self.fixture.database),
            autocommit=True,
        ) as probe:
            probe.execute(
                "SELECT memoriesql.query_unit_package_record_v1(%s,%s)",
                (self.fixture.tenant, units["long"]),
            )
        self.assertGreater(self.settled_blocks(relations), before)
        before = self.settled_blocks(relations)
        run = self.r.start(self.agent)
        _, cited = self.cited(run)
        replies: dict[str, tuple[bytes, dict[str, Any]]] = {}
        for name in beads:
            request = self.request(run, self.entry(cited[units[name]], 0, 16))
            replies[name] = self.send(request)
        replayed = self.send(request)
        self.r.close(run, self.agent)
        self.assertEqual(self.settled_blocks(relations), before)
        # Checked only after the window: these read part rows themselves.
        for raw, reply in (*replies.values(), replayed):
            self.available(raw, reply)
        self.assertEqual(replayed[1]["source_text"], replies["many"][1]["source_text"])

        def shown(reply: dict[str, Any]) -> dict[str, Any]:
            (piece,) = reply["source_text"]["slices"]
            return {key: value for key, value in piece.items() if key != "source"}

        def untimed(raw: bytes) -> int:
            """Reply bytes apart from the time-dependent work and remaining figures."""
            reply = json.loads(raw)
            for key in ("work", "remaining"):
                reply.pop(key)
            return len(json.dumps(reply, sort_keys=True))

        (short_raw, short), (long_raw, long_) = replies["short"], replies["long"]
        self.assertEqual(shown(short)["text_state"], "unsupported")
        self.assertEqual(shown(short), shown(long_))
        self.assertEqual(untimed(short_raw), untimed(long_raw))
        self.assertEqual(
            short["work"]["retained_bytes"], long_["work"]["retained_bytes"]
        )
        self.assertEqual(self.charges(short), self.charges(long_))
        one, many = replies["one"][1], replies["many"][1]
        self.assertEqual(shown(one), shown(many))
        self.assertEqual(shown(one)["text"], text[:16])
        self.assertEqual(shown(one)["unit_characters"], len(text))
        self.assertEqual(
            one["source_text"]["source_text_labels"],
            many["source_text"]["source_text_labels"],
        )

    # -- checkpoint contexts (case 33; checkpoints 0051 precede this view) ---------

    @staticmethod
    def pin(reply: dict[str, Any]) -> dict[str, str]:
        return {key: reply["result"][key] for key in ("result_id", "content_digest")}

    def checkpoint(
        self,
        run: dict[str, Any],
        delivering: dict[str, Any],
        *,
        secret: str | None = None,
        previous: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Append an automatic checkpoint rooted at the delivering result."""
        _, reply = self.send(
            {
                "contract_version": 1,
                "run_ref": run["run_ref"],
                "step_key": str(uuid4()),
                "kind": "checkpoint",
                "investigation_id": previous["checkpoint"]["investigation_id"]
                if previous
                else None,
                "branch_id": previous["checkpoint"]["branch_id"] if previous else None,
                "expected_head": previous["branch"]["head"] if previous else None,
                "question": "fictional source text investigation",
                "progress": {"status": "paused", "note": "explicit continuation"},
                "findings": [],
                "roots": [
                    {"result": self.pin(delivering), "access": {"kind": "standalone"}}
                ],
            },
            secret=secret,
        )
        self.assertEqual(reply["outcome"], "available", reply)
        return reply

    def root_context(
        self,
        run: dict[str, Any],
        published: dict[str, Any],
        *,
        secret: str | None = None,
    ) -> dict[str, Any]:
        """Read the checkpoint back in run (which delivers no source ref)."""
        _, reply = self.send(
            {
                "contract_version": 1,
                "run_ref": run["run_ref"],
                "step_key": str(uuid4()),
                "kind": "read_checkpoint",
                "access": {
                    "checkpoint": published["branch"]["head"],
                    "basis": {"kind": "automatic"},
                },
            },
            secret=secret,
        )
        self.assertEqual(reply["outcome"], "available", reply)
        (context,) = reply["root_contexts"]
        return dict(context)

    def through(
        self,
        run: dict[str, Any],
        delivering: dict[str, Any],
        context: dict[str, Any],
        *,
        secret: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        """Re-deliver the root's refs in run under its checkpoint context."""
        _, reply = self.send(
            {
                "contract_version": 1,
                "run_ref": run["run_ref"],
                "step_key": str(uuid4()),
                "kind": "reuse_result",
                "result": self.pin(delivering),
                "access": context,
                "page_size": 50,
            },
            secret=secret,
        )
        self.assertEqual(reply["outcome"], "available", reply)
        self.assertEqual(reply["access_bases"][0]["context"], context)
        return reply, self.units_of(reply)

    def checkpointed(
        self, run: dict[str, Any], delivering: dict[str, Any], **kwargs: Any
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
        """Publish, read back and re-deliver in run: (published, context, units)."""
        published = self.checkpoint(run, delivering, **kwargs)
        context = self.root_context(run, published, **kwargs)
        _, units = self.through(run, delivering, context, **kwargs)
        return published, context, units

    def assert_checkpoint_basis(
        self, reply: dict[str, Any], context: dict[str, Any]
    ) -> None:
        (basis,) = reply["access_bases"]
        self.assertEqual(
            (basis["context"], basis["end_condition"], basis["hold_ref"]),
            (context, "checkpoint_expiry_or_prune", context["checkpoint_id"]),
        )
        self.assertIsNotNone(basis["valid_until"])

    def test_a_checkpoint_delivered_ref_is_served_only_under_its_context(
        self,
    ) -> None:
        # Case 33 positive and the context rule: origin null takes the first
        # delivery's receipted checkpoint context; an explicit origin must name
        # exactly the context its disclosure in this run was made under.
        run = self.r.start(self.agent)
        delivering, _ = self.cited(run)
        published = self.checkpoint(run, delivering)
        self.r.close(run, self.agent)
        later = self.r.start(self.agent)
        context = self.root_context(later, published)
        _, units = self.through(later, delivering, context)
        unit = units[self.unit_of(self.normalized)]
        raw, reply = self.send(self.request(later, self.entry(unit, 0, 40)))
        self.available(raw, reply)
        self.assertEqual(
            reply["source_text"]["slices"][0]["text"], unit["search_text"][:40]
        )
        self.assert_checkpoint_basis(reply, context)
        origin = {"result": self.pin(delivering), "access": context}
        raw, explicit = self.send(self.request(later, self.entry(unit, 0, 40, origin)))
        self.available(raw, explicit)
        self.assertEqual(explicit["source_text"], reply["source_text"])
        self.assert_checkpoint_basis(explicit, context)
        refusals = []
        for access in (
            # The same result standalone did not deliver this ref in this run.
            {"kind": "standalone"},
            # Another context of the same root that this run never used.
            dict(context, manifest_digest="0" * 64),
        ):
            _, refused = self.send(
                self.request(
                    later,
                    self.entry(
                        unit, 0, 40, {"result": self.pin(delivering), "access": access}
                    ),
                )
            )
            self.unavailable(refused)
            refusals.append(refused)
        self.assertEqual(len({frozenset(r) for r in refusals}), 1)

    def test_a_pruned_or_expired_checkpoint_refuses_without_standalone_fallback(
        self,
    ) -> None:
        # Case 33 ("released or pruned": the one unavailable shape). The ref's
        # live standalone delivery in the same run is never a fallback.
        run = self.r.start(self.agent)
        delivering, _ = self.cited(run)
        published, context, units = self.checkpointed(run, delivering)
        unit, wide = (
            units[self.unit_of(self.normalized)],
            units[self.unit_of(self.wide)],
        )
        origin = {"result": self.pin(delivering), "access": context}
        request = self.request(run, self.entry(unit, 0, 40, origin))
        raw, first = self.send(request)
        self.available(raw, first)
        paged = self.request(
            run, self.entry(unit, 0, 40, origin), self.entry(wide, 0, 40, origin)
        )
        single = max(
            len(self.send(self.request(run, self.entry(each, 0, 40, origin)))[0])
            for each in (unit, wide)
        )
        with patch.object(results_module, "MAX_RESPONSE_BYTES", single + 400):
            raw, page = self.send(paged)
            self.available(raw, page)
            self.assertTrue(page["has_more"], page)
        # Twenty further appends keep twenty contexts: the first is pruned.
        current = published
        for _ in range(20):
            current = self.checkpoint(run, delivering, previous=current)
        _, missing = self.send(
            self.request(
                run,
                {
                    "source": dict(unit["source"], ref=str(uuid4())),
                    "start": 0,
                    "end": 4,
                    "origin": None,
                },
            )
        )
        replay = self.send(request)[1]
        fresh = self.send(dict(request, step_key=str(uuid4())))[1]
        with patch.object(results_module, "MAX_RESPONSE_BYTES", single + 400):
            cursor_page = self.send(
                dict(paged, step_key=str(uuid4()), cursor=page["next_cursor"])
            )[1]
        for reply in (replay, fresh, cursor_page):
            self.unavailable(reply)
            self.assertEqual(set(reply), set(missing))
        # Origin null here takes the first delivery: the live standalone query.
        raw, standalone = self.send(self.request(run, self.entry(unit, 0, 40)))
        self.available(raw, standalone)
        self.assertEqual(
            standalone["access_bases"][0]["context"], {"kind": "standalone"}
        )
        # An expired (not pruned) context: the same shape.
        later_context = self.root_context(run, current)
        _, later_units = self.through(run, delivering, later_context)
        later_origin = {"result": self.pin(delivering), "access": later_context}
        raw, live = self.send(self.request(run, self.entry(unit, 0, 40, later_origin)))
        self.available(raw, live)
        # Boundary-only fixture clock control, as the checkpoint suite does.
        self.db.execute(
            "UPDATE memoriesql.query_checkpoints SET created_at=created_at-interval '31 days',"
            "expires_at=expires_at-interval '31 days' WHERE checkpoint_id=%s",
            (later_context["checkpoint_id"],),
        )
        _, expired = self.send(self.request(run, self.entry(unit, 0, 40, later_origin)))
        self.unavailable(expired)
        self.assertEqual(set(expired), set(missing))

    def test_a_checkpoint_keeps_a_root_readable_after_its_standalone_expiry(
        self,
    ) -> None:
        # The checkpoint's hold, and only under its context: no standalone read.
        run = self.r.start(self.agent)
        delivering, _ = self.cited(run)
        published = self.checkpoint(run, delivering)
        self.r.age(run["run_ref"], timedelta(days=32))
        later = self.r.start(self.agent)
        context = self.root_context(later, published)
        _, units = self.through(later, delivering, context)
        unit = units[self.unit_of(self.normalized)]
        raw, reply = self.send(self.request(later, self.entry(unit, 0, 40)))
        self.available(raw, reply)
        self.assert_checkpoint_basis(reply, context)
        _, refused = self.send(
            self.request(
                later,
                self.entry(
                    unit,
                    0,
                    40,
                    {"result": self.pin(delivering), "access": {"kind": "standalone"}},
                ),
            )
        )
        self.unavailable(refused)

    def test_a_checkpoint_never_carries_refs_to_a_run_that_did_not_receive_them(
        self,
    ) -> None:
        # D2 across runs: reading a checkpoint delivers no source ref; only a run
        # that re-delivered the root under its context reads through it.
        run = self.r.start(self.agent)
        delivering, _ = self.cited(run)
        published = self.checkpoint(run, delivering)
        self.r.close(run, self.agent)
        reader = self.r.start(self.agent)
        context = self.root_context(reader, published)
        _, units = self.through(reader, delivering, context)
        unit = units[self.unit_of(self.normalized)]
        raw, reply = self.send(self.request(reader, self.entry(unit, 0, 40)))
        self.available(raw, reply)
        self.r.close(reader, self.agent)
        other = self.r.start(self.agent)
        self.assertEqual(self.root_context(other, published), context)
        origin = {"result": self.pin(delivering), "access": context}
        for entry in (self.entry(unit, 0, 40), self.entry(unit, 0, 40, origin)):
            _, refused = self.send(self.request(other, entry))
            self.unavailable(refused)

    def test_another_principal_never_reads_through_an_agents_checkpoint(
        self,
    ) -> None:
        run = self.r.start(self.agent)
        delivering, _ = self.cited(run)
        _, context, units = self.checkpointed(run, delivering)
        unit_ref = units[self.unit_of(self.normalized)]["source"]["unit_ref"]
        self.r.close(run, self.agent)
        owner = self.fixture.secret_hash
        theirs = self.r.start()
        _, owner_units = self.cited(theirs, secret=owner)
        origin = {"result": self.pin(delivering), "access": context}
        _, refused = self.send(
            self.request(theirs, self.entry(owner_units[unit_ref], 0, 40, origin)),
            secret=owner,
        )
        self.unavailable(refused)

    def test_revocation_under_a_checkpoint_context_refuses_the_whole_reply(
        self,
    ) -> None:
        # Cases 11 and 35 under a checkpoint: a checkpoint never pins authority.
        run = self.r.start(self.agent)
        delivering, _ = self.cited(run)
        _, context, units = self.checkpointed(run, delivering)
        unit = units[self.unit_of(self.normalized)]
        origin = {"result": self.pin(delivering), "access": context}
        request = self.request(run, self.entry(unit, 0, 40, origin))
        raw, first = self.send(request)
        self.available(raw, first)
        before = self.disclosures()
        self.revoke_source(self.identity)
        for reply in (
            self.send(request)[1],
            self.send(dict(request, step_key=str(uuid4())))[1],
        ):
            self.unavailable(reply)
        self.assertEqual(self.disclosures(), before)

    def test_checkpoint_context_audit_is_checked_once_per_result_and_context(
        self,
    ) -> None:
        # Cases 42 and 43 under a checkpoint context (owner over an assessed
        # relation), both ways and charged, as the standalone case 42 does:
        # every audit row written during a checkpoint-context read names that
        # delivery and none is written unattributed or for another; rows are
        # kept 30 days and charged per row to the separate audit allowance,
        # which alone refuses the next read; eight entries from one (result,
        # context) write no more than one. Under a checkpoint context "one
        # check" covers every root of the checkpoint (0051); this one has one.
        owner = self.fixture.secret_hash
        run = self.r.start()
        delivering, _ = self.cited(run, secret=owner)
        _, context, units = self.checkpointed(run, delivering, secret=owner)
        unit = units[self.unit_of(self.normalized)]
        origin = {"result": self.pin(delivering), "access": context}
        reads: dict[str, list[tuple[Any, ...]]] = {}
        for name, entries in (
            ("one_entry", [self.entry(unit, 0, 8, origin)]),
            (
                "eight_entries",
                [self.entry(unit, i * 8, i * 8 + 8, origin) for i in range(8)],
            ),
        ):
            before = self.audit_rows()
            raw, reply = self.send(self.request(run, *entries), secret=owner)
            self.available(raw, reply)
            self.assert_checkpoint_basis(reply, context)
            rows = self.attributed(reply["access_receipt_ref"])
            self.assertGreater(len(rows), 0, name)
            # Both ways: every row this delivery wrote is attributed to it.
            self.assertEqual(self.audit_rows() - before, len(rows), name)
            for *_head, recorded, delivery, space, expires in rows:
                self.assertEqual(str(delivery), reply["access_receipt_ref"])
                self.assertEqual(space, self.fixture.workspace)
                self.assertEqual(expires - recorded, timedelta(days=30))
            reads[name] = rows
        print(
            json.dumps(
                {
                    "checkpoint_source_text_audit_rows": {
                        name: len(rows) for name, rows in reads.items()
                    }
                }
            )
        )
        self.assertEqual(len(reads["eight_entries"]), len(reads["one_entry"]))
        # Charged to the separate audit allowance, per retained row.
        retained = len(self.attributed())
        row_bytes = int(self.scalar("SELECT memoriesql.query_audit_row_bytes_v1()"))
        status = json.loads(self.r.service().cleanup_status())["audit_retention"]
        self.assertEqual(
            status["retained"],
            {"audit_rows": retained, "charged_bytes": retained * row_bytes},
        )
        # The allowance, not the content allocation, bounds it: shrink it to
        # what is retained and the next checkpoint-context read is refused
        # before admission, writing no audit and disclosing nothing.
        self.db.execute(
            "CREATE OR REPLACE FUNCTION memoriesql.query_audit_allowance_bytes_v1() "
            "RETURNS bigint LANGUAGE sql IMMUTABLE SET search_path=pg_catalog "
            f"AS $$ SELECT {retained * row_bytes}::bigint $$"
        )
        audit = self.audit_rows()
        _, refused = self.send(
            self.request(run, self.entry(unit, 0, 8, origin)), secret=owner
        )
        self.assertEqual(
            (refused["outcome"], refused["error"]),
            ("budget_exhausted", {"code": "storage"}),
            refused,
        )
        self.assertIsNone(refused["access_receipt_ref"])
        self.assertNotIn("source_text", refused)
        self.assertEqual(self.audit_rows(), audit)

    def test_checkpoint_context_reads_touch_no_part_row(self) -> None:
        # N-2 under a checkpoint context: reading the checkpoint, re-delivering
        # its root and reading normalized and identity units (with an exact
        # replay) fetch no block of any part relation; the record builder does.
        self.db.execute(
            f"ALTER TABLE {PARTS} SET (autovacuum_enabled=false,"
            "toast.autovacuum_enabled=false)"
        )
        relations = self.part_relations()
        run = self.r.start(self.agent)
        delivering, _ = self.cited(run)
        published = self.checkpoint(run, delivering)
        self.r.close(run, self.agent)
        normalized, identity = (
            self.unit_of(self.normalized),
            self.unit_of(self.identity),
        )
        before = self.settled_blocks(relations)
        with psycopg.connect(
            make_conninfo(self.fixture.admin, dbname=self.fixture.database),
            autocommit=True,
        ) as probe:
            probe.execute(
                "SELECT memoriesql.query_unit_package_record_v1(%s,%s)",
                (self.fixture.tenant, identity),
            )
        self.assertGreater(self.settled_blocks(relations), before)
        before = self.settled_blocks(relations)
        later = self.r.start(self.agent)
        context = self.root_context(later, published)
        _, units = self.through(later, delivering, context)
        request = self.request(
            later,
            self.entry(units[normalized], 0, 16),
            self.entry(units[identity], 0, 16),
        )
        first = self.send(request)
        replay = self.send(request)
        self.r.close(later, self.agent)
        self.assertEqual(self.settled_blocks(relations), before)
        # Checked only after the window: these read part rows themselves.
        for raw, reply in (first, replay):
            self.available(raw, reply)
            self.assert_checkpoint_basis(reply, context)
        self.assertEqual(replay[1]["source_text"], first[1]["source_text"])


@unittest.skipUnless(
    os.environ.get("N1_TEST_DATABASE_URL"), "assigned disposable PostgreSQL required"
)
class EngineEventCitationRuntime(unittest.TestCase):
    # First chunk ends with an astral code point. The second starts with a
    # decomposed accent and includes CJK.
    PARTS = ("Fictional orchard 🍐", "é and 中\n")
    EVENT = UUID("9d03e605-3e26-80f3-9c96-946ba2e66057")

    def setUp(self) -> None:
        self.r = fixtures.AgentSqlResults(methodName="runTest")
        self.addCleanup(self.r.doCleanups)
        self.r.setUp()
        self.db, self.fixture = self.r.db, self.r.fixture
        db, f = self.db, self.fixture
        schema = next(
            item.version
            for item in discover_migrations()
            if item.name == "engine_event_evidence"
        )
        migrate(db, expected_current_version=43, target_version=schema)
        self.enrollment = PostgresSourceEnrollment(
            db, credential_sha256=f.secret_hash, workspace_id=f.workspace
        )
        enrolled = self.enrollment.enroll(
            EnrollExactSource(
                request_id=uuid4(),
                source_system="core-memory",
                object_kind="engine_scope",
                external_object_id="acme",
                source_schema_version=1,
                exact_source_confirmed=True,
            )
        )
        self.scope, self.source = relation_agents.explicit_scope(
            db, f, enrolled=(enrolled.access_scope_id, enrolled.source_object_id)
        )
        self.intake = PostgresEngineIntake(
            db, credential_sha256=f.secret_hash, workspace_id=f.workspace
        )
        _, self.agent = self.r.pair_agent(self.scope, AGENT, label="engine-evidence")
        self.agent_intake = PostgresEngineIntake(
            db, credential_sha256=self.agent, workspace_id=f.workspace
        )
        # Source unit -> its canonical event and content pin, as authored.
        self.pins: dict[UUID, tuple[UUID, str]] = {}

    def event(
        self, parts: tuple[str, ...], key: str, engine_event: UUID, *, units: int = 1,
        statements: tuple[str, ...] = (),
    ) -> BindEngineEventEvidence:
        """Author one accepted unit as engine event `engine_event` of workspace
        `w1`, and return the request binding `parts` as its chunks in order.

        With `units` above one, every call for the same `engine_event` declares
        the same canonical event, so each authors a further unit of it.
        """
        f = self.fixture
        normalized = "".join(parts)
        declaration = f.materialization

        def materialization(
            package: Any, *, event: LogicalEventDeclaration, **updates: Any
        ) -> Any:
            changes: dict[str, Any] = {
                "native": event.native.model_copy(
                    update={"native_id": f"core-memory.v2:w1:{engine_event}"}
                )
            }
            if units > 1:
                changes |= {
                    "event_key": f"orchard.event.{engine_event}",
                    "expected_units": units,
                }
            return declaration(
                package, event=event.model_copy(update=changes), **updates
            )

        with patch.object(f, "materialization", materialization):
            # None of the raw capture's bytes are the normalized text.
            texts = statements or (normalized,)
            bead = self.r.normalized_bead(
                texts[0],
                key,
                raw="Fictional raw capture [" + key + "]",
                source=self.source,
                scope=self.scope,
                retained=normalized,
                additional_statements=texts[1:],
            )
        accepted = self.db.execute(
            "SELECT st.statement_id, e.evidence_event_id, e.evidence_source_unit_id, "
            "e.evidence_content_hash FROM memoriesql.bead_semantic_statements AS st "
            "JOIN memoriesql.bead_semantic_statement_evidence AS e USING (tenant_id, statement_id) "
            "WHERE st.bead_id = %s ORDER BY st.statement_id",
            (bead,),
        ).fetchall()
        self.assertEqual(len(accepted), len(texts))
        ((event_id, unit_id, unit_hash),) = {row[1:] for row in accepted}
        statement_id = accepted[0][0]  # A binding needs one accepted statement.
        self.pins[unit_id] = (event_id, unit_hash)
        chunks = []
        byte_offset = char_offset = 0
        for part in parts:
            data = part.encode()
            chunk = EngineChunkSpan(
                chunk_id=uuid4(),
                byte_start=byte_offset,
                byte_end=byte_offset + len(data),
                char_start=char_offset,
                char_end=char_offset + len(part),
                chunk_sha256=hashlib.sha256(data).hexdigest(),
            )
            chunks.append(chunk)
            byte_offset, char_offset = chunk.byte_end, chunk.char_end
        return BindEngineEventEvidence(
            source_object_id=self.source,
            engine_workspace="w1",
            engine_event_id=engine_event,
            event_sha256=hashlib.sha256(normalized.encode()).hexdigest(),
            source_unit_id=unit_id,
            statement_id=statement_id,
            chunks=tuple(chunks),
        )

    def resolve(
        self,
        engine_event: UUID,
        chunk_id: UUID,
        secret: str,
        *,
        repeatable_read: bool = False,
    ) -> EngineChunkEvidence:
        # The lifecycle definer will use this private seam. Even authorized
        # product roles have no direct EXECUTE privilege.
        db = self.db
        with db.transaction():
            if repeatable_read:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            PostgresAuthorizationPort(db).begin_context(
                credential_sha256=secret, requested_workspace_id=self.fixture.workspace
            )
            row = db.execute(
                "SELECT memoriesql.resolve_engine_chunk_evidence_v1(%s,%s,%s,%s)",
                (self.source, "w1", engine_event, chunk_id),
            ).fetchone()
            assert row is not None
            return EngineChunkEvidence.model_validate(row[0])

    def bind_directly(self, request: Any, secret: str | None = None) -> None:
        """Call the SQL function as the application role, past the request model."""
        db, f = self.db, self.fixture
        with db.transaction():
            db.execute("SET LOCAL ROLE memoriesql_application")
            PostgresAuthorizationPort(db).begin_context(
                credential_sha256=secret or f.secret_hash,
                requested_workspace_id=f.workspace,
            )
            db.execute(
                "SELECT memoriesql.bind_engine_event_evidence_v1(%s)",
                (Jsonb(request),),
            )

    @contextmanager
    def refused(self, error: type[psycopg.Error], message: str) -> Iterator[None]:
        """The database refuses with exactly this class and primary message."""
        with self.assertRaises(error) as caught:
            yield
        self.assertEqual(caught.exception.diag.message_primary, message)

    def unresolved(self, command: BindEngineEventEvidence) -> None:
        """A refused first binding holds nothing: no chunk of the event resolves."""
        for span in command.chunks:
            with self.refused(psycopg.errors.InsufficientPrivilege, UNAVAILABLE):
                self.resolve(command.engine_event_id, span.chunk_id, self.agent)

    def resolves(self, command: BindEngineEventEvidence) -> None:
        """Every chunk resolves to its span as bound and its unit's identity."""
        event_id, unit_hash = self.pins[command.source_unit_id]
        for span in command.chunks:
            binding = self.resolve(command.engine_event_id, span.chunk_id, self.agent)
            self.assertEqual(
                binding,
                EngineChunkEvidence(
                    **span.model_dump(),
                    event_id=event_id,
                    source_unit_id=command.source_unit_id,
                    content_sha256=unit_hash,
                ),
            )

    def canonical_counts(self) -> tuple[Any, ...]:
        row = self.db.execute(
            "SELECT (SELECT count(*) FROM memoriesql.bead_semantic_statements), "
            "(SELECT count(*) FROM memoriesql.beads), "
            "(SELECT count(*) FROM memoriesql.source_units), "
            "(SELECT count(*) FROM memoriesql.source_events)"
        ).fetchone()
        assert row is not None
        return tuple(row)

    def test_bound_event_opens_exact_normalized_chunks_under_current_permission(
        self,
    ) -> None:
        r, db, f = self.r, self.db, self.fixture
        source, engine_event, parts = self.source, self.EVENT, self.PARTS
        intake, agent = self.intake, self.agent
        normalized = "".join(parts)
        command = self.event(parts, "engine-v2-pear", engine_event)
        chunks = command.chunks
        unit_id = command.source_unit_id
        event_id, unit_hash = self.pins[unit_id]

        with self.assertRaisesRegex(PermissionError, UNAVAILABLE_ONLY):
            self.agent_intake.bind_event_evidence(command)
        with self.assertRaisesRegex(PermissionError, UNAVAILABLE_ONLY):
            intake.bind_event_evidence(
                command.model_copy(update={"engine_workspace": "w2"})
            )
        bad_span = chunks[0].model_copy(update={"char_end": chunks[0].char_end + 1})
        with self.refused(psycopg.errors.InvalidParameterValue, SPAN_MISMATCH):
            intake.bind_event_evidence(
                command.model_copy(update={"chunks": (bad_span, chunks[1])})
            )
        # Failed binding left neither the event nor a prefix of chunks held.
        self.unresolved(command)
        # Binding copies no text, accepts no statement and authors nothing.
        before = self.canonical_counts()
        self.assertEqual(intake.bind_event_evidence(command), "bound")
        with f.connection() as reopened:
            replay = PostgresEngineIntake(
                reopened, credential_sha256=f.secret_hash, workspace_id=f.workspace
            )
            self.assertEqual(replay.bind_event_evidence(command), "already_bound")
        self.assertEqual(self.canonical_counts(), before)
        changed = chunks[1].model_copy(update={"chunk_id": uuid4()})
        with self.refused(psycopg.errors.UniqueViolation, CONFLICT):
            intake.bind_event_evidence(
                command.model_copy(update={"chunks": (chunks[0], changed)})
            )
        # The refused replacement left the first binding as it was.
        self.resolves(command)
        with self.refused(psycopg.errors.ActiveSqlTransaction, NOT_READ_COMMITTED):
            self.resolve(engine_event, chunks[0].chunk_id, agent, repeatable_read=True)
        # PostgreSQL's own refusal: the role has no grant, so the function
        # never runs and cannot answer for the binding.
        with (
            db.transaction(),
            self.refused(
                psycopg.errors.InsufficientPrivilege,
                "permission denied for function resolve_engine_chunk_evidence_v1",
            ),
        ):
            f.begin()
            db.execute(
                "SELECT memoriesql.resolve_engine_chunk_evidence_v1(%s,%s,%s,%s)",
                (source, "w1", engine_event, chunks[0].chunk_id),
            )

        run = r.start(agent)
        _, result = r.query(run, SOURCES + " LIMIT 20", secret=agent, page_size=20)
        self.assertEqual(result["outcome"], "available", result)
        ((ref, unit_ref, digest, state, text),) = [
            row["values"]
            for row in result["page"]["rows"]
            if row["values"][1] == str(unit_id)
        ]
        self.assertEqual(
            (unit_ref, digest, state, text),
            (str(unit_id), unit_hash, "available", normalized),
        )
        source_ref = {
            "kind": "source",
            "ref": ref,
            "unit_ref": unit_ref,
            "content_sha256": digest,
        }
        entries = []
        for span in chunks:
            binding = self.resolve(engine_event, span.chunk_id, agent)
            self.assertEqual(binding.event_id, event_id)
            self.assertEqual(binding.source_unit_id, unit_id)
            self.assertEqual(binding.content_sha256, unit_hash)
            self.assertEqual(
                binding.model_dump(include=set(EngineChunkSpan.model_fields)),
                span.model_dump(),
            )
            request_entry = SourceTextEntry.model_validate(
                {
                    "source": source_ref,
                    "start": binding.char_start,
                    "end": binding.char_end,
                }
            )
            entries.append(request_entry.model_dump(mode="json"))
        request = {
            "contract_version": 1,
            "run_ref": run["run_ref"],
            "step_key": str(uuid4()),
            "kind": "read_source_text",
            "entries": entries,
            "max_bytes": 1024,
            "cursor": None,
        }
        opened = r.send(request, secret=agent)
        self.assertEqual(opened["outcome"], "available", opened)
        slices = opened["source_text"]["slices"]
        self.assertEqual(tuple(piece["text"] for piece in slices), parts)
        for span, piece in zip(chunks, slices, strict=True):
            data = piece["text"].encode()
            self.assertEqual(len(data), span.byte_end - span.byte_start)
            self.assertEqual(hashlib.sha256(data).hexdigest(), span.chunk_sha256)
        other = r.start(agent)
        self.assertEqual(
            r.send(request | {"run_ref": other["run_ref"]}, secret=agent)["outcome"],
            "unavailable",
        )

        self.enrollment.revoke(
            RevokeExactSource(
                request_id=uuid4(),
                source_object_id=source,
                reason="Fictional permission proof",
            )
        )
        with self.assertRaises(psycopg.errors.InsufficientPrivilege) as denied:
            self.resolve(engine_event, chunks[0].chunk_id, agent)
        with self.assertRaises(psycopg.errors.InsufficientPrivilege) as unknown:
            self.resolve(engine_event, uuid4(), agent)
        self.assertEqual(str(denied.exception), str(unknown.exception))
        self.assertEqual(denied.exception.diag.message_primary, UNAVAILABLE)
        with self.assertRaisesRegex(PermissionError, UNAVAILABLE_ONLY):
            intake.bind_event_evidence(command)
        replayed = r.send(request, secret=agent)
        self.assertEqual(replayed["outcome"], "unavailable")
        self.assertNotIn("source_text", replayed)

    def test_discovery_delivery_rechecks_other_scope_at_wall_clock(self) -> None:
        migrate(self.db, expected_current_version=61, target_version=69)
        event = self.event(self.PARTS, "follow-clock", self.EVENT)
        self.assertEqual(self.intake.bind_event_evidence(event), "bound")
        remote_scope, remote_source = relation_agents.explicit_scope(self.db, self.fixture)
        self.r.normalized_bead(
            "Another fictional record.", "follow-other-clock",
            raw="Fictional second raw record.", source=remote_source, scope=remote_scope,
        )
        pairing, agent = self.r.pair_agent_over(
            [self.scope, remote_scope], AGENT, "discovery-dependency-clock"
        )
        self.enrollment.configure_claim_read(ConfigureEnrollmentClaimRead(
            contract_version=1, source_object_id=self.source, pairing_grant_id=pairing,
            enabled=True, expected_revision=0,
        ))
        run = self.r.start(agent)
        request, result = self.r.query(
            run, "SELECT s.statement_id FROM memory_v1.statements s WHERE s.text=$1",
            parameters=[{"position": 1, "type": "text", "value": "No such fictional record."}],
            secret=agent,
        )
        self.assertEqual(result["outcome"], "available", result)
        self.assertEqual(result["page"]["rows"], [])
        delivered = {key: result["result"][key] for key in ("result_id", "content_digest")}
        delivered["step_key"] = request["step_key"]
        selection = {
            "contract_version": 1, "run_ref": run["run_ref"],
            "source_object_id": str(self.source), "engine_workspace": event.engine_workspace,
            "engine_scope": "acme", "engine_event_id": str(event.engine_event_id),
            "event_sha256": event.event_sha256, "chunks": [
                {"chunk_id": str(ch.chunk_id), "content_sha256": ch.chunk_sha256} for ch in event.chunks
            ],
        }
        # Establish a positive result and a guard against claiming a different
        # step from this run before changing just the nonselected scope lease.
        resolve = "SELECT memoriesql.resolve_enrolled_engine_claim_source_v1(%s,%s)"
        with relation_projection_frame(
            self.db, credential_sha256=agent, workspace_id=self.fixture.workspace, query_access=True
        ) as frame:
            positive = frame.execute(resolve, (Jsonb(selection), Jsonb(delivered))).fetchone()
            assert positive is not None and positive[0] is not None, "original zero-row delivery"
            self.assertEqual(positive[0]["source_unit_id"], str(event.source_unit_id))
            self.assertEqual(
                frame.execute(resolve, (Jsonb(selection), Jsonb(delivered | {"step_key": str(uuid4())}))).fetchone(),
                (None,),
            )

        row = self.db.execute(
            "SELECT ag.grant_id FROM memoriesql.access_grants ag JOIN memoriesql.pairing_grants p "
            "ON ag.target_principal_id=p.paired_principal_id WHERE p.pairing_grant_id=%s "
            "AND ag.access_scope_id=%s", (pairing, remote_scope),
        ).fetchone()
        assert row is not None
        with self.db.transaction():
            self.fixture.begin()
            ends = self.db.execute(
                "SELECT clock_timestamp()+interval '2 seconds'"
            ).fetchone()
            assert ends is not None
            expiry = ends[0]
            self.db.execute(
                "SELECT memoriesql.revise_access_grant(%s,1,%s,'active',clock_timestamp(),%s,clock_timestamp())",
                (row[0], ["read"], expiry),
            )
        with relation_projection_frame(
            self.db, credential_sha256=agent, workspace_id=self.fixture.workspace,
            query_access=True, statement_timeout_ms=10000,
        ) as frame:
            # Both checks execute in a statement begun before the lease expiry.
            # Its materialized wait ends after expiry. The saved-record predicate
            # sees statement time; the release must also check the current clock.
            checks = frame.execute(
                "WITH waited AS MATERIALIZED (SELECT pg_sleep_until(%s)) "
                "SELECT statement_timestamp()<%s, clock_timestamp()>=%s, "
                "memoriesql.query_result_access_v1(%s,%s,%s)->'context', "
                "memoriesql.resolve_enrolled_engine_claim_source_v1(%s), "
                "memoriesql.resolve_enrolled_engine_claim_source_v1(%s,%s) FROM waited",
                (expiry + timedelta(milliseconds=25), expiry, expiry, UUID(delivered["result_id"]),
                 delivered["content_digest"], Jsonb({"kind": "standalone"}),
                 Jsonb(selection), Jsonb(selection), Jsonb(delivered)),
            ).fetchone()
            self.assertEqual(checks, (True, True, {"kind": "standalone"}, positive[0], None))

    def test_source_lookup_preserves_statement_candidates_and_claim_boundary(self) -> None:
        migrate(self.db, expected_current_version=61, target_version=67)
        texts = ("The fictional launch moved to Monday.", "The fictional beta gate remains open.")
        contents = "\n".join(texts)
        event = self.event((contents,), "candidate-source", self.EVENT, statements=texts)
        other = self.event(("A different fictional release.",), "candidate-control", uuid4())
        for binding in (event, other):
            self.assertEqual(self.intake.bind_event_evidence(binding), "bound")

        # The paired agent obtains its own canonical pins. The privileged
        # chunk resolver and the fixture's known statement IDs do not participate.
        r, agent = self.r, self.agent
        run = r.start(agent)
        _, sources = r.query(run, SOURCES, secret=agent, page_size=20)
        self.assertEqual(sources["outcome"], "available", sources)
        self.assertFalse(sources["page"]["has_more"])
        pins = {
            text: (unit, digest)
            for _, unit, digest, _, text in (row["values"] for row in sources["page"]["rows"])
        }
        unit, digest = pins[contents]
        _, other_digest = pins["A different fictional release."]
        parameters = [
            {"position": 1, "type": "source_unit_ref", "value": unit},
            {"position": 2, "type": "text", "value": digest},
        ]
        request, matches = r.query(
            run, STATEMENT_CANDIDATES, parameters=parameters, secret=agent, page_size=1
        )
        self.assertEqual(matches["outcome"], "available", matches)
        self.assertTrue(matches["page"]["has_more"])
        continuation = r.reuse(
            run, matches["result"], cursor=matches["page"]["next_cursor"], page_size=1, secret=agent
        )
        self.assertEqual(continuation["outcome"], "available", continuation)
        self.assertFalse(continuation["page"]["has_more"])
        rows = [reply["page"]["rows"][0]["values"] for reply in (matches, continuation)]
        self.assertEqual({row[3] for row in rows}, set(texts))
        self.assertEqual(len({row[2] for row in rows}), 2)
        self.assertEqual({(row[5], row[6]) for row in rows}, {(unit, digest)})

        _, crossed = r.query(
            run, STATEMENT_CANDIDATES, secret=agent,
            parameters=[parameters[0], parameters[1] | {"value": other_digest}],
        )
        self.assertEqual(crossed["outcome"], "available", crossed)
        self.assertEqual(crossed["page"]["rows"], [])
        self.assertFalse(crossed["page"]["has_more"])

        # Both accepted statements cite one normalized unit. Its text can be
        # opened under the delivered source ref; no statement-to-span link is inferred.
        source_ref = {"kind": "source", "ref": rows[0][4], "unit_ref": unit, "content_sha256": digest}
        read = {
            "contract_version": 1, "run_ref": run["run_ref"], "step_key": str(uuid4()),
            "kind": "read_source_text", "max_bytes": 1024, "cursor": None,
            "entries": [{"source": source_ref, "start": 0, "end": len(contents)}],
        }
        opened = r.send(read, secret=agent)
        self.assertEqual(opened["outcome"], "available", opened)
        self.assertEqual([piece["text"] for piece in opened["source_text"]["slices"]], [contents])
        inspection = PostgresRelationLifecycle(
            self.db, credential_sha256=agent, workspace_id=self.fixture.workspace
        ).inspect_relations(InspectBeadRelations(bead_id=UUID(rows[0][0])))
        self.assertEqual(inspection.outcome, "unavailable")
        self.assertEqual(inspection.claims, ())
        broker_reply = json.loads(read_core(
            "relations", json.dumps({"contract_version": 2, "bead_id": rows[0][0]}).encode(),
            self.fixture.connection, credential_sha256=agent, workspace_id=self.fixture.workspace,
        ))
        self.assertEqual(broker_reply["outcome"], "unavailable", broker_reply)
        self.assertNotIn("claims", broker_reply)

        self.enrollment.revoke(RevokeExactSource(
            request_id=uuid4(), source_object_id=self.source, reason="End the fictional read."
        ))
        for denied in (
            r.reuse(run, matches["result"], secret=agent),
            r.send(read, secret=agent),
            r.send(request | {"step_key": str(uuid4())}, secret=agent),
        ):
            self.assertEqual(denied["outcome"], "unavailable", denied)
            self.assertNotIn("page", denied)
            self.assertNotIn("source_text", denied)

    def test_spans_that_disagree_with_the_stored_text_are_refused_and_hold_nothing(
        self,
    ) -> None:
        command = self.event(self.PARTS, "engine-v2-pear", self.EVENT)
        first, second = command.chunks
        data = "".join(self.PARTS).encode()
        other = hashlib.sha256(b"Fictional other bytes").hexdigest()

        def moved(span: EngineChunkSpan, **offsets: int) -> EngineChunkSpan:
            return span.model_copy(
                update={name: getattr(span, name) + by for name, by in offsets.items()}
            )

        # The first chunk ends with the four-byte pear: one byte back is inside it.
        inside = first.byte_end - 1
        split = first.model_copy(
            update={
                "byte_end": inside,
                "chunk_sha256": hashlib.sha256(data[:inside]).hexdigest(),
            }
        )
        cases: dict[str, tuple[dict[str, Any], str]] = {
            "event digest": (
                {"event_sha256": other},
                "engine event evidence does not match normalized source",
            ),
            "chunk digest": (
                {"chunks": (first.model_copy(update={"chunk_sha256": other}), second)},
                SPAN_MISMATCH,
            ),
            "character count": (
                {"chunks": (moved(first, char_end=1), moved(second, char_start=1))},
                SPAN_MISMATCH,
            ),
            "ends inside a code point with a matching digest": (
                {"chunks": (split, moved(second, byte_start=-1))},
                "invalid UTF-8 engine chunk span",
            ),
            "does not start at zero": (
                {"chunks": (moved(first, byte_start=1), second)},
                INVALID_SPAN,
            ),
            "gap": ({"chunks": (first, moved(second, byte_start=1))}, INVALID_SPAN),
            "overlap": (
                {"chunks": (first, moved(second, byte_start=-1))},
                INVALID_SPAN,
            ),
            "out of order": ({"chunks": (second, first)}, INVALID_SPAN),
            "runs past the text": (
                {"chunks": (first, moved(second, byte_end=1))},
                INVALID_SPAN,
            ),
            "stops short": ({"chunks": (first,)}, "incomplete engine event evidence"),
        }
        for name, (changes, message) in cases.items():
            with self.subTest(name):
                with self.refused(psycopg.errors.InvalidParameterValue, message):
                    self.intake.bind_event_evidence(command.model_copy(update=changes))
                self.unresolved(command)
        # No refusal left anything that stands in the way of the real binding.
        self.assertEqual(self.intake.bind_event_evidence(command), "bound")
        self.resolves(command)

    def test_database_bounds_hold_for_a_caller_that_skips_the_model(self) -> None:
        text = " ".join(f"Fictional orchard row {row:03d}." for row in range(12))
        command = self.event((*text[:255], text[255:]), "engine-v2-rows", uuid4())
        self.assertEqual(len(command.chunks), 256)
        raw = command.model_dump(mode="json")
        chunks = raw["chunks"]
        malformed: dict[str, tuple[dict[str, Any], str]] = {
            "unknown key": (raw | {"contract_version": 1}, INVALID_REQUEST),
            "no statement": (
                {key: value for key, value in raw.items() if key != "statement_id"},
                INVALID_REQUEST,
            ),
            "no chunks": (raw | {"chunks": []}, INVALID_REQUEST),
            "257 chunks": (raw | {"chunks": [*chunks, chunks[-1]]}, INVALID_REQUEST),
            "chunks not an array": (raw | {"chunks": {}}, INVALID_REQUEST),
            "unknown chunk key": (
                raw | {"chunks": [chunks[0] | {"text": text[0]}, *chunks[1:]]},
                INVALID_SPAN,
            ),
        }
        for name, (request, message) in malformed.items():
            with (
                self.subTest(name),
                self.refused(psycopg.errors.InvalidParameterValue, message),
            ):
                self.bind_directly(request)
        self.unresolved(command)
        self.assertEqual(self.intake.bind_event_evidence(command), "bound")
        self.resolves(command)

    def test_a_binding_is_never_replaced(self) -> None:
        command = self.event(self.PARTS, "engine-v2-pear", self.EVENT)
        self.assertEqual(self.intake.bind_event_evidence(command), "bound")
        first, second = command.chunks
        text = "".join(self.PARTS)
        whole = EngineChunkSpan(
            chunk_id=uuid4(),
            byte_start=0,
            byte_end=len(text.encode()),
            char_start=0,
            char_end=len(text),
            chunk_sha256=command.event_sha256,
        )
        swapped = (
            first.model_copy(update={"chunk_id": second.chunk_id}),
            second.model_copy(update={"chunk_id": first.chunk_id}),
        )
        different: dict[str, dict[str, Any]] = {
            "event digest": {
                "event_sha256": hashlib.sha256(b"Fictional other bytes").hexdigest()
            },
            "one chunk for the whole text": {"chunks": (whole,)},
            "chunk IDs swapped": {"chunks": swapped},
        }
        for name, changes in different.items():
            with self.subTest(name):
                with self.refused(psycopg.errors.UniqueViolation, CONFLICT):
                    self.intake.bind_event_evidence(command.model_copy(update=changes))
                self.resolves(command)
        # Another event's accepted unit cannot take the bound event's place:
        # accepted evidence is checked before any held binding is consulted.
        plum = self.event(("Fictional plum note.",), "engine-v2-plum", uuid4())
        with self.assertRaisesRegex(PermissionError, UNAVAILABLE_ONLY):
            self.intake.bind_event_evidence(
                plum.model_copy(update={"engine_event_id": self.EVENT})
            )
        self.resolves(command)
        self.unresolved(plum)
        self.assertEqual(self.intake.bind_event_evidence(command), "already_bound")

    def test_a_second_unit_of_a_bound_event_conflicts(self) -> None:
        first = self.event(self.PARTS, "engine-v2-pear", self.EVENT, units=2)
        second = self.event(
            ("Fictional second unit of the pear event.",),
            "engine-v2-pear-second",
            self.EVENT,
            units=2,
        )
        self.assertNotEqual(first.source_unit_id, second.source_unit_id)
        self.assertEqual(
            self.pins[first.source_unit_id][0], self.pins[second.source_unit_id][0]
        )
        self.assertEqual(self.intake.bind_event_evidence(first), "bound")
        with self.refused(psycopg.errors.UniqueViolation, CONFLICT):
            self.intake.bind_event_evidence(second)
        self.resolves(first)
        self.unresolved(second)

    def test_a_chunk_id_belongs_to_one_event(self) -> None:
        pear = self.event(self.PARTS, "engine-v2-pear", self.EVENT)
        self.assertEqual(self.intake.bind_event_evidence(pear), "bound")
        plum = self.event(
            ("Fictional plum row. ", "Second plum row."), "engine-v2-plum", uuid4()
        )
        first, second = plum.chunks
        taken = pear.chunks[0].chunk_id
        reused: dict[str, tuple[EngineChunkSpan, EngineChunkSpan]] = {
            "another event's chunk ID": (
                first.model_copy(update={"chunk_id": taken}),
                second,
            ),
            "one chunk ID twice": (
                first,
                second.model_copy(update={"chunk_id": first.chunk_id}),
            ),
        }
        for name, chunks in reused.items():
            with self.subTest(name):
                with self.refused(psycopg.errors.UniqueViolation, CONFLICT):
                    self.intake.bind_event_evidence(
                        plum.model_copy(update={"chunks": chunks})
                    )
                self.unresolved(plum)
                with self.refused(psycopg.errors.InsufficientPrivilege, UNAVAILABLE):
                    self.resolve(plum.engine_event_id, taken, self.agent)
                self.resolves(pear)
        self.assertEqual(self.intake.bind_event_evidence(plum), "bound")
        self.resolves(plum)
        self.resolves(pear)

    def test_unavailable_is_one_answer_given_before_the_request_is_examined(
        self,
    ) -> None:
        pear = self.event(self.PARTS, "engine-v2-pear", self.EVENT)
        plum = self.event(("Fictional plum note.",), "engine-v2-plum", uuid4())
        first, second = pear.chunks
        gapped = second.model_copy(update={"byte_start": second.byte_start + 1})
        other = hashlib.sha256(b"Fictional other bytes").hexdigest()
        # The read-only agent may query and read the source but not deliver to
        # it: the answer does not depend on whether its request is valid.
        without_delivery = {
            "valid request": pear,
            "wrong event digest": pear.model_copy(update={"event_sha256": other}),
            "gapped chunks": pear.model_copy(update={"chunks": (first, gapped)}),
        }
        for name, request in without_delivery.items():
            with (
                self.subTest(agent=name),
                self.assertRaisesRegex(PermissionError, UNAVAILABLE_ONLY),
            ):
                self.agent_intake.bind_event_evidence(request)
        raw = pear.model_dump(mode="json")
        with self.refused(psycopg.errors.InsufficientPrivilege, UNAVAILABLE):
            self.bind_directly(raw | {"contract_version": 1}, self.agent)
        not_accepted_evidence = {
            "no such statement": pear.model_copy(update={"statement_id": uuid4()}),
            "statement does not cite the unit": pear.model_copy(
                update={"statement_id": plum.statement_id}
            ),
            "unit is another event's": plum.model_copy(
                update={"engine_event_id": pear.engine_event_id}
            ),
            "other engine workspace": pear.model_copy(
                update={"engine_workspace": "w2"}
            ),
            "source that is not enrolled": pear.model_copy(
                update={"source_object_id": uuid4()}
            ),
        }
        for name, request in not_accepted_evidence.items():
            with (
                self.subTest(producer=name),
                self.assertRaisesRegex(PermissionError, UNAVAILABLE_ONLY),
            ):
                self.intake.bind_event_evidence(request)
        # A request that names no enrolled source has no scope to answer for,
        # so it is unavailable however malformed it is.
        sourceless: dict[str, Any] = {
            "not an object": [raw],
            "no source": {
                key: value for key, value in raw.items() if key != "source_object_id"
            },
        }
        for name, request in sourceless.items():
            with (
                self.subTest(producer=name),
                self.refused(psycopg.errors.InsufficientPrivilege, UNAVAILABLE),
            ):
                self.bind_directly(request)
        self.unresolved(pear)
        self.unresolved(plum)

    def test_binding_refuses_a_transaction_it_does_not_own_or_that_is_not_read_committed(
        self,
    ) -> None:
        f = self.fixture
        command = self.event(self.PARTS, "engine-v2-pear", self.EVENT)
        for level in (
            psycopg.IsolationLevel.REPEATABLE_READ,
            psycopg.IsolationLevel.SERIALIZABLE,
        ):
            with self.subTest(level=level.name):
                with f.connection() as other:
                    other.isolation_level = level
                    snapshot = PostgresEngineIntake(
                        other, credential_sha256=f.secret_hash, workspace_id=f.workspace
                    )
                    with self.refused(
                        psycopg.errors.ActiveSqlTransaction, NOT_READ_COMMITTED
                    ):
                        snapshot.bind_event_evidence(command)
                self.unresolved(command)
        with (
            self.db.transaction(),
            self.assertRaisesRegex(
                RuntimeError, "^engine record intake requires transaction ownership$"
            ),
        ):
            self.intake.bind_event_evidence(command)
        self.unresolved(command)
        self.assertEqual(self.intake.bind_event_evidence(command), "bound")

    def test_a_held_scope_answers_busy_and_stores_nothing(self) -> None:
        f = self.fixture
        command = self.event(self.PARTS, "engine-v2-pear", self.EVENT)
        with f.connection() as holder, holder.transaction():
            # The scope's writer lock, as engine_lock_scope_v1 takes it, held
            # for the whole call: every one of the four attempts times out.
            holder.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended("
                "%s::uuid::text || ':engine_scope:' || %s::uuid::text, 0))",
                (f.tenant, self.source),
            )
            with self.assertRaises(EngineIntakeBusy) as busy:
                self.intake.bind_event_evidence(command)
            self.assertEqual(str(busy.exception), UNAVAILABLE + ": busy")
            self.assertIsInstance(
                busy.exception.__cause__, psycopg.errors.LockNotAvailable
            )
        self.unresolved(command)
        self.assertEqual(self.intake.bind_event_evidence(command), "bound")

    def test_bindings_cannot_be_read_or_changed_outside_the_functions(self) -> None:
        db = self.db
        command = self.event(self.PARTS, "engine-v2-pear", self.EVENT)
        self.assertEqual(self.intake.bind_event_evidence(command), "bound")
        held = (
            "SELECT (SELECT count(*) FROM memoriesql.engine_event_evidence), "
            "(SELECT count(*) FROM memoriesql.engine_chunk_evidence)"
        )
        self.assertEqual(db.execute(held).fetchone(), (1, 2))
        for table, column in (
            ("engine_event_evidence", "event_sha256"),
            ("engine_chunk_evidence", "ordinal"),
        ):
            name, kept = sql.Identifier(table), sql.Identifier(column)
            changes = (
                sql.SQL("DELETE FROM memoriesql.{}").format(name),
                sql.SQL("UPDATE memoriesql.{} SET {} = {}").format(name, kept, kept),
            )
            for change in changes:
                # Even the owner's unchanged rewrite is stopped by the trigger.
                with (
                    self.subTest(table=table, change=change.as_string(db)),
                    self.assertRaises(psycopg.errors.ObjectNotInPrerequisiteState),
                ):
                    db.execute(change)
            for role in ("memoriesql_application", "memoriesql_worker"):
                for statement in (
                    sql.SQL("SELECT * FROM memoriesql.{}").format(name),
                    *changes,
                ):
                    with (
                        self.subTest(
                            table=table, role=role, statement=statement.as_string(db)
                        ),
                        self.refused(
                            psycopg.errors.InsufficientPrivilege,
                            "permission denied for table " + table,
                        ),
                        db.transaction(),
                    ):
                        db.execute(
                            sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role))
                        )
                        db.execute(statement)
        executable = db.execute(
            "SELECT p.proname, granted.role_name FROM pg_proc AS p "
            "JOIN pg_namespace AS n ON n.oid = p.pronamespace "
            "CROSS JOIN unnest(%s::text[]) AS granted(role_name) "
            "WHERE n.nspname = 'memoriesql' AND p.proname = ANY(%s) "
            "AND has_function_privilege(granted.role_name::name, p.oid, 'EXECUTE')",
            (
                ["memoriesql_application", "memoriesql_worker", "public"],
                [
                    "engine_evidence_source_v1",
                    "bind_engine_event_evidence_v1",
                    "resolve_engine_chunk_evidence_v1",
                ],
            ),
        ).fetchall()
        self.assertEqual(
            executable, [("bind_engine_event_evidence_v1", "memoriesql_application")]
        )
        self.assertEqual(db.execute(held).fetchone(), (1, 2))
        self.resolves(command)
