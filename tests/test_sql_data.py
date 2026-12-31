import struct
import unittest
from types import SimpleNamespace
from uuid import uuid4

from pydantic import ValidationError

from backend.app.config import Settings
from backend.app.sql_data import SqlDatabase, SqlQuotaLedger, SqlDataError, QuotaDenied


class Credential:
    def get_token(self, scope):
        assert scope == "https://database.windows.net/.default"
        return SimpleNamespace(token="test-token")

    def close(self):
        pass


class Cursor:
    def __init__(self, row=None, denied=False):
        self.row = row
        self.denied = denied
        self.calls = []

    def execute(self, query, *args):
        self.calls.append((query, args))
        if self.denied and "billing.reserve_ai_usage" in query:
            raise RuntimeError("private SQL detail (51010)")

    def fetchone(self):
        return self.row

    def close(self):
        pass


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = self.rolled_back = self.closed = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class SqlTests(unittest.TestCase):
    def db(self, cursor):
        connection = Connection(cursor)
        calls = []
        def connect(string, **kwargs):
            calls.append((string, kwargs))
            return connection
        settings = Settings(environment="test", azure_sql_server="example.database.windows.net")
        return SqlDatabase(settings, credential=Credential(), connect=connect), connection, calls

    def test_encrypted_connection_token_and_durable_procedure_reservation(self):
        reservation = uuid4()
        cursor = Cursor((str(reservation),))
        db, connection, calls = self.db(cursor)
        ids = [uuid4(), uuid4(), uuid4()]
        result = SqlQuotaLedger(db).reserve(workspace_id=ids[0], grant_id=ids[1], request_key=ids[2],
                                           operation="catalog_generation", upper_bound_microusd=10)
        self.assertEqual(result, reservation)
        string, args = calls[0]
        self.assertIn("Encrypt=yes;TrustServerCertificate=no", string)
        self.assertNotIn("test-token", string)
        token = args["attrs_before"][1256]
        self.assertEqual(struct.unpack("<I", token[:4])[0], len(token[4:]))
        self.assertEqual(token[4:].decode("utf-16-le"), "test-token")
        self.assertTrue(args["autocommit"])
        self.assertIn("SET QUOTED_IDENTIFIER ON", cursor.calls[0][0])
        self.assertEqual(cursor.calls[1][1], (*map(str, ids), "catalog_generation", 10))
        self.assertTrue(connection.closed)

    def test_quota_denial_is_safe_and_not_retried(self):
        cursor = Cursor(denied=True)
        db, _, calls = self.db(cursor)
        with self.assertRaises(QuotaDenied) as caught:
            SqlQuotaLedger(db).reserve(workspace_id=uuid4(), grant_id=uuid4(), request_key=uuid4(),
                                       operation="catalog_generation", upper_bound_microusd=10)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("private SQL detail", str(caught.exception))

    def test_transaction_rolls_back_on_failure(self):
        db, connection, _ = self.db(Cursor())
        with self.assertRaises(SqlDataError):
            with db.session(transactional=True):
                raise RuntimeError("failure")
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)
        self.assertTrue(connection.closed)

    def test_endpoint_and_identity_validation(self):
        for values in (
            {"azure_sql_server": "example.database.windows.net;UID=bad"},
            {"azure_storage_account": "https://example.com/"},
            {"azure_sql_database": "bad;Server=bad"},
            {"environment": "production", "session_signing_key": "x" * 32, "azure_storage_account": "example"},
        ):
            with self.assertRaises(ValidationError):
                Settings(**values)
