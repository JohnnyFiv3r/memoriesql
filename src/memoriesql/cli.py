"""Core-owned, provider-neutral memoriesQL command line.

Commands use installed typed core contracts and their authorization-aware
Postgres adapters. They never infer identity from a terminal or import Desktop.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
from psycopg.errors import (
    InsufficientPrivilege,
    InvalidAuthorizationSpecification,
    InvalidParameterValue,
    NoDataFound,
)
from pydantic import BaseModel

from memoriesql import __version__
from memoriesql.application.assessed_relation_lifecycle import (
    AssessedRelationEventRefusal,
    BeadRelationsInspectionV3,
    InspectBeadRelationsV3,
    ProjectedAssertion,
    RecordAssessedRelationEvent,
)
from memoriesql.application.authorization import LocalCredential
from memoriesql.application.local_client_pairing import (
    LocalClientPairing,
    PairLocalClient,
    RevokeLocalClient,
)
from memoriesql.application.personal_local_initialization import (
    InitializePersonalLocal,
    PersonalLocalInitialization,
)
from memoriesql.application.relation_inspection import InspectBeadRelationsV2
from memoriesql.application.relation_lifecycle import (
    InspectBeadRelations,
    ReadClaimCandidates,
    RecordClaimEvent,
)
from memoriesql.application.source_enrollment import (
    ConfigureEnrollmentClaimRead,
    EnrollExactSource,
    GrantExactSource,
    RevokeExactSource,
)
from memoriesql.application.stored_bead_inspection import (
    InspectStoredBead,
    ReadStoredBeadEvidence,
    StoredEvidenceSelection,
)
from memoriesql.contracts import (
    CATALOG_KINDS,
    ContractNotFoundError,
    contract_inventory,
    get_contract,
)
from memoriesql.infrastructure.postgres.assessed_relation_lifecycle import (
    PostgresAssessedRelationLifecycle,
)
from memoriesql.infrastructure.postgres.local_client_pairing import (
    PairingRevisionConflict,
    PostgresLocalClientPairing,
    pairing_identities,
)
from memoriesql.infrastructure.postgres.personal_local_initialization import (
    AlreadyInitialized,
    InitializationReplayUnverifiable,
    PostgresPersonalLocalInitialization,
    initialization_identities,
)
from memoriesql.infrastructure.postgres.relation_lifecycle import (
    PostgresRelationLifecycle,
)
from memoriesql.infrastructure.postgres.source_enrollment import (
    PostgresSourceEnrollment,
    SourceAuthorityBusy,
)
from memoriesql.infrastructure.results_broker import PROTOCOL_VERSION
from memoriesql.infrastructure.results_broker.client import BrokerTransport
from memoriesql.infrastructure.results_broker.readers import DirectReadTransport
from memoriesql.infrastructure.results_broker.wire import CLAIM_READ_UNAVAILABLE
from memoriesql.query_client import (
    MAX_PARAMETER_FILE_BYTES,
    MAX_SQL_BYTES,
    ResultsTransport,
    RunStore,
    TrustedHostTransport,
    coverage_gaps,
    default_state_root,
    handle_with_retry,
    query_request,
    read_bounded,
    reuse_request,
    schema_description,
)


def _write_json(value: object, *, pretty: bool = True) -> None:
    print(
        json.dumps(
            value, ensure_ascii=True, indent=2 if pretty else None, sort_keys=True
        )
    )


def _aware_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected an ISO 8601 timestamp") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamp must include a UTC offset")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memoriesql",
        description="Inspect memoriesQL public contracts and authorized core records.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    contracts = commands.add_parser(
        "contracts", help="List bundled public contract catalogs and entries."
    )
    contracts.add_argument(
        "--kind",
        choices=CATALOG_KINDS,
        help="Limit output to one catalog kind.",
    )
    contracts.add_argument(
        "--status",
        help=(
            "Limit entries to one exact generated status. "
            "Contract status describes bundled artifacts, not current runtime "
            "execution availability."
        ),
    )
    contracts.add_argument(
        "--json", action="store_true", help="Emit stable machine-readable JSON."
    )

    contract = commands.add_parser(
        "contract", help="Show one exact contract entry by identifier."
    )
    contract.add_argument("identifier")
    contract.add_argument(
        "--json", action="store_true", help="Emit stable machine-readable JSON."
    )

    doctor = commands.add_parser(
        "doctor", help="Show core and local read configuration without connecting."
    )
    doctor.add_argument(
        "--check-database",
        action="store_true",
        help="Also run read-only schema and login-role checks against the database.",
    )
    doctor.add_argument("--json", action="store_true")

    capabilities = commands.add_parser(
        "capabilities", help="Show this artifact's static command availability."
    )
    capabilities.add_argument("--json", action="store_true")

    inspect = commands.add_parser(
        "inspect",
        help="Read one authorized stored bead (owner-only; agents use query).",
    )
    inspect.add_argument("bead_id", type=UUID)
    inspect.add_argument("--json", action="store_true")

    source = commands.add_parser(
        "source",
        help="Read one exact source selection for a bead (owner-only; agents use query).",
    )
    source.add_argument("bead_id", type=UUID)
    source.add_argument("--selection-file", required=True, type=Path)
    source.add_argument("--json", action="store_true")

    relations = commands.add_parser(
        "relations", help="Read authorized relations for one bead (owner-only)."
    )
    relations.add_argument("bead_id", type=UUID)
    relations.add_argument("--known-at", type=_aware_time)
    relations.add_argument("--json", action="store_true")

    relationships = commands.add_parser(
        "relationship-review",
        help="Inspect evidence and review assessed relationships as the local owner.",
    ).add_subparsers(dest="relationship_command", required=True)
    review = relationships.add_parser(
        "inspect",
        help="Show assessed relationships, current support, evidence and prior decisions.",
    )
    review.add_argument("bead_id", type=UUID)
    review.add_argument("--known-at", type=_aware_time)
    review.add_argument("--json", action="store_true")
    decision = relationships.add_parser(
        "record",
        allow_abbrev=False,
        help="Dispute, confirm or permanently retract an accepted relationship.",
        description=(
            "Use dispute to reject a relationship reversibly, confirm to restore support "
            "when eligible, or retract to withdraw it permanently. Each change requires "
            "a reason, evidence from both endpoints and the inspected head token."
        ),
    )
    decision.add_argument("bead_id", type=UUID)
    decision.add_argument(
        "--request-file",
        required=True,
        type=Path,
        help="RecordAssessedRelationEvent JSON for this exact decision.",
    )
    decision.add_argument(
        "--confirm", action="store_true", help="Authorize the specified action."
    )
    decision.add_argument("--json", action="store_true")

    claims = commands.add_parser(
        "claims", help="Inspect or review accepted claims as the local owner."
    ).add_subparsers(dest="claim_command", required=True)
    history = claims.add_parser(
        "inspect",
        help="Show supported claims, competing branches and recorded changes.",
    )
    history.add_argument("bead_id", type=UUID)
    history.add_argument("--known-at", type=_aware_time)
    history.add_argument("--json", action="store_true")
    record = claims.add_parser(
        "record", allow_abbrev=False, help="Append an evidence-backed owner judgment."
    )
    record.add_argument("bead_id", type=UUID)
    record.add_argument("--related-bead-id", type=UUID)
    record.add_argument("--request-file", required=True, type=Path)
    record.add_argument(
        "--confirm",
        action="store_true",
        help="Confirm this exact change. A retraction permanently withdraws its target claim.",
    )
    record.add_argument("--json", action="store_true")

    claim_candidates = commands.add_parser(
        "claim-candidates",
        help="Read claims supported by a paired agent's delivered citation.",
    )
    claim_candidates.add_argument("--request-file", required=True, type=Path)
    claim_candidates.add_argument("--json", action="store_true")

    sources = commands.add_parser(
        "sources", help="Manage one explicitly selected source with current authority."
    )
    sources.add_argument("--json", action="store_true")
    source_commands = sources.add_subparsers(dest="source_command")
    for action in ("enroll", "grant", "revoke"):
        operation = source_commands.add_parser(
            action, help=f"Submit one typed exact-source {action} request."
        )
        operation.add_argument("--request-file", required=True, type=Path)
        operation.add_argument("--json", action="store_true")

    claim_read = source_commands.add_parser(
        "claim-read",
        help="Read the source/pairing setting or set enabled at its expected revision.",
    )
    claim_read.add_argument("--request-file", required=True, type=Path)
    claim_read.add_argument("--json", action="store_true")

    init = commands.add_parser(
        "init", help="Initialize the single personal-local owner once, as an operator."
    )
    init.add_argument("--request-file", required=True, type=Path)
    init.add_argument(
        "--secret-file",
        required=True,
        type=Path,
        help="New owner-only file for the owner credential; never overwritten.",
    )
    init.add_argument("--json", action="store_true")

    clients = commands.add_parser(
        "clients", help="Pair or revoke one local agent client with current authority."
    )
    client_commands = clients.add_subparsers(dest="client_command", required=True)
    pair = client_commands.add_parser(
        "pair", help="Pair one agent client and write its new secret once to a file."
    )
    pair.add_argument("--request-file", required=True, type=Path)
    pair.add_argument(
        "--secret-file",
        required=True,
        type=Path,
        help="New owner-only file to create; never overwritten or printed.",
    )
    pair.add_argument("--json", action="store_true")
    revoke = client_commands.add_parser(
        "revoke", help="Terminally revoke one pairing grant at its current revision."
    )
    revoke.add_argument("--request-file", required=True, type=Path)
    revoke.add_argument("--json", action="store_true")
    schema = commands.add_parser(
        "schema", help="Describe the installed logical query schema and its rules."
    )
    schema.add_argument("--json", action="store_true")
    query = commands.add_parser(
        "query", help="Run one caller-authored admitted SELECT in the current run."
    )
    query.add_argument("--file", required=True, type=Path)
    query.add_argument("--parameters-file", type=Path)
    query.add_argument("--intent", required=True, choices=("discover", "enumerate"))
    query.add_argument("--view", required=True, choices=("resolved", "historical"))
    query.add_argument("--known-at", type=_aware_time)
    query.add_argument("--page-size", type=int, default=20)
    query.add_argument(
        "--new-run", action="store_true", help="Start a new run for this query."
    )
    query.add_argument("--json", action="store_true")
    result = commands.add_parser(
        "result", help="Page one retained immutable result by its exact pin."
    )
    result.add_argument("result_id", type=UUID)
    result.add_argument("--digest", required=True)
    result.add_argument("--cursor")
    result.add_argument("--page-size", type=int, default=20)
    result.add_argument(
        "--new-run", action="store_true", help="Start a new run for this page."
    )
    result.add_argument("--json", action="store_true")

    broker = commands.add_parser(
        "broker",
        help="Operate the local trusted query host, as its service user only.",
    )
    broker_commands = broker.add_subparsers(dest="broker_command", required=True)
    serve = broker_commands.add_parser(
        "serve", help="Serve the host socket until SIGTERM or SIGINT, then drain."
    )
    provision = broker_commands.add_parser(
        "provision",
        help="Create or rotate the host's database logins and private configuration.",
    )
    check = broker_commands.add_parser(
        "check", help="Check the host's configuration, logins and file integrity."
    )
    runs = broker_commands.add_parser("runs", help="List runs the host has recorded.")
    cleanup = broker_commands.add_parser(
        "cleanup", help="Run the host's expired-result cleanup once, as its operator."
    )
    close_run = broker_commands.add_parser(
        "close-run", help="Close one run the host recorded, as its operator."
    )
    for operation in (serve, provision, check, runs, cleanup, close_run):
        operation.add_argument("--config", required=True, type=Path)
    provision.add_argument("--workspace-id", type=UUID)
    provision.add_argument("--client-uid", type=int)
    provision.add_argument("--database-host")
    provision.add_argument("--database-port", type=int)
    provision.add_argument("--database-name")
    provision.add_argument("--rotate", action="store_true")
    provision.add_argument("--control-role")
    provision.add_argument("--reader-role")
    close_run.add_argument("run_ref", type=UUID)
    return parser


def _local_read_configuration(
    environment: Mapping[str, str],
) -> tuple[str, str, UUID] | None:
    database = environment.get("MEMORIESQL_DATABASE_URL")
    secret = environment.get("MEMORIESQL_LOCAL_CREDENTIAL")
    workspace = environment.get("MEMORIESQL_WORKSPACE_ID")
    if not database or not secret or not workspace:
        return None
    try:
        return database, LocalCredential(secret).sha256(), UUID(workspace)
    except ValueError:
        return None


def _client_identity(environment: Mapping[str, str]) -> tuple[str, str, UUID] | None:
    """The caller's own credential and workspace; no database URL is involved."""

    secret = environment.get("MEMORIESQL_LOCAL_CREDENTIAL")
    workspace = environment.get("MEMORIESQL_WORKSPACE_ID")
    if not secret or not workspace:
        return None
    try:
        return secret, LocalCredential(secret).sha256(), UUID(workspace)
    except ValueError:
        return None


