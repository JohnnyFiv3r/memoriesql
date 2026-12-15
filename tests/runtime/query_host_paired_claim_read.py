"""Owner-authorized claim navigation from evidence delivered to a paired agent."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
from uuid import UUID, uuid4

from memoriesql.application.engine_claim_lifecycle import _prepare_claim_event
from memoriesql.application.relation_lifecycle import RecordClaimEvent
from memoriesql.application.source_enrollment import (
    EnrollExactSource,
    RevokeExactSource,
)
from memoriesql.cli import main as cli_main
from memoriesql.infrastructure.postgres.source_enrollment import (
    PostgresSourceEnrollment,
)
from memoriesql.infrastructure.results_broker import admin
from memoriesql.infrastructure.results_broker.client import BrokerTransport

if TYPE_CHECKING:
    from tests.runtime import agent_relation_fixtures
    from tests.runtime import query_host_acceptance as host
    from tests.runtime import test_agent_sql_results as sql_results
else:
    import agent_relation_fixtures
    import query_host_acceptance as host
    import test_agent_sql_results as sql_results


UNAVAILABLE = {"contract_version": 1, "outcome": "unavailable"}
ORIGINAL = "The fictional launch opens Friday at Dock Four."
REPLACEMENT = "The fictional launch now opens Monday."
STATEMENTS = """
SELECT s.text, s.statement_id, ss.evidence_ref, ss.source_unit_id, ss.content_sha256
FROM memory_v1.statements s
JOIN memory_v1.statement_sources ss ON ss.statement_id = s.statement_id
WHERE s.text = $1
"""


class PairedClaimRead(host.QueryHostHarness):
    def enroll(self, label: str) -> tuple[UUID, UUID]:
        enrolled = self.authority.enroll(
            EnrollExactSource(
                request_id=uuid4(),
                source_system="core-memory",
                object_kind="engine_scope",
                external_object_id=label,
                source_schema_version=1,
                exact_source_confirmed=True,
            )
        )
        return agent_relation_fixtures.explicit_scope(
            self.db,
            self.fixture,
            enrolled=(enrolled.access_scope_id, enrolled.source_object_id),
        )

    def author_claims(
        self,
        scope: UUID,
        source: UUID,
        text: str,
        key: str,
        slots: dict[str, str],
    ) -> UUID:
        def claims(extras: Any, bead: Any, _: Any) -> None:
            for slot, value in slots.items():
                self.fixture.add_claim(extras, bead, "fictional launch", slot, value)

        with patch.object(self.fixture, "scope", scope):
            bead: UUID = self.fixture.author(text, key, source=source, plan=claims)
            return bead

    def claim_request(
        self, run: dict[str, Any], text: str, *, second_text: str | None = None
    ) -> dict[str, Any]:
        sql = (
            STATEMENTS
            if second_text is None
            else STATEMENTS.replace("s.text = $1", "s.text = $1 OR s.text = $2")
        )
        query = json.loads(self.query_bytes(run, sql))
        expected = [text] if second_text is None else [text, second_text]
        query["page_size"] = len(expected)
        query["parameters"] = [
            {"position": n, "type": "text", "value": value}
            for n, value in enumerate(expected, 1)
        ]
        reply = json.loads(self.transport().handle(json.dumps(query).encode()))
        self.assertEqual(reply["outcome"], "available", reply)
        self.assertFalse(reply["page"]["has_more"])
        rows = reply["page"]["rows"]
        self.assertCountEqual([item["values"][0] for item in rows], expected)
        (row,) = [item for item in rows if item["values"][0] == text]
        actual, statement, evidence, unit, digest = row["values"]
        self.assertEqual(actual, text)
        return {
            "contract_version": 1,
            "source_object_id": str(self.source),
            "run_ref": run["run_ref"],
            "statement_id": statement,
            "origin": {
                "result": {
                    k: reply["result"][k] for k in ("result_id", "content_digest")
                },
                "access": {"kind": "standalone"},
            },
            "source": {
                "kind": "source",
                "ref": evidence,
                "unit_ref": unit,
                "content_sha256": digest,
            },
        }

    def configure(
        self, enabled: bool | None, revision: int, *, agent: bool = False
    ) -> None:
        selected = self.root / "claim-read.json"
        selected.write_text(
            json.dumps(
                {
                    "contract_version": 1,
                    "source_object_id": str(self.source),
                    "pairing_grant_id": str(self.grant),
                    **(
                        {"enabled": enabled, "expected_revision": revision}
                        if enabled is not None
                        else {}
                    ),
                }
            ),
            encoding="utf-8",
        )
        with patch.dict(
            os.environ,
            {
                "MEMORIESQL_DATABASE_URL": self.admin_url,
                "MEMORIESQL_LOCAL_CREDENTIAL": self.agent_secret
                if agent
                else host.HUMAN_SECRET,
                "MEMORIESQL_WORKSPACE_ID": str(self.fixture.workspace),
            },
        ):
            status, output = self.operator(
                cli_main,
                ["sources", "claim-read", "--request-file", str(selected), "--json"],
            )
        reply = json.loads(output)
        if agent:
            self.assertNotEqual(status, 0)
            self.assertNotIn("receipt", reply)
        else:
            self.assertEqual(status, 0, reply)
            self.assertEqual(
                reply["receipt"],
                {
                    "contract_version": 1,
                    "outcome": "configured",
                    "enabled": bool(enabled),
                    "revision": revision + (enabled is not None),
                },
            )

    def read_claims(
        self, request: dict[str, Any], secret: str | None = None
    ) -> dict[str, Any]:
        return self.send_claim(self.transport(secret), request)

    def send_claim(
        self, transport: BrokerTransport, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Send one ordinary paired-agent read to the provisioned broker."""
        reply = transport.read("claim_candidates", json.dumps(payload).encode())
        answer: dict[str, Any] = json.loads(reply)
        return answer

    def assert_other_origin_lease(self, second_scope: UUID, second_text: str) -> None:
        # This principal can read both scopes, with claim navigation enabled
        # exclusively on the first. Only the second read lease will expire.
        pairing, secret = self.pair_agent(host.AGENT_CAPABILITIES)
        lease = uuid4()
        issued = self.fixture.now
        ends = issued + timedelta(hours=1)
        row = self.db.execute(
            "SELECT paired_principal_id FROM memoriesql.pairing_grants WHERE pairing_grant_id=%s",
            (pairing,),
        ).fetchone()
        assert row is not None
        principal = row[0]
        with self.db.transaction():
            self.fixture.begin()
            self.db.execute(
                "SELECT memoriesql.revise_pairing_grant(%s,1,%s,%s,'active',%s,%s,%s)",
                (
                    pairing,
                    host.AGENT_CAPABILITIES,
                    [self.scope, second_scope],
                    issued,
                    ends,
                    issued,
                ),
            )
            self.db.execute(
                "SELECT memoriesql.create_access_grant(%s,%s,%s,%s,%s,%s)",
                (lease, principal, second_scope, ["read"], issued, ends),
            )
        with (
            patch.object(self, "grant", pairing),
            patch.object(self, "agent_secret", secret),
        ):
            self.configure(True, 0)
            run = self.start()
            mixed = self.claim_request(run, ORIGINAL, second_text=second_text)
            self.assertEqual(self.read_claims(mixed)["outcome"], "available")
            with self.db.transaction():
                self.fixture.begin()
                self.db.execute(
                    "WITH stamp AS (SELECT clock_timestamp() AS t) SELECT "
                    "memoriesql.revise_access_grant(%s,1,%s,'active',t,"
                    "t+interval '100 milliseconds',t) FROM stamp",
                    (lease, ["read"]),
                )
            self.db.execute("SELECT pg_sleep(0.12)")
            self.assertEqual(self.read_claims(mixed), UNAVAILABLE)
            fresh = self.claim_request(run, ORIGINAL)
            self.assertEqual(self.read_claims(fresh)["outcome"], "available")

    def assert_named_redelivery(self, request: dict[str, Any]) -> None:
        def send(run_ref: str, kind: str, **fields: Any) -> dict[str, Any]:
            content = {
                "contract_version": 1,
                "run_ref": run_ref,
                "step_key": str(uuid4()),
                "kind": kind,
                **fields,
            }
            reply: dict[str, Any] = json.loads(
                self.transport().handle(json.dumps(content).encode())
            )
            self.assertEqual(reply["outcome"], "available", reply)
            return reply

        pin = request["origin"]["result"]
        original = request["run_ref"]
        append = send(
            original,
            "checkpoint",
            investigation_id=None,
            branch_id=None,
            expected_head=None,
            question="Which fictional launch day was corrected?",
            progress={"status": "paused", "note": "Keep the Friday evidence."},
            findings=[],
            roots=[request["origin"]],
        )
        saved = send(
            original,
            "save_checkpoint",
            access={
                "checkpoint": append["branch"]["head"],
                "basis": {"kind": "automatic"},
            },
            name="fictional-launch-claim",
        )["save"]
        # Exercise named retention after the original standalone lifetime ends.
        clock = sql_results.AgentSqlResults(methodName="runTest")
        clock.db = self.db
        clock.expire_refinement_parent(pin["result_id"])
        self.assertEqual(self.read_claims(request), UNAVAILABLE)
        code, output = self.operator(admin.close_run, self.config_path, UUID(original))
        self.assertEqual(code, 0, output)
        consumer = self.start()["run_ref"]
        self.assertNotEqual(consumer, original)
        selector = {
            "investigation_id": saved["investigation_id"],
            "name": saved["name"],
        }
        resolved = send(consumer, "resolve_save", **selector)
        manifest = send(consumer, "read_checkpoint", access=resolved["access"])
        (context,) = manifest["root_contexts"]
        self.assertEqual(context["basis"]["kind"], "named_save")
        anchored = request | {
            "run_ref": consumer,
            "origin": {"result": pin, "access": context},
        }
        self.assertEqual(self.read_claims(anchored), UNAVAILABLE)
        page = send(consumer, "reuse_result", result=pin, access=context, page_size=1)
        (row,) = page["page"]["rows"]
        self.assertEqual(row["values"][1], request["statement_id"])
        self.assertIn(request["source"], row["evidence_refs"])
        self.assertEqual(page["access_bases"][0]["context"], context)
        self.assertEqual(
            {c["value"] for c in self.read_claims(anchored)["candidates"]},
            {"Friday", "Dock Four"},
        )
        self.assertEqual(self.read_claims(request | {"run_ref": consumer}), UNAVAILABLE)
        send(
            consumer,
            "release_save",
            expected_save_revision=saved["revision"],
            **selector,
        )
        self.assertEqual(self.read_claims(anchored), UNAVAILABLE)
        code, output = self.operator(admin.close_run, self.config_path, UUID(consumer))
        self.assertEqual(code, 0, output)

    def test_owner_opt_in_evidence_and_current_replacement(self) -> None:
        self.authority = PostgresSourceEnrollment(
            self.db,
            credential_sha256=self.fixture.secret_hash,
            workspace_id=self.fixture.workspace,
        )
        self.scope, self.source = self.enroll("paired-claims-release")
        self.grant, self.agent_secret = self.pair_agent(host.AGENT_CAPABILITIES)
        _, other_agent = self.pair_agent(host.AGENT_CAPABILITIES)

        old = self.author_claims(
            self.scope,
            self.source,
            ORIGINAL,
            "claims-original",
            {"day": "Friday", "location": "Dock Four"},
        )
        new = self.author_claims(
            self.scope,
            self.source,
            REPLACEMENT,
            "claims-replacement",
            {"day": "Monday"},
        )
        secondary_scope, secondary_source = self.enroll("paired-claims-foreign")
        changed = "The fictional launch originally required clearance from Ada."
        protected = "The later fictional clearance now belongs to Max."
        anchored = self.author_claims(
            self.scope, self.source, changed, "claims-local-contact", {"contact": "Ada"}
        )
        foreign = self.author_claims(
            secondary_scope,
            secondary_source,
            protected,
            "claims-foreign-contact",
            {"contact": "Max"},
        )
        ada = self.fixture.engine_claim_endpoint(anchored, self.source, "Ada")
        max_ = self.fixture.engine_claim_endpoint(foreign, secondary_source, "Max")
        assert ada.claim is not None and max_.claim is not None
        self.fixture.lifecycle.record_claim_event(
            RecordClaimEvent(
                idempotency_key="paired-claims.cross-enrollment",
                action="supersede",
                claim_id=ada.claim.claim_id,
                related_claim_id=max_.claim.claim_id,
                reason="The other fictional enrollment names the successor.",
                evidence=(ada.evidence, max_.evidence),
            )
        )
        friday = self.fixture.engine_claim_endpoint(old, self.source, "Friday")
        monday = self.fixture.engine_claim_endpoint(new, self.source, "Monday")
        self.fixture.lifecycle.record_claim_event(
            _prepare_claim_event(
                record_key=f"edge:repl:{monday.chunk_id}:{friday.chunk_id}",
                arrow="repl",
                origin=monday,
                target=friday,
                reviewed_reason="The fictional launch owner confirmed Monday.",
                expected_last_event_id=None,
            )
        )

        self.serve_in_process()
        run = self.start()
        original_request = self.claim_request(run, ORIGINAL)
        revised_request = self.claim_request(run, REPLACEMENT)
        self.assertEqual(self.read_claims(original_request), UNAVAILABLE)
        self.configure(None, 0)
        self.configure(True, 0, agent=True)
        self.assertEqual(self.read_claims(original_request), UNAVAILABLE)
        self.configure(True, 0)
        # The delivered local anchor is readable. Its committed successor and
        # event evidence belong to another enrollment, withholding the entire set.
        gated = self.claim_request(run, changed)
        self.assertEqual(self.read_claims(gated), UNAVAILABLE)

        old_reply = self.read_claims(original_request)
        new_reply = self.read_claims(revised_request)
        self.assertEqual(old_reply["outcome"], "available", old_reply)
        self.assertEqual(new_reply["outcome"], "available", new_reply)
        choices = {c["value"]: c for c in old_reply["candidates"]}
        self.assertEqual(set(choices), {"Friday", "Dock Four"})
        self.assertEqual(len(old_reply["candidates"]), 2)
        (current,) = new_reply["candidates"]
        self.assertEqual((current["value"], current["state"]), ("Monday", "current"))
        prior = choices["Friday"]
        self.assertEqual(
            (prior["state"], choices["Dock Four"]["state"]), ("superseded", "current")
        )
        for candidate, request in (
            (prior, original_request),
            (choices["Dock Four"], original_request),
            (current, revised_request),
        ):
            self.assertEqual(
                candidate["support"],
                [
                    {
                        "statement_id": request["statement_id"],
                        "source_unit_id": request["source"]["unit_ref"],
                        "content_sha256": request["source"]["content_sha256"],
                    }
                ],
            )
        for here, there, direction in (
            (prior, current, "outgoing"),
            (current, prior, "incoming"),
        ):
            (edge,) = here["revisions"]
            self.assertEqual(
                (edge["action"], edge["direction"], edge["related_claim_id"]),
                ("supersede", direction, there["claim_id"]),
            )
            self.assertEqual(edge["related_support"], there["support"])
            self.assertCountEqual(
                edge["evidence"], prior["support"] + current["support"]
            )

        # The other caller can read this scope but has no claim-read grant.
        self.assertEqual(self.read_claims(original_request, other_agent), UNAVAILABLE)
        other_run = self.start()
        other_request = self.claim_request(other_run, ORIGINAL)
        for altered in (
            original_request | {"run_ref": other_run["run_ref"]},
            original_request | {"origin": other_request["origin"]},
            original_request | {"origin": revised_request["origin"]},
            original_request | {"statement_id": revised_request["statement_id"]},
            original_request | {"source": revised_request["source"]},
            original_request
            | {"source": original_request["source"] | {"content_sha256": "0" * 64}},
            original_request | {"source_object_id": str(uuid4())},
        ):
            self.assertEqual(self.read_claims(altered), UNAVAILABLE)
        self.configure(False, 1)
        self.configure(None, 2)
        for request in (original_request, revised_request):
            self.assertEqual(self.read_claims(request), UNAVAILABLE)
        self.configure(True, 2)
        self.assertEqual(self.read_claims(original_request)["outcome"], "available")
        self.assert_named_redelivery(other_request)
        self.assert_other_origin_lease(secondary_scope, protected)
        self.authority.revoke(
            RevokeExactSource(
                request_id=uuid4(),
                source_object_id=self.source,
                reason="Withhold the fictional launch record.",
            )
        )
        for request in (original_request, revised_request):
            self.assertEqual(self.read_claims(request), UNAVAILABLE)
