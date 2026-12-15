"""Fresh installed owner commands review three scripted, accepted engine events."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from memoriesql.application.authorization import LocalCredential

if TYPE_CHECKING:
    from tests.runtime import query_host_acceptance as host
    from tests.runtime import test_noninheriting_member_logins as logins
    from tests.runtime.query_host_engine_capture import (
        fictional_live_event,
        member_worker,
    )
    from tests.runtime.query_host_engine_capture_correction import (
        WORKSPACE,
        EngineCaptureHarness,
    )
else:
    import query_host_acceptance as host
    import test_noninheriting_member_logins as logins
    from query_host_engine_capture import fictional_live_event, member_worker
    from query_host_engine_capture_correction import WORKSPACE, EngineCaptureHarness

# The same fictional credential bootstrap_personal_local registered in PostgresRuntime.
OWNER = "fictional orchard session for public acceptance"


class OwnerClaimReview(EngineCaptureHarness):
    def setUp(self) -> None:
        super().setUp()
        self.assertEqual(LocalCredential(OWNER).sha256(), self.fixture.secret_hash)
        self.login = logins.noninheriting_member(
            self, self.admin_url, self.db.info.dbname, logins.APPLICATION
        )
        _, self.reader = self.pair_agent(host.AGENT_CAPABILITIES)

    def cli(
        self,
        *args: str,
        body: dict[str, Any] | None = None,
        expected: int = 0,
        credential: str = OWNER,
    ) -> dict[str, Any]:
        command = [str(Path(sys.executable).with_name("memoriesql")), *args, "--json"]
        if body is not None:
            request = self.root / "review.json"
            request.write_text(json.dumps(body))
            command.extend(("--request-file", str(request)))
        result = subprocess.run(
            command,
            cwd=self.root,
            capture_output=True,
            timeout=20,
            check=False,
            env={
                "PATH": os.environ["PATH"],
                "PYTHONDONTWRITEBYTECODE": "1",
                "MEMORIESQL_DATABASE_URL": self.login,
                "MEMORIESQL_LOCAL_CREDENTIAL": credential,
                "MEMORIESQL_WORKSPACE_ID": str(self.fixture.workspace),
            },
        )
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.returncode, expected, result.stdout)
        return dict(json.loads(result.stdout))

    def pin(self, bead: UUID) -> dict[str, str]:
        stored = self.cli("inspect", str(bead))["bead"]
        (statement,) = stored["meaning"]["statements"]
        (unit,) = statement["evidence"]
        return dict(
            statement_id=statement["statement_id"],
            source_unit_id=unit["source_unit_id"],
            content_hash=unit["content_sha256"],
        )

    def claims(self, bead: UUID, *args: str) -> dict[str, Any]:
        history = self.cli("claims", "inspect", str(bead), *args)
        return {c["slot"]: c for c in history["claims"]}

    def test_owner_disputes_confirms_and_retracts_assessed_relationship(self) -> None:
        f = self.fixture
        original = self.capture(
            "The Friday rollout plan limits Friday access to staff.",
            5,
            {"audience": "staff"},
        )
        copy = self.capture(
            "Briefing copied from the Friday rollout plan: staff only.",
            6,
            {"briefing": "staff only"},
        )
        a, b = copy.bead_id, original.bead_id
        pa, pb = self.pin(a), self.pin(b)
        before_assessment = self.cli("claims", "inspect", str(a))
        pre_link = ("--known-at", before_assessment["known_at"])
        baseline = {c["slot"]: c for c in before_assessment["claims"]}
        independent = self.claims(b)
        f.activate_relations(a, (b,), key="owner.assess")
        f.propose(
            lambda packet: [
                f.proposal(
                    packet,
                    "derived_from",
                    f.endpoint(packet, a, 0),
                    f.endpoint(packet, b, 0),
                    basis="agent_inferred",
                )
            ]
        )
        with member_worker(self):
            f.run_relations()
        inspect = ("relationship-review", "inspect")
        record = ("relationship-review", "record", str(a))
        submit = (*record, "--confirm")
        self.cli(*inspect, str(a), expected=2, credential=self.reader)
        (edge,) = self.cli(*inspect, str(a))["relations"]
        self.assertEqual(
            (edge["kind"], edge["acceptance"], edge["support_eligible"]),
            ("assessed", "accepted", True),
        )
        # A mixed v1 response cannot represent this relationship. The
        # protected owner claim history still names the exact statements.
        self.assertEqual(f.inspect(a).outcome, "unavailable")
        self.assertEqual(self.claims(a), baseline)
        self.assertEqual(self.claims(a, *pre_link), baseline)
        self.assertEqual(self.claims(b), independent)
        claim_inspect = ("claims", "inspect", str(a))
        claim_record = ("claims", "record", str(a), "--confirm")
        self.cli(*claim_inspect, credential=self.reader, expected=2)
        reaffirm = dict(
            action="reaffirm",
            claim_id=baseline["briefing"]["claim_id"],
            idempotency_key="owner.reaffirm-briefing",
            reason="The briefing itself still says staff only.",
            evidence=[pa],
            expected_last_event_id=None,
        )
        self.cli(*claim_record, body=reaffirm, credential=self.reader, expected=2)

        dispute = dict(
            contract_version=1,
            expected_schema_version=30,
            idempotency_key="briefing.dispute",
            relation_id=edge["relation_id"],
            action="dispute",
            reason="The copy could have come from a different plan.",
            effective_at=None,
            evidence=[pa, pb],
            expected_head_token=edge["head_token"],
        )
        self.cli(*record, body=dispute, expected=3)
        self.cli(*submit, body=dispute, expected=2, credential=self.reader)
        for pins in ([pa], [pb], [pa, {**pb, "content_hash": "0" * 64}]):
            self.cli(*submit, body={**dispute, "evidence": pins}, expected=2)
        first = self.cli(*submit, body=dispute)["receipt"]
        self.assertEqual(
            (first["state"], first["support_eligible"], first["replayed"]),
            ("disputed", False, False),
        )
        review = self.cli(*inspect, str(b))
        (changed,) = review["relations"]
        self.assertEqual(changed["support_reason"], "disputed")
        self.assertEqual(changed["events"][0]["reason"], dispute["reason"])
        self.assertEqual(changed["head_token"], first["head_token"])
        before_change = self.cli(*claim_inspect)
        self.assertEqual(
            set(before_change),
            {
                "contract_version",
                "outcome",
                "bead_id",
                "known_at",
                "claims",
                "authored_claim_events",
            },
        )
        self.assertEqual(before_change["claims"], [baseline["briefing"]])
        self.assertNotIn("root", json.dumps(before_change))
        recorded = self.cli(*claim_record, body=reaffirm)["receipt"]
        self.assertFalse(recorded["replayed"])
        self.assertEqual(
            self.cli(*claim_record, body=reaffirm)["receipt"],
            {**recorded, "replayed": True},
        )
        reviewed_claims = self.claims(a)
        (change,) = reviewed_claims["briefing"]["events"]
        self.assertEqual(
            (change["action"], change["event_id"]),
            ("reaffirm", recorded["claim_event_id"]),
        )
        earlier = ("--known-at", before_change["known_at"])
        self.assertEqual(self.claims(a, *earlier), baseline)
        self.assertEqual(self.claims(b), independent)
        self.assertEqual(self.cli(*inspect, str(b))["relations"], [changed])
        self.assertEqual(
            self.cli(*submit, body=dispute)["receipt"], {**first, "replayed": True}
        )
        conflict = self.cli(*submit, body={**dispute, "reason": "Changed."}, expected=3)
        self.assertEqual(conflict["error"], "idempotency_conflict")
        confirm = {
            **dispute,
            "action": "confirm",
            "idempotency_key": "briefing.confirm",
            "reason": "The briefing explicitly names the Friday plan.",
        }
        self.assertEqual(
            self.cli(*submit, body=confirm, expected=3)["error"], "head_conflict"
        )
        confirm["expected_head_token"] = changed["head_token"]

        # The same owner and unchanged claim records do not suffice after
        # either native dependency disappears. Even replay must reauthorize.
        for event in (copy, original):
            self.db.execute(
                "DELETE FROM memoriesql_claim_guard.fixture WHERE engine_event_id=%s",
                (event.native_event,),
            )
            for bead in (a, b):
                self.cli(*inspect, str(bead), expected=2)
            self.cli(*submit, body=confirm, expected=2)
            self.cli(*submit, body=dispute, expected=2)
            # The copied briefing depends on its own source and the plan.
            # Its missing source does not make the plan depend on the copy.
            for cutoff in ((), earlier, pre_link):
                hidden = self.cli(*claim_inspect, *cutoff, expected=2)
                self.assertEqual(hidden["outcome"], "unavailable")
                self.assertEqual(hidden["claims"], [])
                self.assertIsNone(hidden["bead_id"])
            self.cli(*claim_record, body=reaffirm, expected=2)
            if event is copy:
                self.assertEqual(self.claims(b), independent)
                self.assertEqual(self.claims(b, *pre_link), independent)
            else:
                self.cli("claims", "inspect", str(b), expected=2)
            fictional_live_event(
                self.db, self.source, WORKSPACE, event.native_event, event.text
            )

        restored = self.cli(*submit, body=confirm)["receipt"]
        self.assertEqual(
            (
                restored["state"],
                restored["support_eligible"],
                restored["previous_event_id"],
            ),
            ("active", True, first["relation_event_id"]),
        )
        historical = self.cli(*inspect, str(b), "--known-at", review["known_at"])
        self.assertEqual(historical["relations"][0], changed)
        withdrawn = self.cli(
            *submit,
            body={
                **dispute,
                "idempotency_key": "briefing.withdraw",
                "action": "retract",
                "reason": "Withdraw the assessed relationship permanently.",
                "expected_head_token": restored["head_token"],
            },
        )["receipt"]
        self.assertEqual(withdrawn["state"], "retracted")
        self.assertEqual(self.claims(a), reviewed_claims)
        self.assertEqual(self.claims(a, *earlier), baseline)
        self.assertEqual(f.inspect(a).outcome, "unavailable")
        retract_claim = {
            **reaffirm,
            "action": "retract",
            "idempotency_key": "owner.withdraw-briefing",
            "expected_last_event_id": recorded["claim_event_id"],
            "reason": "Withdraw the briefing claim separately.",
        }
        self.cli(*claim_record, body=retract_claim)
        self.assertEqual(self.claims(a)["briefing"]["state"], "retracted")
        self.assertEqual(self.claims(b), independent)
        blocked = self.cli(
            *submit,
            body={
                **confirm,
                "idempotency_key": "briefing.after",
                "expected_head_token": withdrawn["head_token"],
            },
            expected=3,
        )
        self.assertEqual(blocked["error"], "transition_invalid")
        for bead in (a, b):
            (final,) = self.cli(*inspect, str(bead))["relations"]
            self.assertFalse(final["support_eligible"])
            self.assertEqual(
                [e["action"] for e in final["events"]],
                ["dispute", "confirm", "retract"],
            )
            for field in (
                "relation_id",
                "acceptance_receipt_id",
                "judgment",
                "source_statements",
                "target_statements",
            ):
                self.assertEqual(final[field], edge[field])
            # Retraction preserves the evidence identity and the original
            # statement's roots, but leaves the copy without a valid root.
            self.assertEqual(final["support_reason"], "retracted")
            self.assertEqual(edge["roots_status"], "qualified")
            self.assertEqual(final["roots_status"], "indeterminate")
            self.assertIsNone(final["independent_root_count"])
            expected = []
            for item in edge["evidence"]:
                if item["statement_id"] == pa["statement_id"]:
                    item = {
                        **item,
                        "roots_status": "indeterminate",
                        "derivation_root_ids": None,
                        "roots_gap_relation_ids": [
                            {
                                "relation_id": edge["relation_id"],
                                "kind": "assessed",
                                "reason": "withdrawn",
                            }
                        ],
                    }
                expected.append(item)
            self.assertCountEqual(final["evidence"], expected)
        self.assertEqual([p["role"] for p in f.frames], ["author", "specialist"])

    def test_owner_claim_write_reauthorizes_provenance_after_preview(self) -> None:
        """Lose only the unpinned origin while M27 waits for the command key."""
        f = self.fixture
        announcement = self.capture(
            "Friday rollout opens for all customers.", 4, {"audience": "all"}
        )
        original = self.capture(
            "Friday rollout plan limits access to staff.", 5, {"audience": "staff"}
        )
        copy = self.capture(
            "Briefing copied from the Friday rollout plan: staff only.",
            6,
            {"audience": "staff"},
        )
        a, b, c = copy.bead_id, original.bead_id, announcement.bead_id
        f.activate_relations(a, (b,), key="owner.guard")
        f.propose(
            lambda packet: [
                f.proposal(
                    packet,
                    "derived_from",
                    f.endpoint(packet, a, 0),
                    f.endpoint(packet, b, 0),
                    basis="agent_inferred",
                )
            ]
        )
        with member_worker(self):
            f.run_relations()
        (edge,) = self.cli("relationship-review", "inspect", str(a))["relations"]
        self.assertTrue(edge["support_eligible"])
        copied = self.claims(a)["audience"]["claim_id"]
        initial = self.claims(c)["audience"]["claim_id"]
        pa, pc = self.pin(a), self.pin(c)

        def writes() -> tuple[int, ...]:
            row = self.db.execute("""
                SELECT (SELECT count(*) FROM memoriesql.bead_claim_events),
                    (SELECT count(*) FROM memoriesql.idempotency_receipts
                       WHERE operation_kind='bead_claim.event.v1'),
                    (SELECT count(*) FROM memoriesql.semantic_evidence_links
                       WHERE owner_kind='claim_event'),
                    (SELECT count(*) FROM memoriesql.outbox_events
                       WHERE event_kind='bead_claim.event.v1')
            """).fetchone()
            assert row is not None
            return tuple(row)

        def refuse_at_write(command: tuple[str, ...], body: dict[str, Any]) -> None:
            before = writes()
            # This lock is taken after the writer has authorized the exact
            # selected claim(s) and their pins, before checking for replay.
            key = f"{f.tenant}:bead_claim.event.v1:{body['idempotency_key']}"
            with ThreadPoolExecutor(max_workers=1) as pool:
                with self.db.transaction():
                    self.db.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,)
                    )
                    future = pool.submit(self.cli, *command, body=body, expected=2)
                    deadline = time.monotonic() + 10
                    while self.db.execute("""
                        SELECT EXISTS(
                            SELECT FROM pg_locks waiter JOIN pg_locks held
                              ON held.locktype=waiter.locktype AND held.database=waiter.database
                             AND held.classid=waiter.classid AND held.objid=waiter.objid
                             AND held.objsubid=waiter.objsubid
                            WHERE held.pid=pg_backend_pid() AND held.granted
                              AND held.locktype='advisory' AND NOT waiter.granted
                        )
                    """).fetchone() != (True,):
                        self.assertFalse(
                            future.done(), "writer never reached the idempotency lock"
                        )
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                    removed = self.db.execute(
                        "DELETE FROM memoriesql_claim_guard.fixture WHERE engine_event_id=%s",
                        (original.native_event,),
                    )
                    self.assertEqual(removed.rowcount, 1)
                # Commit the fixture change and release the lock together.
                self.assertEqual(
                    future.result(timeout=10),
                    {
                        "outcome": "unavailable",
                        "reason": "resource_unavailable",
                    },
                )
            self.assertEqual(writes(), before)
            fictional_live_event(
                self.db, self.source, WORKSPACE, original.native_event, original.text
            )

        for command, body in (
            (
                ("claims", "record", str(a), "--confirm"),
                dict(
                    action="reaffirm",
                    claim_id=copied,
                    idempotency_key="owner.confirm-briefing",
                    reason="Keep the briefing.",
                    expected_last_event_id=None,
                    evidence=[pa],
                ),
            ),
            (
                ("claims", "record", str(c), "--confirm", "--related-bead-id", str(a)),
                dict(
                    action="supersede",
                    claim_id=initial,
                    related_claim_id=copied,
                    idempotency_key="owner.briefing-update",
                    reason="Replace the announcement.",
                    expected_last_event_id=None,
                    evidence=[pc, pa],
                ),
            ),
        ):
            with self.subTest(action=body["action"]):
                refuse_at_write(command, body)
                before = writes()
                recorded = self.cli(*command, body=body)["receipt"]
                self.assertFalse(recorded["replayed"])
                after = writes()
                self.assertEqual(
                    tuple(x - y for x, y in zip(after, before, strict=True)),
                    (1, 1, len(body["evidence"]), 1),
                )
                refuse_at_write(command, body)
                self.assertEqual(
                    self.cli(*command, body=body)["receipt"],
                    {**recorded, "replayed": True},
                )
                self.assertEqual(writes(), after)
        self.assertEqual(self.claims(c)["audience"]["superseded_by"], [copied])

    def test_owner_reviews_one_sided_and_basis_only_assessments(self) -> None:
        f = self.fixture
        plan = self.capture(
            "Friday rollout plan limits access to staff.", 5, {"audience": "staff"}
        )
        briefing = self.capture(
            "Friday briefing limits access to staff.", 6, {"briefing": "staff"}
        )
        report = self.capture(
            "The briefing copied the rollout plan. This report quotes the briefing.",
            7,
            {"report": "staff"},
        )
        a, b, c = plan.bead_id, briefing.bead_id, report.bead_id
        f.activate_relations(c, (a, b), key="owner.separate-basis")

        def proposals(packet: Any) -> list[dict[str, Any]]:
            basis = f.proposal(
                packet,
                "derived_from",
                f.endpoint(packet, b, 0),
                f.endpoint(packet, a, 0),
                basis_statements=(f.basis_pin(packet, c, 0),),
            )
            basis["evidence"] = basis["evidence"][-1:]
            single = f.proposal(
                packet,
                "derived_from",
                f.endpoint(packet, c, 0),
                f.endpoint(packet, b, 0),
                basis="agent_inferred",
            )
            single["evidence"] = single["evidence"][:1]
            return [basis, single]

        f.propose(proposals)
        with member_worker(self):
            f.run_relations()
        # Supplement missing endpoints through actual authorized bead inspection
        # after assessment. The same report is a cited basis or an endpoint.
        pa, pb, pc = self.pin(a), self.pin(b), self.pin(c)
        inspect = ("relationship-review", "inspect", str(b))
        edges = self.cli(*inspect)["relations"]
        self.assertEqual(len(edges), 2)
        submit = ("relationship-review", "record", str(b), "--confirm")
        for edge in edges:
            (pin,) = edge["evidence"]
            self.assertEqual(pin["statement_id"], pc["statement_id"])
            basis_only = bool(edge["basis_statements"])
            key = "basis" if basis_only else "one-sided"
            pins = [pb, pc, pa] if basis_only else [pb, pc]
            body = dict(
                contract_version=1,
                expected_schema_version=30,
                idempotency_key=key + ".dispute",
                relation_id=edge["relation_id"],
                action="dispute",
                reason="The report may be mistaken.",
                effective_at=None,
                evidence=pins,
                expected_head_token=edge["head_token"],
            )
            # The separate basis bead alone cannot govern the b-to-a edge.
            if basis_only:
                self.cli(
                    "relationship-review",
                    "record",
                    str(c),
                    "--confirm",
                    body=body,
                    expected=2,
                )
            else:
                self.cli(*submit, body={**body, "evidence": [*pins, pa]}, expected=2)
            for rejected in (
                [pc],
                [p for p in pins if p != pc],
                [{**pb, "content_hash": "0" * 64}, *pins[1:]],
                [{**pb, "source_unit_id": pc["source_unit_id"]}, *pins[1:]],
            ):
                self.cli(*submit, body={**body, "evidence": rejected}, expected=2)
            first = self.cli(*submit, body=body)["receipt"]
            self.assertEqual(first["state"], "disputed")
            self.assertFalse(first["support_eligible"])
            confirmed = self.cli(
                *submit,
                body={
                    **body,
                    "idempotency_key": key + ".confirm",
                    "action": "confirm",
                    "reason": "Both endpoints and the original report have been reviewed.",
                    "expected_head_token": first["head_token"],
                },
            )["receipt"]
            self.assertTrue(confirmed["support_eligible"])
            self.assertEqual(confirmed["previous_event_id"], first["relation_event_id"])
            current = next(
                e
                for e in self.cli(*inspect)["relations"]
                if e["relation_id"] == edge["relation_id"]
            )
            self.assertEqual(current["evidence"], edge["evidence"])
            self.assertCountEqual(current["events"][-1]["evidence"], pins)
        self.assertCountEqual([e["direction"] for e in edges], ["incoming", "outgoing"])
        self.assertEqual([p["role"] for p in f.frames], ["author", "specialist"])

    def test_reviews_survive_sessions_and_retractions_preserve_other_branches(
        self,
    ) -> None:
        old = self.capture(
            "Friday rollout for everyone. Notify by mail.",
            5,
            {"audience": "everyone", "notice": "mail"},
        )
        new = self.capture(
            "Correction for Friday. Staff only. Notify by SMS.",
            6,
            {"audience": "staff", "notice": "SMS"},
            prior=old,
        )
        other = self.capture(
            "Friday rollout for the pilot group only.",
            7,
            {"audience": "pilot group"},
            prior=old,
        )
        # From here the operator has only bead identifiers. Discover every
        # claim, unit, hash and revision through the installed command.
        a, b, c = old.bead_id, new.bead_id, other.bead_id
        original = self.cli("claims", "inspect", str(a))
        left = {v["slot"]: v for v in original["claims"]}
        right, branch = self.claims(b), self.claims(c)
        pa, pb, pc = self.pin(a), self.pin(b), self.pin(c)
        audience = left["audience"]["claim_id"]
        staff, pilot = right["audience"]["claim_id"], branch["audience"]["claim_id"]
        first = dict(
            idempotency_key="rollout.staff",
            claim_id=audience,
            expected_last_event_id=None,
            action="supersede",
            related_claim_id=staff,
            evidence=[pa, pb],
            reason="Friday is restricted to staff.",
        )
        record = ("claims", "record", str(a), "--confirm", "--related-bead-id")
        self.cli("claims", "inspect", str(a), expected=2, credential=self.reader)
        self.cli(*record, str(b), body=first, expected=2, credential=self.reader)
        for wrong in ([pa], [pa, pc], [pa, {**pb, "content_hash": "0" * 64}]):
            denied = self.cli(
                *record, str(b), body={**first, "evidence": wrong}, expected=2
            )
            self.assertEqual(
                denied, {"outcome": "unavailable", "reason": "resource_unavailable"}
            )
        self.assertEqual(self.claims(a)["audience"]["events"], [])
        receipt = self.cli(*record, str(b), body=first)["receipt"]
        self.assertFalse(receipt["replayed"])
        self.assertEqual(
            self.cli(*record, str(b), body=first)["receipt"],
            {**receipt, "replayed": True},
        )
        changed = self.cli(
            *record, str(b), body={**first, "reason": "Different judgment."}, expected=3
        )
        self.assertEqual(changed["reason"], "claim_review_key_conflict")
        second = {
            **first,
            "idempotency_key": "rollout.pilot",
            "related_claim_id": pilot,
            "evidence": [pa, pc],
            "reason": "Retain the separate pilot restriction.",
        }
        stale = self.cli(*record, str(c), body=second, expected=3)
        self.assertEqual(stale["reason"], "claim_review_conflict")
        snapshot = self.cli("claims", "inspect", str(a))
        changed_audience = next(
            row for row in snapshot["claims"] if row["claim_id"] == audience
        )
        (change,) = changed_audience["events"]
        self.assertEqual(change["event_id"], receipt["claim_event_id"])
        self.assertEqual(change["reason"], first["reason"])
        self.assertEqual(change["origin"], "governed")
        second["expected_last_event_id"] = change["event_id"]
        self.cli(*record, str(c), body=second)
        self.cli(
            *record,
            str(b),
            body={
                **first,
                "action": "dispute",
                "claim_id": left["notice"]["claim_id"],
                "related_claim_id": right["notice"]["claim_id"],
                "idempotency_key": "rollout.notice",
                "reason": "No agreement on the notification channel.",
            },
        )
        self.assertCountEqual(
            self.claims(a)["audience"]["superseded_by"], [staff, pilot]
        )

        # Withdrawing one competing replacement cannot erase the other.
        for target, claim, pin, remaining in (
            (c, pilot, pc, [staff]),
            (b, staff, pb, []),
        ):
            self.cli(
                "claims",
                "record",
                str(target),
                "--confirm",
                body={
                    "idempotency_key": str(uuid4()),
                    "claim_id": claim,
                    "action": "retract",
                    "reason": "The reviewer withdrew this restriction.",
                    "evidence": [pin],
                    "expected_last_event_id": None,
                },
            )
            self.assertEqual(self.claims(target)["audience"]["state"], "retracted")
            latest = self.claims(a)
            self.assertEqual(latest["audience"]["superseded_by"], remaining)
            self.assertEqual(
                latest["audience"]["state"], "superseded" if remaining else "current"
            )
            self.assertEqual(latest["notice"]["state"], "disputed")
            self.assertEqual(len(latest["audience"]["events"]), 2)
        self.assertEqual(self.claims(a, "--known-at", original["known_at"]), left)
        self.assertEqual(
            self.claims(a, "--known-at", snapshot["known_at"])["audience"],
            changed_audience,
        )
        self.assertEqual(self.pin(a), pa)

        self.cli(
            "sources",
            "revoke",
            body={
                "request_id": str(uuid4()),
                "source_object_id": str(self.source),
                "reason": "Close the fictional enrollment.",
            },
        )
        self.cli(
            "claims", "inspect", str(a), "--known-at", snapshot["known_at"], expected=2
        )
        self.cli(*record, str(b), body=first, expected=2)
