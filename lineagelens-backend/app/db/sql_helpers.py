"""Small dialect-aware SQL expressions shared by search, facets and filters."""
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
def _uuid_key_default(element, compiler, **kw):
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
