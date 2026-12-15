"""Short, authenticated transactions for exact source identity and grants."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.errors import (
    ForeignKeyViolation,
    InsufficientPrivilege,
    LockNotAvailable,
    QueryCanceled,
)
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from memoriesql.application.source_enrollment import (
    ConfigureEnrollmentClaimRead,
    EnrollExactSource,
    EnrollmentClaimReadConfiguration,
    ExactSourceEnrollment,
    ExactSourceGrant,
    ExactSourceRevocation,
    GrantExactSource,
    RevokeExactSource,
)
from memoriesql.infrastructure.postgres.authorization import PostgresAuthorizationPort
from memoriesql.infrastructure.postgres.transient_retry import run_owned


class SourceAuthorityBusy(RuntimeError):
    """A lock timeout or a cancelled statement stopped the command.

    Nothing was written, and the request UUID makes an identical retry
    idempotent. The psycopg error is always the `__cause__`, so callers can
    still read its SQLSTATE (55P03 or 57014).
    """


class PostgresSourceEnrollment:
    """Database authority is obtained from a credential, never caller IDs."""

    def __init__(
        self, connection: Connection[Any], *, credential_sha256: str, workspace_id: UUID
    ) -> None:
        self._connection = connection
        self._credential_sha256 = credential_sha256
        self._workspace_id = workspace_id

    def _begin(self) -> None:
        self._connection.execute("SET LOCAL statement_timeout='2500ms'")
        self._connection.execute("SET LOCAL lock_timeout='500ms'")
        self._connection.execute("SET LOCAL ROLE memoriesql_application")
        PostgresAuthorizationPort(self._connection).begin_context(
            credential_sha256=self._credential_sha256,
            requested_workspace_id=self._workspace_id,
        )

    def _require_idle(self) -> None:
        if self._connection.info.transaction_status != TransactionStatus.IDLE:
            raise RuntimeError("source enrollment requires transaction ownership")

    def enroll(self, request: EnrollExactSource) -> ExactSourceEnrollment:
        self._require_idle()
        command = EnrollExactSource.model_validate(request.model_dump(mode="json"))
        try:

            def attempt() -> ExactSourceEnrollment:
                with self._connection.transaction():
                    self._begin()
                    row = self._connection.execute(
                        "SELECT * FROM memoriesql.enroll_exact_source_v1(%s,%s,%s,%s,%s,%s,%s)",
                        (
                            command.request_id,
                            command.source_system,
                            command.installation_id,
                            command.object_kind,
                            command.external_object_id,
                            command.source_schema_version,
                            command.exact_source_confirmed,
                        ),
                    ).fetchone()
                    if row is None:
                        raise RuntimeError("source enrollment returned no receipt")
                    return ExactSourceEnrollment(
                        source_object_id=row[0],
                        access_scope_id=row[1],
                        policy_revision_id=row[2],
                        replayed=row[3],
                    )

            return run_owned(attempt)
        except InsufficientPrivilege as error:
            raise PermissionError("source enrollment is unavailable") from error
        except (QueryCanceled, LockNotAvailable) as error:
            raise SourceAuthorityBusy("source enrollment timed out") from error

    def grant(self, request: GrantExactSource) -> ExactSourceGrant:
        self._require_idle()
        command = GrantExactSource.model_validate(request.model_dump(mode="json"))
        try:

            def attempt() -> ExactSourceGrant:
                with self._connection.transaction():
                    self._begin()
                    row = self._connection.execute(
                        "SELECT * FROM memoriesql.grant_exact_source_v1(%s,%s,%s,%s,%s,%s)",
                        (
                            command.request_id,
                            command.source_object_id,
                            command.target_principal_id,
                            list(command.permission_keys),
                            command.valid_from,
                            command.expires_at,
                        ),
                    ).fetchone()
                    if row is None:
                        raise RuntimeError("source grant returned no receipt")
                    return ExactSourceGrant(grant_id=row[0], replayed=row[1])

            return run_owned(attempt)
        except (InsufficientPrivilege, ForeignKeyViolation) as error:
            raise PermissionError("source grant is unavailable") from error
        except (QueryCanceled, LockNotAvailable) as error:
            raise SourceAuthorityBusy("source grant timed out") from error

    def revoke(self, request: RevokeExactSource) -> ExactSourceRevocation:
        self._require_idle()
        command = RevokeExactSource.model_validate(request.model_dump(mode="json"))
        try:

            def attempt() -> ExactSourceRevocation:
                with self._connection.transaction():
                    self._begin()
                    row = self._connection.execute(
                        "SELECT * FROM memoriesql.revoke_exact_source_v1(%s,%s,%s)",
                        (command.request_id, command.source_object_id, command.reason),
                    ).fetchone()
                    if row is None:
                        raise RuntimeError("source revocation returned no receipt")
                    return ExactSourceRevocation(
                        request_id=command.request_id,
                        source_object_id=command.source_object_id,
                        replayed=bool(row[0]),
                        recorded_at=row[1],
                    )

            return run_owned(attempt)
        except InsufficientPrivilege as error:
            raise PermissionError("source revocation is unavailable") from error
        except (QueryCanceled, LockNotAvailable) as error:
            raise SourceAuthorityBusy("source revocation timed out") from error

    def configure_claim_read(
        self, request: ConfigureEnrollmentClaimRead
    ) -> EnrollmentClaimReadConfiguration:
        """Compare and set one enrollment's explicit owner preference."""
        self._require_idle()
        command = ConfigureEnrollmentClaimRead.model_validate(
            request.model_dump(mode="json", exclude_unset=True)
        )

        def attempt() -> EnrollmentClaimReadConfiguration:
            with self._connection.transaction():
                self._connection.execute(
                    "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
                )
                self._begin()
                row = self._connection.execute(
                    "SELECT memoriesql.set_enrollment_claim_read_v1(%s)",
                    (Jsonb(command.model_dump(mode="json", exclude_unset=True)),),
                ).fetchone()
                if row is None or row[0] == {
                    "contract_version": 1,
                    "outcome": "unavailable",
                }:
                    raise PermissionError("claim-read configuration unavailable")
                receipt = EnrollmentClaimReadConfiguration.model_validate(row[0])
                if command.expected_revision is not None and (
                    receipt.enabled != command.enabled
                    or receipt.revision != command.expected_revision + 1
                ):
                    raise ValueError("claim-read configuration receipt mismatch")
                return receipt

        try:
            return run_owned(attempt)
        except InsufficientPrivilege as error:
            raise PermissionError("claim-read configuration unavailable") from error
        except (QueryCanceled, LockNotAvailable) as error:
            raise SourceAuthorityBusy("claim-read configuration timed out") from error
