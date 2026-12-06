"""Small dialect-aware SQL expressions shared by search, facets and filters.

``ProvenanceRecord.uuid`` is a native ``Uuid`` column: SQLite stores it as 32 hex
characters without dashes, PostgreSQL as a real uuid whose text form has dashes.
``ProvenanceTag.record_uuid`` / ``ReviewQueue.record_uuid`` are plain strings in
the dashed form. Comparing them used to wrap *both* sides in
``replace(cast(...), '-', '')``, which hides the unique index on the record side
and turned the category-facet join into a nested loop over (tags x records).

``uuid_key`` leaves the indexed column untouched on SQLite, so the planner can
probe the unique index once per tag row instead of scanning the table.
"""
from __future__ import annotations

from sqlalchemy import Text, cast, func
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import ColumnElement
from sqlalchemy.sql.functions import FunctionElement


class _UuidKey(FunctionElement):
    inherit_cache = True
    name = "uuid_key"
    type = Text()


@compiles(_UuidKey)
def _uuid_key_default(element, compiler, **kw):  # PostgreSQL and anything else
    (col,) = list(element.clauses)
    return compiler.process(func.replace(cast(col, Text), "-", ""), **kw)


@compiles(_UuidKey, "sqlite")
def _uuid_key_sqlite(element, compiler, **kw):
    (col,) = list(element.clauses)
    return compiler.process(col, **kw)


def uuid_key(column: ColumnElement) -> ColumnElement:
    """Dashless comparable form of a ``Uuid`` column (index-friendly on SQLite)."""
    return _UuidKey(column)


def dashless(string_column: ColumnElement) -> ColumnElement:
    """Dashless form of a string column that stores dashed uuid text."""
    return func.replace(string_column, "-", "")
