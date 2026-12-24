"""A stand-in for a PostgreSQL connection that answers the catalog queries
the migration and the memory gate ask, and records every statement."""

from contextlib import contextmanager


class _Result:
    def __init__(self, *, row=None, values=(), scalar=None):
        self._row, self._values, self._scalar = row, list(values), scalar

    def mappings(self):
        return self

    def one(self):
        return self._row

    def scalars(self):
        return self

    def all(self):
        return self._values

    def scalar_one(self):
        return self._scalar

    def scalar(self):
        return self._scalar


class FakeDatabase:
    """``installed``/``available`` are pgvector versions (None = absent)."""

    def __init__(
        self,
        *,
        installed=None,
        available="0.8.1",
        trusted=True,
        superuser=False,
        can_create=True,
        has_table=False,
        columns=(),
        indexes=(),
        versions=(),
    ):
        self.installed, self.available = installed, available
        self.trusted, self.superuser, self.can_create = trusted, superuser, can_create
        self.has_table = has_table
        self.columns, self.indexes, self.versions = set(columns), list(indexes), list(versions)
        self.statements: list[tuple[str, dict | None]] = []
        self.transactions = 0
        self.committed: list[list[str]] = []
        self._open: list[str] = []

    # -- what an engine offers ------------------------------------------------
    @contextmanager
    def begin(self):
        self.transactions += 1
        self._open = []
        yield self
        self.committed.append(self._open)

    connect = begin

    # -- what a connection offers ---------------------------------------------
    def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        self.statements.append((sql, params))
        self._open.append(sql)
        return self._answer(sql, params)

    def _answer(self, sql, params):
        for marker, answer in (
            ("pg_available_extensions", self._extension_row),
            ("FROM pg_attribute", lambda p: _Result(values=sorted(self.columns))),
            ("FROM pg_index", lambda p: _Result(values=self.indexes)),
            (
                "SELECT version FROM app_schema_migrations",
                lambda p: _Result(values=sorted(self.versions)),
            ),
            ("SELECT extversion", lambda p: _Result(scalar=self.installed)),
        ):
            if marker in sql:
                return answer(params)
        self._apply(sql, params)
        return _Result()

    def _extension_row(self, params):
        return _Result(
            row={
                "server_version": "16.4",
                "installed": self.installed,
                "available": self.available,
                "trusted": self.trusted,
                "superuser": self.superuser,
                "can_create": self.can_create,
                "has_table": self.has_table,
                "has_versions": bool(self.versions),
            }
        )

    def _apply(self, sql, params):
        """The few statements whose effect a later catalog query must show."""
        if sql.startswith("CREATE EXTENSION"):
            self.installed = self.installed or self.available
        elif "ADD COLUMN IF NOT EXISTS" in sql:
            self.columns.add(sql.split("ADD COLUMN IF NOT EXISTS ")[1].split()[0])
        elif sql.startswith("CREATE INDEX IF NOT EXISTS"):
            self.indexes.append(sql.split("CREATE INDEX IF NOT EXISTS ")[1].split()[0])
        elif (
            sql.startswith("INSERT INTO app_schema_migrations")
            and params["version"] not in self.versions
        ):
            self.versions.append(params["version"])

    def create_all(self, connection):
        """Stands in for Base.metadata.create_all."""
        self.has_table = True
        self.columns.update({"id", "text", "embedding"})

    def sql(self):
        return [statement for statement, _ in self.statements]