def _query_host(environment: Mapping[str, str]) -> BrokerTransport | None:
    """The trusted query host client, when its socket is configured.

    With the socket set, reads and results go only through the host: a database
    URL in the same environment is never used as a fallback.
    """

    socket_path = environment.get("MEMORIESQL_RESULTS_SOCKET")
    identity = _client_identity(environment)
    if not socket_path or identity is None:
        return None
    secret, _credential_sha256, workspace_id = identity
    return BrokerTransport(Path(socket_path), secret, workspace_id)


def _read_core(
    command: str, request: BaseModel, environment: Mapping[str, str]
) -> dict[str, Any]:
    """One existing reader, through the host or in-process; identical bytes."""

    body = request.model_dump_json().encode("utf-8")
    if environment.get("MEMORIESQL_RESULTS_SOCKET"):
        host = _query_host(environment)
        if host is None:
            return {"outcome": "unavailable", "reason": "local_read_identity_required"}
        reply = host.read(command, body)
    else:
        configured = _local_read_configuration(environment)
        if configured is None:
            return {"outcome": "unavailable", "reason": "local_read_identity_required"}
        database, credential_sha256, workspace_id = configured
        reply = DirectReadTransport(database, credential_sha256, workspace_id).read(
            command, body
        )
    payload = json.loads(reply)
    if not isinstance(payload, dict):
        return {"outcome": "failed", "reason": "core_read_failed"}
    return payload


