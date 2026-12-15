"""Exercise complete engine handoff with the canonical worker and fictional model."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from memoriesql.application.capture.contracts import KernelCaptureBinding
from memoriesql.application.engine_intake import EngineChunkSpan
from memoriesql.application.evidence_packages import digest
from memoriesql.application.relation_lifecycle import RecordClaimEvent
from memoriesql.application.source_enrollment import (
    EnrollExactSource,
    RevokeExactSource,
)
from memoriesql.infrastructure.postgres.engine_capture import (
    NORMALIZATION,
    QUALIFICATION,
    PostgresEngineCapture,
)
from memoriesql.infrastructure.postgres.source_enrollment import (
    PostgresSourceEnrollment,
)

if TYPE_CHECKING:
    from tests.runtime import (
        agent_relation_fixtures,
        query_host_acceptance,
        test_authored_relations,
        test_noninheriting_member_logins,
    )
else:
    import agent_relation_fixtures
    import query_host_acceptance
    import test_authored_relations
    import test_noninheriting_member_logins


@contextmanager
def member_worker(host: query_host_acceptance.QueryHostHarness) -> Iterator[None]:
    """Run the worker and its attestor on a real, unprivileged member login."""
    url = test_noninheriting_member_logins.noninheriting_member(
        host,
        host.admin_url,
        host.db.info.dbname,
        test_noninheriting_member_logins.APPLICATION_AND_WORKER,
    )
    login = conninfo_to_dict(url)["user"]
    host.assertEqual(
        host.db.execute(
            "SELECT r.rolsuper, r.rolinherit, r.rolbypassrls, r.oid = d.datdba "
            "FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_database d "
            "WHERE r.rolname = %s AND d.datname = current_database()",
            (login,),
        ).fetchone(),
        (False, False, False, False),
    )
    opened: set[str] = set()

    def connect() -> psycopg.Connection[Any]:
        connection = psycopg.connect(url, autocommit=True)
        opened.add(connection.info.user)
        return connection

    # Both recorders and the worker take this factory at construction. Keep
    # setup, owner reads, and independent SQL assertions on their own sessions.
    with patch.object(host.fixture, "connection", connect):
        yield
    host.assertEqual(opened, {login})


def fixture_policy(db: Any, fixture: Any, source: UUID) -> UUID:
    producer = uuid4()
    db.execute(
        "INSERT INTO memoriesql.evidence_producer_policies SELECT tenant_id,workspace_id,"
        "access_scope_id,%s,source_object_id,producer_principal_id,%s,%s,"
        "qualification_evidence_sha256,approved_by_principal_id,created_at,expires_at,"
        "status FROM memoriesql.evidence_producer_policies WHERE producer_policy_id=%s",
        (producer, QUALIFICATION, NORMALIZATION, fixture.producers[source]),
    )
    return producer


def fictional_live_event(
    db: Any, source: UUID, workspace: str, event_id: UUID, content: str
) -> None:
    """Disposable local custodian view for the isolated Core test, never installed."""
    db.execute("CREATE SCHEMA IF NOT EXISTS memoriesql_claim_guard")
    db.execute(
        "CREATE TABLE IF NOT EXISTS memoriesql_claim_guard.fixture ("
        "source_object_id uuid, engine_workspace text, engine_event_id uuid PRIMARY KEY, "
        "event_sha256 text)"
    )
    db.execute(
        "INSERT INTO memoriesql_claim_guard.fixture VALUES (%s,%s,%s,%s)",
        (source, workspace, event_id, digest(content.encode())),
    )
    db.execute(
        sql.SQL(
            "CREATE OR REPLACE VIEW memoriesql_claim_guard.{} AS "
            "SELECT s.tenant_id,s.workspace_id,s.source_object_id,f.engine_workspace,"
            "s.external_object_id engine_scope,f.engine_event_id,f.event_sha256 "
            "FROM memoriesql_claim_guard.fixture f JOIN memoriesql.source_objects s "
            "USING(source_object_id) WHERE f.source_object_id={}"
        ).format(sql.Identifier("live_engine_" + source.hex), sql.Literal(source))
    )


class EngineCaptureTests(query_host_acceptance.QueryHostHarness):
    def test_enrolled_event_uses_one_worker_and_one_binding(self) -> None:
        self._exercise("live")

    def test_loss_before_hydrating_withholds_work(self) -> None:
        self._exercise("before")

    def test_loss_during_model_preserves_accounting(self) -> None:
        self._exercise("during")

    def _exercise(self, outage: str) -> None:
        for role in ("memoriesql_application", "memoriesql_worker"):
            self.assertEqual(
                self.db.execute(
                    "SELECT has_column_privilege(%s,'memoriesql.semantic_tasks',"
                    "'input_payload','SELECT'), has_column_privilege(%s,"
                    "'memoriesql.semantic_tasks','status','SELECT')",
                    (role, role),
                ).fetchone(),
                (False, True),
            )
        f = self.fixture
        authority = PostgresSourceEnrollment(
            self.db, credential_sha256=f.secret_hash, workspace_id=f.workspace
        )
        enrolled = authority.enroll(
            EnrollExactSource(
                request_id=uuid4(),
                source_system="core-memory",
                object_kind="engine_scope",
                external_object_id="launch-notes",
                source_schema_version=1,
                exact_source_confirmed=True,
            )
        )
        scope, source = agent_relation_fixtures.explicit_scope(
            self.db, f, enrolled=(enrolled.access_scope_id, enrolled.source_object_id)
        )
        binding = KernelCaptureBinding(
            tenant_id=f.tenant,
            workspace_id=f.workspace,
            access_scope_id=scope,
            source_object_id=source,
            expected_source_object_schema_version=1,
        )
        producer = fixture_policy(self.db, f, source)

        def host(label: str = "launch-notes") -> PostgresEngineCapture:
            return PostgresEngineCapture(
                self.db,
                credential_sha256=f.secret_hash,
                binding=binding,
                producer_policy_id=producer,
                engine_scope=label,
                engine_workspace="fiction",
            )

        prefix = "Café 🛟 "
        suffix = "The fictional rollout starts on Friday."
        text = prefix + suffix
        spans = tuple(
            EngineChunkSpan(
                chunk_id=uuid4(),
                byte_start=len(text[:k].encode()),
                byte_end=len(text[: k + len(piece)].encode()),
                char_start=k,
                char_end=k + len(piece),
                chunk_sha256=digest(piece.encode()),
            )
            for k, piece in [(0, prefix), (len(prefix), suffix)]
        )
        args: dict[str, Any] = dict(
            event_id=uuid4(),
            text=text,
            event_sha256=digest(text.encode()),
            chunks=spans,
            occurred_at=datetime(2026, 10, 4, 12, tzinfo=UTC),
        )
        with self.assertRaises(PermissionError):
            host("different-source").submit(**args)
        fictional_live_event(self.db, source, "fiction", args["event_id"], text)
        bound = host().submit(**args)

        # Before acceptance, proof must already match the normalized event,
        # even though no canonical citation yet exists.
        def proof() -> bool:
            row = self.db.execute(
                "SELECT memoriesql.native_event_live_v1(tenant_id,workspace_id,"
                "source_object_id,event_id,external_event_id,source_revision_key) "
                "FROM memoriesql.source_events WHERE event_id=%s",
                (bound.event_id,),
            ).fetchone()
            assert row is not None
            return bool(row[0])

        self.assertTrue(proof())
        for forged in ("0" * 64, "invalid", None):
            self.db.execute(
                "UPDATE memoriesql_claim_guard.fixture SET event_sha256=%s "
                "WHERE engine_event_id=%s",
                (forged, args["event_id"]),
            )
            self.assertFalse(proof())
        self.db.execute(
            "UPDATE memoriesql_claim_guard.fixture SET event_sha256=%s WHERE engine_event_id=%s",
            (args["event_sha256"], args["event_id"]),
        )
        self.assertTrue(proof())
        replay = host().submit(**args)
        self.assertEqual(
            (replay.source_unit_id, replay.task_id),
            (bound.source_unit_id, bound.task_id),
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(host().bind_accepted(**args), "pending")
        changed = spans[0].model_copy(update={"chunk_id": uuid4()})
        with self.assertRaises((ValueError, psycopg.Error)):
            host().submit(**(args | {"chunks": (changed, spans[1])}))
        for field in ("task_id", "event_id", "bead_id", "source_unit_id"):
            with self.subTest(field=field), self.assertRaises(PermissionError):
                host().activate(
                    bound.model_copy(update={field: uuid4()}),
                    dispatch_policy_id=f.policies[source],
                    vocabulary=test_authored_relations.VOCABULARY,
                )

        def approve(event: UUID) -> Any:
            return host().activate_pending(
                engine_event_id=event,
                task_id=bound.task_id,
                bead_id=bound.bead_id,
                source_unit_id=bound.source_unit_id,
                dispatch_policy_id=f.policies[source],
                vocabulary=test_authored_relations.VOCABULARY,
            )

        with self.assertRaises(PermissionError):
            approve(uuid4())
        expected: dict[str, Any] = dict(
            expected_bead_id=bound.bead_id,
            expected_task_id=bound.task_id,
            expected_source_unit_id=bound.source_unit_id,
        )
        with self.assertRaises(ValueError):
            host().bind_accepted(**args, expected_task_id=bound.task_id)
        with self.assertRaises(PermissionError):
            host().bind_accepted(**(args | {"event_id": uuid4()}), **expected)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM memoriesql.logical_unit_materializations WHERE access_scope_id=%s",
                (scope,),
            ).fetchone(),
            (1,),
        )
        activation = approve(args["event_id"])
        self.assertEqual(
            host()
            .activate(
                bound,
                dispatch_policy_id=f.policies[source],
                vocabulary=test_authored_relations.VOCABULARY,
            )
            .execution_task_id,
            activation.execution_task_id,
        )
        f.activation = activation
        f.statement_text = suffix
        f.mentions = []
        f.plan = lambda extras, bead, _: f.add_claim(
            extras, bead, "fictional rollout", "day", "Friday"
        )
        f.steps = []

        def withdraw() -> None:
            deleted = self.db.execute(
                "DELETE FROM memoriesql_claim_guard.fixture WHERE engine_event_id=%s",
                (args["event_id"],),
            )
            self.assertEqual(deleted.rowcount, 1)

        calls = 0

        def respond(messages: Any, info: Any) -> Any:
            nonlocal calls
            calls += 1
            self.assertNotEqual(outage, "before")
            if outage == "during":
                withdraw()
            return f.response(messages, info)

        if outage == "before":
            withdraw()
        with member_worker(self):
            worker = asyncio.run(f.worker(respond).run_once())
        if outage != "live":
            self.assertEqual(calls, int(outage == "during"))
            self.assertEqual(
                self.db.execute(
                    "SELECT count(*) FROM memoriesql.model_provider_request_intents "
                    "WHERE task_id=%s",
                    (activation.execution_task_id,),
                ).fetchone(),
                (calls,),
            )
            self.assertEqual(
                self.db.execute(
                    "SELECT count(*) FROM memoriesql.model_usage_events u "
                    "JOIN memoriesql.model_provider_request_intents i USING (tenant_id,request_id) "
                    "WHERE i.task_id=%s",
                    (activation.execution_task_id,),
                ).fetchone(),
                (calls,),
            )
            self.assertEqual(f.inspect(bound.bead_id).outcome, "unavailable")
            if outage == "before":
                self.assertEqual(worker.task_status, "policy_paused", worker)
            return
        self.assertEqual(worker.task_status, "succeeded", worker)
        self.assertEqual(host().bind_accepted(**args, **expected), "bound")
        self.assertEqual(host().bind_accepted(**args), "already_bound")
        self.assertEqual([c.value for c in f.inspect(bound.bead_id).claims], ["Friday"])
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM memoriesql.engine_event_evidence WHERE source_object_id=%s",
                (source,),
            ).fetchone(),
            (1,),
        )
        self._assert_candidate_dependencies(bound.bead_id, withdraw)
        fictional_live_event(self.db, source, "fiction", args["event_id"], text)
        authority.revoke(
            RevokeExactSource(
                request_id=uuid4(),
                source_object_id=source,
                reason="End this fictional test.",
            )
        )
        with self.assertRaises(PermissionError):
            host().bind_accepted(**args)
        with self.assertRaises(PermissionError):
            host().activate(
                bound,
                dispatch_policy_id=f.policies[source],
                vocabulary=test_authored_relations.VOCABULARY,
            )

    def _assert_candidate_dependencies(
        self, friday: UUID, withdraw: Callable[[], None]
    ) -> None:
        """Deny cached claim state from either a missing peer or event evidence."""

        f = self.fixture

        def note(value: str) -> Any:
            with member_worker(self):
                return f.author(
                    f"The fictional rollout starts on {value}.",
                    f"candidate-{value.lower()}",
                    plan=lambda extras, bead, _: f.add_claim(
                        extras, bead, "fictional rollout", "day", value
                    ),
                )

        monday, tuesday, thursday = note("Monday"), note("Tuesday"), note("Thursday")
        text = "A fictional check refers to the rollout."

        def pin(candidate: UUID, key: str, state: str) -> Any:
            receipt = f.activate(f.unit(text, key), key, (candidate,))
            task = receipt.execution_task_id
            self.assertEqual(
                self.db.execute(
                    "SELECT relation_candidates#>>'{0,claims,0,state_at_activation}' "
                    "FROM memoriesql.complete_input_executions WHERE execution_task_id=%s",
                    (task,),
                ).fetchone(),
                (state,),
            )
            return task

        def run(n: int) -> dict[UUID, str]:
            f.plan = None
            f.mentions = []
            f.steps = []
            f.statement_text = text
            result = {}
            with member_worker(self):
                for _ in range(n):
                    settled = asyncio.run(f.worker().run_once())
                    result[settled.task_id] = settled.task_status
            return result

        def supersede(
            first: UUID, second: UUID, key: str, evidence: tuple[Any, ...] = ()
        ) -> None:
            f.lifecycle.record_claim_event(
                RecordClaimEvent(
                    idempotency_key=key,
                    claim_id=f.claim_ids(first)[0],
                    action="supersede",
                    related_claim_id=f.claim_ids(second)[0],
                    reason="The owner confirmed this fictional change of day.",
                    expected_last_event_id=None,
                    evidence=evidence,
                )
            )

        # Both independent claims are still live in the second pair. Only
        # the evidence on its lifecycle event depends on the native store.

        proof = f.engine_claim_endpoint(friday, uuid4()).evidence
        supersede(monday, friday, "candidate-peer")
        supersede(tuesday, thursday, "candidate-event", (proof,))
        first = pin(monday, "candidate-live", "superseded")
        self.assertEqual(run(1), {first: "succeeded"})
        peer = pin(monday, "candidate-peer-only", "superseded")
        event = pin(tuesday, "candidate-event-only", "superseded")
        clean = pin(thursday, "candidate-independent", "current")
        withdraw()
        self.assertEqual(
            run(3), {peer: "policy_paused", event: "policy_paused", clean: "succeeded"}
        )
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM memoriesql.model_provider_request_intents WHERE task_id IN (%s,%s)",
                (peer, event),
            ).fetchone(),
            (0,),
        )
