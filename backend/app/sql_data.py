"""Encrypted, keyless Azure SQL access and the durable billing ledger."""

import re
import struct
from contextlib import contextmanager
from uuid import UUID

from .config import Settings

_SQL_SCOPE = "https://database.windows.net/.default"
_SQL_COPT_SS_ACCESS_TOKEN = 1256
_SESSION_OPTIONS = """
SET NOCOUNT ON;
SET XACT_ABORT ON;
SET QUOTED_IDENTIFIER ON;
SET ANSI_NULLS ON;
SET ANSI_PADDING ON;
SET ANSI_WARNINGS ON;
SET ARITHABORT ON;
SET CONCAT_NULL_YIELDS_NULL ON;
SET NUMERIC_ROUNDABORT OFF;
"""


class SqlDataError(RuntimeError):
    """Safe database error that never includes tokens, SQL parameters or data."""


class QuotaDenied(SqlDataError):
    """The database did not authorize a paid request."""


def _credential(settings: Settings):
    from azure.identity import AzureCliCredential, ManagedIdentityCredential
    if settings.environment == "production":
        return ManagedIdentityCredential(client_id=str(settings.azure_runtime_client_id))
    return AzureCliCredential()


def _connect(*args, **kwargs):
    import pyodbc
    # Do not keep authenticated SQL connections alive against a serverless
    # database that should be able to pause when there is no application work.
    pyodbc.pooling = False
    return pyodbc.connect(*args, **kwargs)


class SqlDatabase:
    def __init__(self, settings: Settings, *, credential=None, connect=None):
        if not settings.azure_sql_server:
            raise SqlDataError("Azure SQL is not configured.")
        self._credential = credential if credential is not None else _credential(settings)
        self._connect = connect or _connect
        self._connection_string = (
            "Driver={ODBC Driver 18 for SQL Server};"
            f"Server=tcp:{settings.azure_sql_server},1433;Database={settings.azure_sql_database};"
            "Encrypt=yes;TrustServerCertificate=no;ConnectRetryCount=0;"
        )

    def close(self) -> None:
        self._credential.close()

    @contextmanager
    def session(self, *, transactional: bool = False):
        """Short-lived SQL session; commit only on complete success.

        Stored procedures that own their transaction use autocommit mode. The
        application must never submit a metered call before reserve() returns.
        """
        connection = cursor = None
        try:
            raw = self._credential.get_token(_SQL_SCOPE).token.encode("utf-16-le")
            token = struct.pack("<I", len(raw)) + raw
            connection = self._connect(self._connection_string, attrs_before={_SQL_COPT_SS_ACCESS_TOKEN: token},
                                       autocommit=not transactional, timeout=60)
            connection.timeout = 45
            cursor = connection.cursor()
            cursor.execute(_SESSION_OPTIONS)
            yield cursor
            if transactional:
                connection.commit()
        except Exception as exc:
            if connection is not None and transactional:
                try:
                    connection.rollback()
                except Exception:
                    pass
            if isinstance(exc, SqlDataError):
                raise
            # SQL Server's 51010-51015 are the explicit quota/access denials
            # from the existing stored procedure. Never echo the SQL error.
            if re.search(r"\((5101[0-5])\)", str(exc)):
                raise QuotaDenied("The database refused the AI usage reservation.") from None
            raise SqlDataError("The database operation failed or its outcome is uncertain.") from None
        finally:
            if cursor is not None:
                cursor.close()
            if connection is not None:
                connection.close()


class SqlQuotaLedger:
    """Use the existing atomic SQL procedures, not an in-memory quota."""

    def __init__(self, database: SqlDatabase):
        self._db = database

    def reserve(self, *, workspace_id: UUID, grant_id: UUID, request_key: UUID,
                operation: str, upper_bound_microusd: int) -> UUID:
        if (any(not isinstance(v, UUID) for v in (workspace_id, grant_id, request_key))
                or operation not in ("catalog_generation", "pdf_layout", "catalog_embedding", "catalog_assistant")
                or type(upper_bound_microusd) is not int or not 1 <= upper_bound_microusd <= 10_000_000):
            raise QuotaDenied("A valid bounded reservation is required.")
        with self._db.session() as cursor:
            cursor.execute("""
                EXEC billing.reserve_ai_usage
                  @workspace_id=?, @grant_id=?, @request_key=?,
                  @operation_kind=?, @upper_bound_microusd=?;
                """, str(workspace_id), str(grant_id), str(request_key), operation, upper_bound_microusd)
            row = cursor.fetchone()
            if row is None:
                raise QuotaDenied("No durable reservation was returned.")
            try:
                reservation = UUID(str(row[0]))
            except (ValueError, TypeError, IndexError):
                raise QuotaDenied("No valid durable reservation was returned.") from None
        return reservation
    
    def finalize(self, *, workspace_id: UUID, reservation_id: UUID, outcome: str,
                 actual_microusd: int | None) -> None:
        if (any(not isinstance(v, UUID) for v in (workspace_id, reservation_id))
                or outcome not in ("settled", "released", "uncertain")
                or (outcome == "settled" and (type(actual_microusd) is not int or actual_microusd < 0))
                or (outcome != "settled" and actual_microusd is not None)):
            raise SqlDataError("Invalid usage reconciliation.")
        with self._db.session() as cursor:
            cursor.execute("""
                EXEC billing.finalize_ai_usage
                  @workspace_id=?, @reservation_id=?, @outcome=?, @actual_microusd=?;
                """, str(workspace_id), str(reservation_id), outcome, actual_microusd)