def _selection(path: Path) -> StoredEvidenceSelection:
    return _request_file(path, StoredEvidenceSelection)


def _request_bytes(path: Path) -> bytes:
    with path.open("rb") as file:
        data = file.read(8193)
    if len(data) > 8192:
        raise ValueError("request file exceeds 8192 bytes")
    return data


def _request_file[RequestModel: BaseModel](
    path: Path, model: type[RequestModel]
) -> RequestModel:
    return model.model_validate_json(_request_bytes(path))


def _review_fields(items: list[tuple[str, Any]]) -> dict[str, Any]:
    # Reject ambiguous instructions, including duplicate keys in evidence.
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("duplicate review field")
    return fields


def _review_supports_relationship(
    edge: ProjectedAssertion, event: RecordAssessedRelationEvent
) -> bool:
    # An assessment may cite one endpoint or only its separate basis.
    # Keep the original exact pins for every group it did cite. Supplement
    # only missing endpoints, using their immutable statement IDs. SQL
    # verifies every submitted unit/hash and all current evidence authority.
    cited = {
        (p.statement_id, p.source_unit_id, p.content_sha256) for p in edge.evidence
    }
    pins = {(p.statement_id, p.source_unit_id, p.content_hash) for p in event.evidence}
    supplemental: set[UUID] = set()
    for endpoint in (edge.source_statements, edge.target_statements):
        ids = {s.statement_id for s in endpoint}
        originals = {pin for pin in cited if pin[0] in ids}
        if originals:
            if pins.isdisjoint(originals):
                return False
        else:
            if not any(pin[0] in ids for pin in pins):
                return False
            supplemental.update(ids)
    basis = {s.statement_id for s in edge.basis_statements}
    basis_pins = {pin for pin in cited if pin[0] in basis}
    if basis_pins and pins.isdisjoint(basis_pins):
        return False
    return bool(cited & pins) and all(pin[0] in supplemental for pin in pins - cited)


def _relationship_review(
    args: argparse.Namespace, environment: Mapping[str, str]
) -> BaseModel | dict[str, Any]:
    configured = _local_read_configuration(environment)
    if configured is None or environment.get("MEMORIESQL_RESULTS_SOCKET"):
        return {"outcome": "unavailable", "reason": "local_owner_required"}

    event = None
    if args.relationship_command == "record":
        if not args.confirm:
            return {
                "outcome": "failed",
                "reason": "relationship_review_confirmation_required",
            }
        try:
            raw = json.loads(
                _request_bytes(args.request_file), object_pairs_hook=_review_fields
            )
            event = RecordAssessedRelationEvent.model_validate(raw)
            if not event.evidence:
                raise ValueError
        except (OSError, ValueError, RecursionError, OverflowError):
            return {"outcome": "failed", "reason": "invalid_relationship_review"}

    database, credential_sha256, workspace_id = configured
    unavailable = {"outcome": "unavailable", "reason": "resource_unavailable"}
    submitted = False
    try:
        with psycopg.connect(database, autocommit=True) as connection:
            lifecycle = PostgresAssessedRelationLifecycle(
                connection,
                credential_sha256=credential_sha256,
                workspace_id=workspace_id,
            )
            view = lifecycle.inspect_relations(
                InspectBeadRelationsV3(
                    contract_version=3,
                    bead_id=args.bead_id,
                    known_at=args.known_at if event is None else None,
                ),
                owner_only=True,
            )
            if event is None or not isinstance(view, BeadRelationsInspectionV3):
                return view

            # Only an accepted, incident assessment can be governed here. Bind
            # exact evidence to BOTH endpoints, even for dispute and retraction.
            for edge in view.relations:
                if edge.relation_id == event.relation_id:
                    break
            else:
                return unavailable
            if (
                edge.kind != "assessed"
                or edge.acceptance != "accepted"
                or args.bead_id not in (edge.source_bead_id, edge.target_bead_id)
            ):
                return unavailable
            if not _review_supports_relationship(edge, event):
                return unavailable

            # SQL reauthorizes under lock and resolves exact idempotent replay
            # before validating the expected head. Never preempt replay here.
            submitted = True
            receipt = lifecycle.record_event(event, owner_only=True)
            if isinstance(receipt, AssessedRelationEventRefusal):
                return unavailable if receipt.error == "unavailable" else receipt
            return {"outcome": "available", "receipt": receipt.model_dump(mode="json")}
    except (
        PermissionError,
        InsufficientPrivilege,
        InvalidAuthorizationSpecification,
        NoDataFound,
    ):
        return unavailable
    except Exception as error:
        if submitted and _commit_outcome_unknown(error):
            return {
                "outcome": "failed",
                "reason": "relationship_review_outcome_unknown",
            }
        return {"outcome": "failed", "reason": "relationship_review_failed"}


def _claim_review(
    args: argparse.Namespace, environment: Mapping[str, str]
) -> BaseModel | dict[str, Any]:
    # The paired result host has no owner mutation or claim-history route.
    configured = _local_read_configuration(environment)
    if configured is None or environment.get("MEMORIESQL_RESULTS_SOCKET"):
        return {"outcome": "unavailable", "reason": "local_owner_required"}

    event = None
    if args.claim_command == "record":
        if not args.confirm:
            return {"outcome": "failed", "reason": "claim_review_confirmation_required"}
        try:
            raw = json.loads(
                _request_bytes(args.request_file), object_pairs_hook=_review_fields
            )
            event = RecordClaimEvent.model_validate(raw)
            if (
                not event.evidence
                or not event.idempotency_key.strip()
                or "expected_last_event_id" not in event.model_fields_set
                or (event.related_claim_id is None) != (args.related_bead_id is None)
                or (
                    event.effective_at is not None
                    and event.effective_at.utcoffset() is None
                )
            ):
                raise ValueError
        except (OSError, ValueError, RecursionError):
            return {"outcome": "failed", "reason": "invalid_claim_review"}

    database, credential_sha256, workspace_id = configured
    unavailable = {"outcome": "unavailable", "reason": "resource_unavailable"}
    submitted = False
    try:
        with psycopg.connect(database, autocommit=True) as connection:
            lifecycle = PostgresRelationLifecycle(
                connection,
                credential_sha256=credential_sha256,
                workspace_id=workspace_id,
            )
            if event is None:
                return lifecycle.inspect_owner_claims(
                    InspectBeadRelations(bead_id=args.bead_id, known_at=args.known_at),
                )

            # The generic lifecycle allows additional evidence. Owner review
            # requires at least one supporting statement for EACH selected
            # claim and refuses unrelated statements. Accepted links are
            # immutable. SQL checks the exact unit/hash, present authority,
            # idempotency and revision under the native command's locks.
            targets = [(args.bead_id, event.claim_id)]
            if event.related_claim_id is not None:
                targets.append((args.related_bead_id, event.related_claim_id))
            pins = {pin.statement_id for pin in event.evidence}
            supported: set[UUID] = set()
            for bead_id, claim_id in targets:
                review = lifecycle.inspect_owner_claims(
                    InspectBeadRelations(bead_id=bead_id)
                )
                if review.outcome == "budget_exhausted":
                    return review
                statements = {
                    s.statement_id
                    for claim in review.claims
                    if claim.claim_id == claim_id
                    for s in claim.statements
                }
                if not pins.intersection(statements):
                    return unavailable
                supported.update(statements)
            if not pins <= supported:
                return unavailable

            submitted = True
            receipt = lifecycle.record_owner_claim_event(event)
            return {"outcome": "available", "receipt": receipt.model_dump(mode="json")}
    except (
        PermissionError,
        InsufficientPrivilege,
        InvalidAuthorizationSpecification,
        NoDataFound,
    ):
        return unavailable
    except psycopg.errors.UniqueViolation:
        return {"outcome": "failed", "reason": "claim_review_key_conflict"}
    except (
        psycopg.errors.SerializationFailure,
        psycopg.errors.ObjectNotInPrerequisiteState,
    ):
        return {"outcome": "failed", "reason": "claim_review_conflict"}
    except Exception as error:
        # An interrupted COMMIT may already have succeeded. Never mint a
        # replacement key, retry here, or copy server diagnostics to stdout.
        if submitted and _commit_outcome_unknown(error):
            return {"outcome": "failed", "reason": "claim_review_outcome_unknown"}
        return {"outcome": "failed", "reason": "claim_review_failed"}


def _source_authority(
    action: str, request: BaseModel, environment: Mapping[str, str]
) -> BaseModel | dict[str, str]:
    configured = _local_read_configuration(environment)
    if configured is None:
        return {"outcome": "unavailable", "reason": "local_source_authority_required"}
    database, credential_sha256, workspace_id = configured
    try:
        with psycopg.connect(database, autocommit=True) as connection:
            authority = PostgresSourceEnrollment(
                connection,
                credential_sha256=credential_sha256,
                workspace_id=workspace_id,
            )
            if action == "enroll":
                return authority.enroll(EnrollExactSource.model_validate(request))
            if action == "grant":
                return authority.grant(GrantExactSource.model_validate(request))
            if action == "claim-read":
                return authority.configure_claim_read(
                    ConfigureEnrollmentClaimRead.model_validate(request)
                )
            return authority.revoke(RevokeExactSource.model_validate(request))
    except (
        PermissionError,
        InsufficientPrivilege,
        InvalidAuthorizationSpecification,
        NoDataFound,
    ):
        return {"outcome": "unavailable", "reason": "resource_unavailable"}
    except SourceAuthorityBusy:
        # A lock timeout or a cancelled statement: nothing was written, so the
        # identical request may be retried.
        return {"outcome": "failed", "reason": "source_authority_busy"}
    except Exception:
        # Never echo source identity, credentials, connection or SQL diagnostics.
        return {"outcome": "failed", "reason": "source_authority_failed"}


def _write_new_secret(path: Path) -> str:
    """Create one owner-only secret file; refuse existing paths and symlinks."""

    secret = secrets.token_urlsafe(32)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    descriptor = os.open(path, flags, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        payload = secret.encode("ascii")
        written = 0
        while written < len(payload):
            written += os.write(descriptor, payload[written:])
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        path.unlink(missing_ok=True)
        raise
    os.close(descriptor)
    return secret


def _commit_outcome_unknown(error: BaseException) -> bool:
    """A lost connection leaves an in-flight commit unknown.

    Every error the server reports carries a SQLSTATE and means nothing
    committed; only a client-side connection failure has none.
    """

    return (
        isinstance(error, psycopg.OperationalError | psycopg.InterfaceError)
        and error.sqlstate is None
    )


def _pair_client(
    request: PairLocalClient, secret_file: Path, environment: Mapping[str, str]
) -> dict[str, object]:
    configured = _local_read_configuration(environment)
    if configured is None:
        return {"outcome": "unavailable", "reason": "local_client_authority_required"}
    database, credential_sha256, workspace_id = configured
    try:
        secret = _write_new_secret(secret_file)
    except OSError:
        return {"outcome": "failed", "reason": "secret_file_unavailable"}
    receipt: LocalClientPairing | None = None
    refusal: dict[str, object] = {
        "outcome": "failed",
        "reason": "client_pairing_failed",
    }
    try:
        connection = psycopg.connect(database, autocommit=True)
    except Exception:
        # Nothing can have committed without a connection.
        secret_file.unlink(missing_ok=True)
        return refusal
    try:
        with connection:
            receipt = PostgresLocalClientPairing(
                connection,
                credential_sha256=credential_sha256,
                workspace_id=workspace_id,
            ).pair(request, client_secret_sha256=LocalCredential(secret).sha256())
    except PermissionError:
        refusal = {"outcome": "unavailable", "reason": "resource_unavailable"}
    except Exception as error:
        # A failure after the committed pairing still reports that receipt.
        # Never echo the secret, credentials, connection or SQL diagnostics.
        if receipt is None and _commit_outcome_unknown(error):
            # The pairing may have committed: its only secret stays in the new
            # owner-only file, and the derived identifiers let the owner revoke.
            principal_id, _pairing, grant_id, _credential = pairing_identities(
                request.request_id
            )
            return {
                "outcome": "failed",
                "reason": "pairing_outcome_unknown",
                "secret_file_retained": True,
                "principal_id": str(principal_id),
                "pairing_grant_id": str(grant_id),
            }
    if receipt is None:
        # An unpaired secret authorizes nothing; do not leave it behind.
        secret_file.unlink(missing_ok=True)
        return refusal
    return {
        "outcome": "available",
        "receipt": receipt.model_dump(mode="json"),
        "secret_file_written": True,
    }


def _initialize(
    request: InitializePersonalLocal,
    secret_file: Path,
    environment: Mapping[str, str],
) -> dict[str, object]:
    database = environment.get("MEMORIESQL_DATABASE_URL")
    if not database:
        return {"outcome": "unavailable", "reason": "database_not_configured"}
    try:
        secret = _write_new_secret(secret_file)
    except FileExistsError:
        # Never read, overwrite or reuse a secret file this command did not create.
        return {"outcome": "failed", "reason": "stale_secret_file"}
    except OSError:
        return {"outcome": "failed", "reason": "secret_file_unavailable"}
    receipt: PersonalLocalInitialization | None = None
    refusal: dict[str, object] = {
        "outcome": "failed",
        "reason": "initialization_failed",
    }
    try:
        connection = psycopg.connect(database, autocommit=True)
    except Exception:
        # Nothing can have committed without a connection.
        secret_file.unlink(missing_ok=True)
        return refusal
    try:
        with connection:
            receipt = PostgresPersonalLocalInitialization(connection).initialize(
                request, session_secret_sha256=LocalCredential(secret).sha256()
            )
    except AlreadyInitialized:
        refusal = {"outcome": "unavailable", "reason": "already_initialized"}
    except InitializationReplayUnverifiable:
        refusal = {
            "outcome": "unavailable",
            "reason": "initialization_replay_unverifiable",
        }
    except PermissionError:
        refusal = {"outcome": "unavailable", "reason": "resource_unavailable"}
    except Exception as error:
        # Never echo the secret, connection string or server diagnostics.
        if receipt is None and _commit_outcome_unknown(error):
            # The owner may exist now: keep its only secret. An identical replay
            # with a new file reports whether this file is the credential.
            ids = initialization_identities(request.request_id)
            return {
                "outcome": "failed",
                "reason": "initialization_outcome_unknown",
                "secret_file_retained": True,
                "workspace_id": str(ids["workspace"]),
                "principal_id": str(ids["principal"]),
            }
    if receipt is None or receipt.replayed:
        # No credential was issued for this secret: remove it. On a replay the
        # first run's secret file remains the owner's only credential.
        secret_file.unlink(missing_ok=True)
    if receipt is None:
        return refusal
    return {
        "outcome": "available",
        "receipt": receipt.model_dump(mode="json"),
        "secret_file_written": not receipt.replayed,
    }


def _revoke_client(
    request: RevokeLocalClient, environment: Mapping[str, str]
) -> dict[str, object]:
    configured = _local_read_configuration(environment)
    if configured is None:
        return {"outcome": "unavailable", "reason": "local_client_authority_required"}
    database, credential_sha256, workspace_id = configured
    try:
        connection = psycopg.connect(database, autocommit=True)
    except Exception:
        # Nothing can have been revoked without a connection.
        return {"outcome": "failed", "reason": "client_revocation_failed"}
    try:
        with connection:
            receipt = PostgresLocalClientPairing(
                connection,
                credential_sha256=credential_sha256,
                workspace_id=workspace_id,
            ).revoke(request)
        return {"outcome": "available", "receipt": receipt.model_dump(mode="json")}
    except PairingRevisionConflict:
        return {"outcome": "failed", "reason": "pairing_revision_conflict"}
    except PermissionError:
        return {"outcome": "unavailable", "reason": "resource_unavailable"}
    except Exception as error:
        if _commit_outcome_unknown(error):
            return {"outcome": "failed", "reason": "revocation_outcome_unknown"}
        return {"outcome": "failed", "reason": "client_revocation_failed"}


def _results_transport(environment: Mapping[str, str]) -> ResultsTransport | None:
    """The query host client, else the in-process executor of a trusted host.

    The in-process executor needs the host's own database logins; it is composed
    only when every one of them is present and the socket is not configured.
    """

    if environment.get("MEMORIESQL_RESULTS_SOCKET"):
        return _query_host(environment)
    configured = _local_read_configuration(environment)
    reader_url = environment.get("MEMORIESQL_QUERY_READER_URL")
    reader_role = environment.get("MEMORIESQL_QUERY_READER_ROLE")
    if configured is None or not reader_url or not reader_role:
        return None
    control_url, credential_sha256, workspace_id = configured
    return TrustedHostTransport(
        control_url=control_url,
        reader_url=reader_url,
        reader_role=reader_role,
        pinned_profile_sha256=environment.get("MEMORIESQL_QUERY_AUTHORITY_SHA256")
        or None,
        credential_sha256=credential_sha256,
        workspace_id=workspace_id,
    )


def _emit_reply(reply: bytes, *, machine: bool) -> int:
    """Print the executor's closed reply unchanged; exit by its outcome."""

    payload = json.loads(reply)
    if machine:
        sys.stdout.write(reply.decode("utf-8") + "\n")
    else:
        _write_json(payload)
        for gap in coverage_gaps(payload):
            print(f"coverage gap: {gap}", file=sys.stderr)
        error = payload.get("error")
        if (
            payload.get("outcome") == "budget_exhausted"
            and isinstance(error, dict)
            and error.get("code") == "settlement"
            and "run_ref" not in payload
        ):
            # A refused new run: the host's expiry cleanup is overdue or failed.
            print(
                "maintenance: the trusted host must run its expired-result "
                "cleanup before new runs are admitted",
                file=sys.stderr,
            )
    outcome = payload.get("outcome")
    if outcome == "available":
        return 0
    return 2 if outcome == "unavailable" else 3


def _investigate(args: argparse.Namespace, environment: Mapping[str, str]) -> int:
    configured = _client_identity(environment)
    if configured is None:
        return _emit_result(
            {"outcome": "unavailable", "reason": "local_read_identity_required"},
            machine=args.json,
        )
    transport = _results_transport(environment)
    if transport is None:
        return _emit_result(
            {"outcome": "unavailable", "reason": "trusted_query_host_not_configured"},
            machine=args.json,
        )
    _secret, credential_sha256, workspace_id = configured
    try:
        if args.command == "query":
            sql = read_bounded(args.file, MAX_SQL_BYTES).decode("utf-8")
            parameters = (
                json.loads(read_bounded(args.parameters_file, MAX_PARAMETER_FILE_BYTES))
                if args.parameters_file is not None
                else []
            )
            if not isinstance(parameters, list):
                raise ValueError("parameters must be a JSON list")
    except (OSError, ValueError):
        return _emit_result(
            {"outcome": "failed", "reason": "invalid_query_input"}, machine=args.json
        )
    store = RunStore(
        default_state_root(environment),
        credential_sha256=credential_sha256,
        workspace_id=workspace_id,
    )
    run = store.current(transport, now=datetime.now(UTC), fresh=args.new_run)
    if isinstance(run, bytes):
        return _emit_reply(run, machine=args.json)
    if args.command == "query":
        request = query_request(
            run,
            sql=sql,
            parameters=parameters,
            intent=args.intent,
            view=args.view,
            known_at=args.known_at,
            page_size=args.page_size,
        )
    else:
        request = reuse_request(
            run,
            result_id=args.result_id,
            content_digest=args.digest,
            cursor=args.cursor,
            page_size=args.page_size,
        )
    reply = handle_with_retry(transport, request)
    store.forget_ended(reply, now=datetime.now(UTC))
    return _emit_reply(reply, machine=args.json)


# Always about the session's own login, also after SET LOCAL ROLE.
_LOGIN_PROBE = """
SELECT r.rolsuper,
       pg_catalog.pg_has_role(session_user, 'memoriesql_application', 'SET'),
       pg_catalog.pg_has_role(session_user, 'memoriesql_application', 'USAGE'),
       pg_catalog.pg_has_role(session_user, 'memoriesql_worker', 'SET'),
       pg_catalog.pg_has_role(session_user, 'memoriesql_worker', 'USAGE'),
       pg_catalog.current_setting('server_version_num')::int
FROM pg_catalog.pg_roles AS r
WHERE r.rolname = session_user
"""
_SCHEMA_PRESENT = (
    "SELECT pg_catalog.to_regclass('memoriesql.schema_migrations') IS NOT NULL"
)


def _schema_present(db: psycopg.Connection[Any]) -> bool | None:
    try:
        present = db.execute(_SCHEMA_PRESENT).fetchone()
    except psycopg.Error:
        return None
    return bool(present[0]) if present else None


def _probe_after_role_switch(
    db: psycopg.Connection[Any],
) -> tuple[tuple[Any, ...] | None, bool | None]:
    """The login probe and schema presence, from inside a switched transaction.

    A member that does not inherit the application role can execute no catalog
    function until its transaction switches role, which is what every adapter
    does first. A login that cannot switch is not ready.
    """
    try:
        with db.transaction(force_rollback=True):
            db.execute("SET LOCAL ROLE memoriesql_application")
            row = db.execute(_LOGIN_PROBE).fetchone()
            present = db.execute(_SCHEMA_PRESENT).fetchone()
    except (InsufficientPrivilege, InvalidParameterValue):
        return None, None
    return row, bool(present[0]) if present else None


def _installed_schema_version() -> int | None:
    from memoriesql.infrastructure.postgres.migration_runner import (
        MigrationError,
        discover_migrations,
    )

    try:
        return discover_migrations()[-1].version
    except MigrationError:
        return None


def _database_health(environment: Mapping[str, str]) -> dict[str, object]:
    """Read-only schema and login checks; no migration, grant or repair."""

    database = environment.get("MEMORIESQL_DATABASE_URL")
    if not database:
        return {
            "outcome": "unavailable",
            "reason": "database_not_configured",
        }
    installed = _installed_schema_version()
    row: tuple[Any, ...] | None = None
    schema_version: int | None = None
    schema_present: bool | None = None
    schema_readable = False
    try:
        with psycopg.connect(database, autocommit=True, connect_timeout=5) as db:
            db.execute("SELECT 1").fetchone()
            try:
                row = db.execute(_LOGIN_PROBE).fetchone()
                schema_present = _schema_present(db)
            except InsufficientPrivilege:
                # No catalog function is executable before a role switch.
                row, schema_present = _probe_after_role_switch(db)
            if schema_present:
                try:
                    version_row = db.execute(
                        "SELECT max(version) FROM memoriesql.schema_migrations"
                    ).fetchone()
                    schema_version = version_row[0] if version_row else None
                    schema_readable = True
                except psycopg.Error:
                    # The history is owner-only: an application login cannot
                    # read it, so the version is reported as unverified.
                    schema_version = None
    except psycopg.Error:
        # Never echo the connection string, role names or server diagnostics.
        return {
            "outcome": "failed",
            "reason": "database_unreachable",
            "database_contacted": True,
        }
    if row is None:
        row = (False, None, None, None, None, None)
    superuser, app_set, app_usage, worker_set, worker_usage, server = row
    # Adapters switch role before anything else, so a member needs the SET
    # option. Inheritance is reported: only the trusted query host's control
    # login needs it, and the host answers unavailable without it.
    application_ready = bool(superuser or app_set)
    login = {
        "superuser": bool(superuser),
        "application_role_settable": app_set,
        "application_role_inherited": app_usage,
        "worker_role_settable": worker_set,
        "worker_role_inherited": worker_usage,
        "application_ready": application_ready,
    }
    compatible = (
        None
        if schema_version is None or installed is None
        else schema_version == installed
    )
    result: dict[str, object] = {
        "database_contacted": True,
        "database": {
            "server_version_num": server,
            "schema_version": schema_version,
            "installed_schema_version": installed,
            "schema_compatible": compatible,
            "schema_compatibility": (
                "not_installed"
                if schema_present is False
                else "unverified"
                if not schema_readable
                else "unknown"
                if compatible is None
                else "compatible"
                if compatible
                else "mismatch"
            ),
            "schema_present": schema_present,
            "schema_version_readable": schema_readable,
            "login": login,
        },
    }
    if not application_ready:
        result |= {"outcome": "failed", "reason": "login_role_not_ready"}
    elif schema_present is False:
        # An empty database, for example: nothing is installed to verify.
        result |= {"outcome": "failed", "reason": "schema_not_installed"}
    elif compatible is False:
        result |= {"outcome": "failed", "reason": "schema_version_mismatch"}
    elif schema_readable and compatible is None:
        # A readable history with no version is never a passing check.
        result |= {"outcome": "failed", "reason": "schema_version_unknown"}
    elif not schema_readable:
        # Never a pass: the login is ready but compatibility is unverified. Its
        # own outcome keeps the exit status non-zero for callers that read only
        # that, without calling a usable login a failure.
        result |= {
            "outcome": "unverified",
            "database_check": "login_ready_schema_unverified",
            "notice": (
                "schema compatibility is unverified for this login; verify it with "
                "the owner or migration administrator login"
            ),
        }
    else:
        result |= {"database_check": "passed"}
    return result


def _emit_result(result: BaseModel | dict[str, Any], *, machine: bool) -> int:
    payload = (
        result.model_dump(mode="json") if isinstance(result, BaseModel) else result
    )
    _write_json(payload, pretty=not machine)
    outcome = payload.get("outcome")
    if outcome == "available":
        return 0
    return 2 if outcome == "unavailable" else 3


def _broker(args: argparse.Namespace) -> int:
    """Operator commands of the trusted query host; each prints its own JSON line."""

    from memoriesql.infrastructure.results_broker import admin, server

    if args.broker_command == "serve":
        return server.serve(args.config)
    if args.broker_command == "provision":
        return admin.provision(
            args.config,
            workspace_id=args.workspace_id,
            client_uid=args.client_uid,
            database_host=args.database_host,
            database_port=args.database_port,
            database_name=args.database_name,
            rotate=args.rotate,
            control_role=args.control_role or admin.DEFAULT_CONTROL_ROLE,
            reader_role=args.reader_role or admin.DEFAULT_READER_ROLE,
        )
    if args.broker_command == "check":
        return admin.check(args.config)
    if args.broker_command == "runs":
        return admin.list_runs(args.config)
    if args.broker_command == "cleanup":
        return admin.cleanup(args.config)
    return admin.close_run(args.config, args.run_ref)


def main(arguments: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(arguments)
    if args.command == "contracts":
        inventory = contract_inventory(kind=args.kind, status=args.status)
        if args.json:
            _write_json(inventory)
        else:
            print("memoriesQL experimental contract-catalog preview")
            print(
                "Contract status describes bundled artifacts, not current runtime "
                "execution availability."
            )
            catalogs = inventory.get("catalogs")
            if not isinstance(catalogs, list):
                raise RuntimeError("generated catalog inventory is malformed")
            for catalog in catalogs:
                if not isinstance(catalog, dict):
                    continue
                entries = catalog.get("entries")
                entry_count = len(entries) if isinstance(entries, list) else 0
                print(
                    f"{catalog.get('kind')}: {catalog.get('status')} "
                    f"({entry_count} entries)"
                )
        return 0

    if args.command == "contract":
        try:
            entry = get_contract(args.identifier)
        except ContractNotFoundError as error:
            _parser().error(str(error))
        if args.json:
            _write_json(entry)
        else:
            print(f"{entry['id']} {entry['version']} [{entry['status']}]")
            print(entry["summary"])
            if entry["id"] == "memoriesql.local-entity-mentions.v2":
                print(
                    "Runtime execution unavailable: legacy author-complete-unit "
                    "revision 7 is gated. The available label describes the bundled "
                    "historical schema, not permission to execute it."
                )
        return 0

    if args.command == "doctor":
        report: dict[str, object] = {
            "outcome": "available",
            "core_version": __version__,
            "configuration_only": not args.check_database,
            "local_read_identity_configured": _local_read_configuration(os.environ)
            is not None,
            "query_host_socket_configured": bool(
                os.environ.get("MEMORIESQL_RESULTS_SOCKET")
            ),
            "query_host_protocol_version": PROTOCOL_VERSION,
            "database_contacted": False,
            "model_contacted": False,
        }
        if args.check_database:
            report |= _database_health(os.environ)
            notice = report.get("notice")
            if notice and not args.json:
                print(f"notice: {notice}", file=sys.stderr)
        return _emit_result(report, machine=args.json)

    if args.command == "capabilities":
        reference = get_contract("memoriesql.core-cli.v1")
        command_contract = reference["contract"]
        if not isinstance(command_contract, dict):
            raise RuntimeError("bundled CLI reference is malformed")
        commands = command_contract.get("core_commands")
        unavailable = command_contract.get("unavailable")
        query_host = command_contract.get("query_host")
        if (
            not isinstance(commands, list)
            or not isinstance(unavailable, dict)
            or not isinstance(query_host, dict)
        ):
            raise RuntimeError("bundled CLI capabilities are malformed")
        return _emit_result(
            {
                "outcome": "available",
                "reference": reference["id"],
                "reference_version": reference["version"],
                "core_commands": commands,
                "unavailable": unavailable,
                "query_host_protocol_version": PROTOCOL_VERSION,
                "paired_agent_reads": query_host.get("paired_agent_reads"),
            },
            machine=args.json,
        )

    if args.command == "schema":
        return _emit_result(schema_description(), machine=args.json)

    if args.command in ("query", "result"):
        return _investigate(args, os.environ)

    if args.command == "broker":
        return _broker(args)

    if args.command == "relationship-review":
        return _emit_result(_relationship_review(args, os.environ), machine=args.json)

    if args.command == "claims":
        return _emit_result(_claim_review(args, os.environ), machine=args.json)

    if args.command == "claim-candidates":
        host = _query_host(os.environ)
        reply = CLAIM_READ_UNAVAILABLE
        if host is not None:
            try:
                selection = _request_file(args.request_file, ReadClaimCandidates)
                reply = host.read(
                    "claim_candidates", selection.model_dump_json().encode("utf-8")
                )
            except (OSError, ValueError):
                pass
        return _emit_reply(reply, machine=args.json)

    if args.command == "sources":
        if args.source_command is None:
            return _emit_result(
                {"outcome": "unavailable", "reason": "source_inventory_not_released"},
                machine=args.json,
            )
        source_request: BaseModel
        try:
            if args.source_command == "enroll":
                source_request = _request_file(args.request_file, EnrollExactSource)
            elif args.source_command == "grant":
                source_request = _request_file(args.request_file, GrantExactSource)
            elif args.source_command == "claim-read":
                source_request = _request_file(
                    args.request_file, ConfigureEnrollmentClaimRead
                )
            else:
                source_request = _request_file(args.request_file, RevokeExactSource)
        except (OSError, ValueError):
            return _emit_result(
                {"outcome": "failed", "reason": "invalid_source_request"},
                machine=args.json,
            )
        receipt = _source_authority(args.source_command, source_request, os.environ)
        if isinstance(receipt, BaseModel):
            return _emit_result(
                {"outcome": "available", "receipt": receipt.model_dump(mode="json")},
                machine=args.json,
            )
        return _emit_result(receipt, machine=args.json)

    if args.command == "init":
        try:
            init_request = _request_file(args.request_file, InitializePersonalLocal)
        except (OSError, ValueError):
            return _emit_result(
                {"outcome": "failed", "reason": "invalid_initialization_request"},
                machine=args.json,
            )
        return _emit_result(
            _initialize(init_request, args.secret_file, os.environ), machine=args.json
        )

    if args.command == "clients":
        client_request: PairLocalClient | RevokeLocalClient
        try:
            if args.client_command == "pair":
                client_request = _request_file(args.request_file, PairLocalClient)
            else:
                client_request = _request_file(args.request_file, RevokeLocalClient)
        except (OSError, ValueError):
            return _emit_result(
                {"outcome": "failed", "reason": "invalid_client_request"},
                machine=args.json,
            )
        if isinstance(client_request, PairLocalClient):
            outcome = _pair_client(client_request, args.secret_file, os.environ)
        else:
            outcome = _revoke_client(client_request, os.environ)
        return _emit_result(outcome, machine=args.json)

    request: BaseModel
    if args.command == "source":
        try:
            request = ReadStoredBeadEvidence(
                bead_id=args.bead_id, selection=_selection(args.selection_file)
            )
        except (OSError, ValueError):
            return _emit_result(
                {"outcome": "failed", "reason": "invalid_source_selection"},
                machine=args.json,
            )
    elif args.command == "inspect":
        request = InspectStoredBead(bead_id=args.bead_id)
    else:
        request = InspectBeadRelationsV2(bead_id=args.bead_id, known_at=args.known_at)
    return _emit_result(
        _read_core(args.command, request, os.environ), machine=args.json
    )


if __name__ == "__main__":
    raise SystemExit(main())
