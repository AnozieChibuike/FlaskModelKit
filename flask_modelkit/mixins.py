"""
Composable model mixins for Flask-SQLAlchemy.

Mixins go *before* ``db.Model`` in the class bases::

    class Post(UUIDMixin, TimestampMixin, SoftDeleteMixin, CRUDMixin, db.Model):
        ...
"""

from __future__ import annotations

import enum
import json
import uuid
import warnings
import weakref
from collections.abc import Mapping
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, ClassVar, Iterable, NoReturn, TypedDict, TypeVar

import sqlalchemy as sa
from flask import abort
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import (
    Mapped,
    ORMExecuteState,
    Session,
    mapped_column,
    with_loader_criteria,
)
from werkzeug.exceptions import BadRequest, Conflict

__all__ = [
    "UUIDMixin",
    "IntIdMixin",
    "TimestampMixin",
    "SoftDeleteMixin",
    "CRUDMixin",
    "SerializerMixin",
    "BaseModelMixin",
    "PaginationReturn",
    "InvalidBodyError",
    "InvalidSortError",
    "MissingFieldsError",
    "DuplicateValueError",
    "hidden_column",
    "protected_column",
    "secret_column",
    "utcnow",
]

T = TypeVar("T", bound="CRUDMixin")


def utcnow() -> datetime:
    """Current UTC time as a naive ``datetime``.

    Naive so values round-trip identically on every backend (SQLite drops
    tzinfo). All timestamps written by this package are UTC.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_uuid() -> str:
    return str(uuid.uuid4())


class _SessionMixin:
    """Finds the Flask-SQLAlchemy extension that owns the model."""

    @classmethod
    def _db(cls) -> SQLAlchemy:
        fsa = getattr(cls, "__fsa__", None)
        if fsa is None:
            raise TypeError(
                f"{cls.__name__} must also inherit from a Flask-SQLAlchemy "
                f"db.Model, e.g. class {cls.__name__}(CRUDMixin, db.Model)"
            )
        return fsa

    @classmethod
    def _session(cls) -> Session:
        return cls._db().session  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Primary keys
# ---------------------------------------------------------------------------


class UUIDMixin:
    """UUID4 string primary key, assigned when the object is constructed so
    it can be used before the first flush."""

    id: Mapped[str] = mapped_column(sa.String(126), primary_key=True, default=_new_uuid)

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("id", _new_uuid())
        super().__init__(**kwargs)


class IntIdMixin:
    """Auto-incrementing integer primary key, assigned by the database."""

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)


# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------


class TimestampMixin:
    """``created_at`` / ``updated_at`` in UTC.

    ``updated_at`` is refreshed whenever the row is UPDATEd, whether through
    ``save()``/``update()`` or a plain ``db.session.commit()``.
    """

    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    def __init__(self, **kwargs: Any) -> None:
        now = utcnow()
        kwargs.setdefault("created_at", now)
        kwargs.setdefault("updated_at", now)
        super().__init__(**kwargs)


# ---------------------------------------------------------------------------
# Soft delete
# ---------------------------------------------------------------------------


class SoftDeleteMixin(_SessionMixin):
    """Mark rows deleted instead of removing them.

    Soft-deleted rows are hidden from **every** ORM query on the model:
    ``Model.all()``, ``Model.query``, ``db.select(Model)``, ``session.get()``
    and relationship loads. To include them, add
    ``.execution_options(include_deleted=True)`` to a statement or use
    ``Model.select(include_deleted=True)``.
    """

    deleted_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime, nullable=True, default=None, index=True
    )

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    def soft_delete(self, commit: bool = True) -> None:
        """Set ``deleted_at`` to now. The row stays in the table."""
        self.deleted_at = utcnow()
        self._persist(commit)

    def restore(self, commit: bool = True) -> None:
        """Clear ``deleted_at`` so the row is visible again."""
        self.deleted_at = None
        self._persist(commit)

    def _persist(self, commit: bool) -> None:
        session = self._session()
        session.add(self)
        if commit:
            session.commit()


@event.listens_for(Session, "do_orm_execute")
def _hide_soft_deleted(state: ORMExecuteState) -> None:
    if (
        state.is_select
        and not state.is_column_load
        and not state.is_relationship_load
        and not state.execution_options.get("include_deleted", False)
    ):
        state.statement = state.statement.options(
            with_loader_criteria(
                SoftDeleteMixin,
                lambda cls: cls.deleted_at.is_(None),
                include_aliases=True,
            )
        )


# ---------------------------------------------------------------------------
# CRUD and queries
# ---------------------------------------------------------------------------


class _JSONHTTPError:
    """Renders a Werkzeug HTTP error as a JSON body:
    ``{"error": ..., "message": ..., "fields": [...]}``."""

    error: ClassVar[str] = "error"
    fields: list[str]
    description: str | None

    def get_body(self, environ: Any = None, scope: Any = None) -> str:
        return json.dumps(
            {"error": self.error, "message": self.description, "fields": self.fields}
        )

    def get_headers(self, environ: Any = None, scope: Any = None) -> list[tuple[str, str]]:
        return [("Content-Type", "application/json")]


class InvalidBodyError(_JSONHTTPError, BadRequest):
    """400: the input was not a JSON object (dict)."""

    error = "invalid_body"

    def __init__(self) -> None:
        self.fields = []
        super().__init__(description="Request body must be a JSON object.")


class MissingFieldsError(_JSONHTTPError, BadRequest):
    """400: required fields were missing or blank. ``.fields`` lists them."""

    error = "missing_fields"

    def __init__(self, fields: Iterable[str]) -> None:
        self.fields = list(fields)
        super().__init__(description="Missing required field(s): " + ", ".join(self.fields))


class DuplicateValueError(_JSONHTTPError, Conflict):
    """409: a unique field's value is already taken. ``.fields`` lists them."""

    error = "duplicate"

    def __init__(self, model: str, fields: Iterable[str]) -> None:
        self.fields = list(fields)
        super().__init__(
            description=f"A {model} with this {', '.join(self.fields)} already exists."
        )


class InvalidSortError(_JSONHTTPError, BadRequest):
    """400: ``paginate(order_by=...)`` named a field that can't be sorted on.
    ``.fields`` lists the rejected names; ``.sortable`` the accepted ones."""

    error = "invalid_sort"

    def __init__(self, fields: Iterable[str], sortable: Iterable[str]) -> None:
        self.fields = list(fields)
        self.sortable = sorted(sortable)
        super().__init__(
            description=f"Cannot sort by: {', '.join(self.fields)}. "
            f"Sortable fields: {', '.join(self.sortable)}."
        )


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


_required_cache: weakref.WeakKeyDictionary[type, tuple[str, ...]] = weakref.WeakKeyDictionary()


def _required_columns(cls: type) -> tuple[str, ...]:
    """Attribute keys of NOT NULL columns with no default, in declaration order."""
    keys = _required_cache.get(cls)
    if keys is None:
        found = []
        for attr in sa.inspect(cls).column_attrs:
            col = attr.columns[0]
            if not isinstance(col, sa.Column) or col.nullable:
                continue
            if col.default is not None or col.server_default is not None:
                continue
            if col.table is not None and col is col.table.autoincrement_column:
                continue
            found.append(attr.key)
        keys = _required_cache[cls] = tuple(found)
    return keys


class PaginationReturn(TypedDict):
    """One page of results, as returned by ``paginate()``. A plain dict, so
    ``items`` can be replaced (e.g. with ``to_dict()`` output) before
    returning it from a view."""

    items: list[Any]
    #: Number of matching rows; ``None`` when called with ``count=False``.
    total: int | None
    #: Number of pages (``0`` when there are no rows); ``None`` with ``count=False``.
    pages: int | None
    page: int
    per_page: int
    has_next: bool
    has_prev: bool
    next_page: int | None
    prev_page: int | None


_DEFAULT_PER_PAGE = 10
_MAX_PAGE = 2**31 - 1  # keeps OFFSET inside a 64-bit integer on every backend


def _is_condition(value: Any) -> bool:
    """A SQL expression usable in WHERE: ``User.age >= 18``, ``a | b``,
    ``User.name.ilike(...)``, or a boolean column such as ``User.is_active``."""
    return isinstance(value, sa.sql.ClauseElement) or hasattr(value, "__clause_element__")


def _positive_int(value: Any, default: int) -> int:
    """``value`` as an int >= 1, or ``default`` when it is missing, not a
    whole number (``"abc"``, ``"2.5"``, ``True``) or below 1. Accepts the raw
    strings from ``request.args``."""
    if isinstance(value, bool):
        return default
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            return default
    if not isinstance(value, int) or value < 1:
        return default
    return value


class CRUDMixin(_SessionMixin):
    """``save``/``update``/``delete`` plus class-level query helpers."""

    #: Attributes ``update()``/``create_or_abort()`` never set from input.
    #: Prefer marking columns with ``protected_column(...)`` or
    #: ``info={"protected": True}``; this set is for fields you don't declare
    #: yourself. Both are combined. Extend it with set union (``|``):
    #: ``__protected_fields__ = CRUDMixin.__protected_fields__ | {"posts"}``
    __protected_fields__: ClassVar[frozenset[str]] = frozenset(
        {"id", "created_at", "updated_at", "deleted_at"}
    )

    # -- instance methods ---------------------------------------------------

    def save(self, commit: bool = True) -> None:
        """Add to the session and commit. ``commit=False`` lets you group
        several changes into one transaction and commit yourself."""
        session = self._session()
        session.add(self)
        if commit:
            session.commit()

    def update(self, updates: dict[str, Any], commit: bool = True) -> None:
        """Set mapped attributes from ``updates`` and save.

        Unknown keys and ``__protected_fields__`` are ignored, so request
        JSON can be passed straight in.
        """
        allowed = self._writable_fields()
        for key, value in updates.items():
            if key in allowed:
                setattr(self, key, value)
        self.save(commit=commit)

    def delete(self, commit: bool = True) -> None:
        """Remove the row from the database (a hard delete, even on
        ``SoftDeleteMixin`` models; use ``soft_delete()`` for those)."""
        session = self._session()
        session.delete(self)
        if commit:
            session.commit()

    def close(self) -> None:
        """Remove the current scoped session."""
        self._session().remove()  # type: ignore[attr-defined]

    # -- class methods ------------------------------------------------------

    @classmethod
    def select(cls, include_deleted: bool = False) -> sa.Select[Any]:
        """A ``select(Model)`` statement to build custom queries on."""
        stmt = sa.select(cls)
        if include_deleted:
            stmt = stmt.execution_options(include_deleted=True)
        return stmt

    @classmethod
    def create(cls: type[T], commit: bool = True, **kwargs: Any) -> T:
        """Construct, save and return a new object."""
        obj = cls(**kwargs)
        obj.save(commit=commit)
        return obj

    @classmethod
    def _writable_fields(cls) -> set[str]:
        """Mapped columns/relationships that untrusted input may set."""
        return set(sa.inspect(cls).attrs.keys()) - cls._protected_keys()

    @classmethod
    def protected_fields(cls) -> frozenset[str]:
        """Every field input can't set: ``__protected_fields__`` plus columns
        and relationships marked ``info={"protected": True}``."""
        return cls._protected_keys()

    @classmethod
    def _protected_keys(cls) -> frozenset[str]:
        return cls.__protected_fields__ | _flagged_keys(cls, "protected")

    @classmethod
    def create_or_abort(
        cls: type[T],
        data: Mapping[str, Any] | None,
        *,
        fields: Iterable[str] | None = None,
        required: Iterable[str] = (),
        commit: bool = True,
        **values: Any,
    ) -> T:
        """Create from untrusted input (e.g. ``request.json``) or raise a
        JSON HTTP error.

        - Keys that aren't mapped attributes, or are in ``__protected_fields__``,
          are dropped. ``fields`` narrows what's accepted to an allowlist.
        - ``values`` are trusted keyword arguments (e.g. ``author=current_user``,
          a password hash). They override ``data`` and skip protection.
        - NOT NULL columns without a default are required. Passing a
          relationship (``author=...``) satisfies its foreign-key column.
          ``required`` adds names that must be present in ``data`` even if
          they aren't columns (e.g. ``"password"``). ``None`` and blank
          strings count as missing.

        Raises:
            TypeError: a required column can never be filled because it is
                protected or outside ``fields``, and wasn't passed as a
                keyword argument. A bug in the endpoint; raised on every call.
            InvalidBodyError: 400, ``data`` is not a mapping.
            MissingFieldsError: 400, listing every missing field.
            DuplicateValueError: 409, a unique value is taken. The session is
                rolled back (including other uncommitted changes).

        Other ``IntegrityError``s are re-raised after rolling back, so
        genuine bugs aren't hidden behind a 409.
        """
        if data is None:
            data = {}
        if not isinstance(data, Mapping):
            raise InvalidBodyError()

        accepted = cls._writable_fields()  # type: ignore[attr-defined]
        if fields is not None:
            accepted &= set(fields)
        accepted -= values.keys()
        clean = {k: v for k, v in data.items() if k in accepted}
        kwargs = {**clean, **values}

        mapper = sa.inspect(cls)
        cls._check_reachable(mapper, accepted, values.keys(), fields)  # type: ignore[attr-defined]
        satisfied = {k for k, v in kwargs.items() if not _blank(v)}
        for rel in mapper.relationships:
            if rel.key in satisfied:
                for col in rel.local_columns:
                    satisfied.add(mapper.get_property_by_column(col).key)

        missing = [k for k in _required_columns(cls) if k in accepted and k not in satisfied]
        missing += [
            k for k in required
            if k not in values and _blank(data.get(k)) and k not in missing
        ]
        if missing:
            raise MissingFieldsError(missing)

        obj = cls(**kwargs)
        session = cls._session()
        session.add(obj)
        try:
            session.flush()
            if commit:
                session.commit()
        except IntegrityError:
            session.rollback()
            taken = cls._taken_unique_fields(kwargs)  # type: ignore[attr-defined]
            if taken:
                raise DuplicateValueError(cls.__name__, taken) from None
            raise
        return obj

    @classmethod
    def _check_reachable(
        cls,
        mapper: Any,
        accepted: set[str],
        passed: Iterable[str],
        fields: Iterable[str] | None,
    ) -> None:
        """Raise ``TypeError`` if a required column can never be filled.

        A NOT NULL column without a default that input may not set (it is
        protected, or left out of ``fields=``) and that wasn't passed as a
        keyword argument would always fail at INSERT. That is a bug in the
        endpoint, not the request, so it is reported on every call instead of
        surfacing as a database error only when the rest of the input is
        valid.
        """
        provided = set(passed)
        for rel in mapper.relationships:
            if rel.key in provided:
                provided.update(mapper.get_property_by_column(c).key for c in rel.local_columns)

        unreachable = [
            k for k in _required_columns(cls) if k not in accepted and k not in provided
        ]
        if not unreachable:
            return

        protected = cls._protected_keys()  # type: ignore[attr-defined]
        reasons = []
        for k in unreachable:
            if k in protected:
                reasons.append(f"'{k}' is protected, so request data can't set it")
            else:
                reasons.append(f"'{k}' is not in fields={sorted(fields or [])!r}")
        example = ", ".join(f"{k}=..." for k in unreachable)
        raise TypeError(
            f"{cls.__name__}.create_or_abort(): required field(s) "
            f"{', '.join(unreachable)} can never be filled: {'; '.join(reasons)}. "
            f"Pass them as keyword arguments, e.g. "
            f"{cls.__name__}.create_or_abort(data, {example}), or, if clients "
            f"should send them, stop protecting them / add them to fields=."
        )

    @classmethod
    def _taken_unique_fields(cls, values: Mapping[str, Any]) -> list[str]:
        """Which unique fields in ``values`` already exist in the table
        (soft-deleted rows included, since constraints still see them)."""
        mapper = sa.inspect(cls)
        groups: list[list[Any]] = []
        for table in mapper.tables:
            groups.append(list(table.primary_key.columns))
            for cons in table.constraints:
                if isinstance(cons, sa.UniqueConstraint):
                    groups.append(list(cons.columns))
            for index in table.indexes:
                if index.unique:
                    groups.append(list(index.columns))

        taken: list[str] = []
        session = cls._session()
        for cols in groups:
            try:
                keys = [mapper.get_property_by_column(c).key for c in cols]
            except Exception:
                continue
            if not keys or any(k not in values or values[k] is None for k in keys):
                continue
            stmt = (
                sa.select(cls)
                .filter_by(**{k: values[k] for k in keys})
                .limit(1)
                .execution_options(include_deleted=True)
            )
            if session.scalars(stmt).first() is not None:
                taken += [k for k in keys if k not in taken]
        return taken

    @classmethod
    def all(cls: type[T]) -> list[T]:
        return list(cls._session().scalars(sa.select(cls)))

    @classmethod
    def get(cls: type[T], id: Any, include_deleted: bool = False) -> T | None:
        """Object with primary key ``id``, or None."""
        if id is None or id == "":
            return None
        obj = cls._session().get(
            cls, id, execution_options={"include_deleted": include_deleted}
        )
        # The identity map can return an object soft-deleted in this session.
        if obj is not None and not include_deleted and getattr(obj, "deleted_at", None):
            return None
        return obj

    @classmethod
    def get_or_404(cls: type[T], id: Any) -> T | NoReturn:
        """Object with primary key ``id``, or abort with HTTP 404."""
        return cls.get(id) or abort(404, description=f"{cls.__name__} not found")

    @classmethod
    def _conditions(cls, criteria: tuple[Any, ...], filters: dict[str, Any], method: str) -> list[Any]:
        """WHERE clauses from positional SQL conditions plus ``column=value``
        keywords, with clear errors for anything else."""
        cls._db()  # clear error first if the class isn't a db.Model
        name = cls.__name__
        for c in criteria:
            if not _is_condition(c):
                raise TypeError(
                    f"{name}.{method}() takes SQL conditions such as "
                    f"{name}.name == 'x' or column=value keywords, not "
                    f"{type(c).__name__} {c!r:.40}. To look up by primary key, "
                    f"use {name}.get(id)."
                )
        if filters:
            attrs = sa.inspect(cls).attrs
            unknown = [k for k in filters if k not in attrs]
            if unknown:
                raise TypeError(f"{name} has no attribute(s): {', '.join(unknown)}")
        return [*criteria, *(getattr(cls, k) == v for k, v in filters.items())]

    @classmethod
    def _find_stmt(
        cls,
        criteria: tuple[Any, ...],
        filters: dict[str, Any],
        order_by: Any,
        include_deleted: bool,
        method: str,
    ) -> sa.Select[Any]:
        conditions = cls._conditions(criteria, filters, method)
        stmt = sa.select(cls).where(*conditions)
        if order_by is not None:
            stmt = stmt.order_by(*cls._order_clauses(order_by))
        if include_deleted:
            stmt = stmt.execution_options(include_deleted=True)
        return stmt

    @classmethod
    def find(
        cls: type[T],
        *criteria: Any,
        order_by: Any = None,
        limit: int | None = None,
        include_deleted: bool = False,
        **filters: Any,
    ) -> list[T]:
        """Every object matching all the conditions.

        Conditions are SQL expressions built from the model's columns, and
        need no imports: ``User.age >= 18``, ``User.name.ilike("%ada%")``,
        ``User.country.in_(["NG", "GH"])``, ``a | b`` (OR), ``~a`` (NOT).
        Keyword arguments are exact-match ``column=value`` filters::

            User.find(User.created_at >= since,
                      User.name.ilike("%ada%") | User.email.ilike("%ada%"),
                      is_active=True, order_by="-created_at", limit=50)

        ``order_by`` works as in ``paginate()``: ``"name"``, ``"-name"``,
        ``"a,-b"`` or column expressions. ``limit`` caps the number of rows.
        """
        stmt = cls._find_stmt(criteria, filters, order_by, include_deleted, "find")
        if limit is not None:
            stmt = stmt.limit(max(0, int(limit)))
        return list(cls._session().execute(stmt).unique().scalars())

    @classmethod
    def find_one(
        cls: type[T],
        *criteria: Any,
        order_by: Any = None,
        include_deleted: bool = False,
        **filters: Any,
    ) -> T | None:
        """First object matching all the conditions, or None. Takes the same
        arguments as ``find()``."""
        stmt = cls._find_stmt(criteria, filters, order_by, include_deleted, "find_one")
        return cls._session().execute(stmt.limit(1)).unique().scalars().first()

    @classmethod
    def filter_one(cls: type[T], *criteria: Any, **filters: Any) -> T | None:
        """Older name for ``find_one()``."""
        return cls.find_one(*criteria, **filters)

    @classmethod
    def filter_all(cls: type[T], *criteria: Any, **filters: Any) -> list[T]:
        """Older name for ``find()``."""
        return cls.find(*criteria, **filters)

    @classmethod
    def filter_and_count_all(cls, *criteria: Any, include_deleted: bool = False, **filters: Any) -> int:
        """Number of rows matching the conditions (SQL ``COUNT``; rows are not
        loaded). Takes the same conditions as ``find()``."""
        conditions = cls._conditions(criteria, filters, "filter_and_count_all")
        stmt = sa.select(sa.func.count()).select_from(cls).where(*conditions)
        if include_deleted:
            stmt = stmt.execution_options(include_deleted=True)
        return cls._session().scalar(stmt) or 0

    @classmethod
    def count_all(cls, *criteria: Any, include_deleted: bool = False, **filters: Any) -> int:
        """Number of rows, or of rows matching the conditions (SQL ``COUNT``)."""
        return cls.filter_and_count_all(*criteria, include_deleted=include_deleted, **filters)

    @classmethod
    def exists(cls, *criteria: Any, include_deleted: bool = False, **filters: Any) -> bool:
        """Whether any row matches the conditions (SQL ``EXISTS``). Takes the
        same conditions as ``find()``."""
        conditions = cls._conditions(criteria, filters, "exists")
        inner = sa.select(cls).where(*conditions)
        stmt = sa.select(inner.exists())
        if include_deleted:
            stmt = stmt.execution_options(include_deleted=True)
        return bool(cls._session().scalar(stmt))

    @classmethod
    def sortable_fields(cls) -> frozenset[str]:
        """Column names ``paginate(order_by="...")`` accepts as strings:
        every mapped column except hidden ones (sorting on a hidden column
        would leak its values through the row order)."""
        hidden = _flagged_keys(cls, "hidden") | getattr(cls, "__hidden_fields__", frozenset())
        return frozenset(sa.inspect(cls).column_attrs.keys()) - hidden

    @classmethod
    def _order_clauses(cls, order_by: Any) -> list[Any]:
        """SQL ORDER BY clauses from ``"name"``, ``"-name"``,
        ``"name,-created_at"``, column expressions, or a list of those."""
        items = list(order_by) if isinstance(order_by, (list, tuple)) else [order_by]
        clauses: list[Any] = []
        bad: list[str] = []
        sortable = cls.sortable_fields()
        for item in items:
            if not isinstance(item, str):
                clauses.append(item)
                continue
            for token in item.split(","):
                token = token.strip()
                if not token:
                    continue
                desc = token.startswith("-")
                key = token.lstrip("+-").strip()
                if key not in sortable:
                    bad.append(key or token)
                    continue
                column = getattr(cls, key)
                clauses.append(column.desc() if desc else column.asc())
        if bad:
            raise InvalidSortError(bad, sortable)
        return clauses

    @classmethod
    def paginate(
        cls,
        *criteria: Any,
        page: int | str | None = 1,
        per_page: int | str | None = _DEFAULT_PER_PAGE,
        order_by: Any = None,
        query: sa.Select[Any] | None = None,
        include_deleted: bool = False,
        max_per_page: int | None = 100,
        count: bool = True,
        **filters: Any,
    ) -> PaginationReturn:
        """One page of the objects matching ``criteria`` and ``filters``
        (the same conditions as ``find()``)::

            User.paginate(User.name.ilike("%ada%") | User.email.ilike("%ada%"),
                          is_active=True, page=request.args.get("page"),
                          order_by=request.args.get("sort"))

        ``page`` and ``per_page`` may be passed straight from
        ``request.args``: missing, non-numeric or out-of-range values fall
        back to page 1 and 10 per page, and ``per_page`` is capped at
        ``max_per_page`` (``None`` for no cap). A page past the end returns
        empty ``items``, never an error.

        Args:
            order_by: Sort order. Column names as strings, ``-`` for
                descending (``"-created_at"``, ``"name,-created_at"``), so a
                ``?sort=`` query parameter can be passed in; an unknown or
                hidden name raises ``InvalidSortError`` (HTTP 400). Column
                expressions (``User.name.desc()``) and lists also work.
                Replaces any ORDER BY on ``query``. The primary key is always
                added last, so a row never appears on two pages. Default:
                ``created_at`` (when present), then primary key.
            query: A ``select(Model)`` statement to paginate instead of the
                whole table, for ranges, joins, ``OR`` and so on. Start from
                ``Model.select()``.
            include_deleted: Include soft-deleted rows.
            count: ``False`` skips the ``COUNT`` query (useful on large
                tables); ``total`` and ``pages`` are then ``None`` but
                ``has_next`` is still exact.
            **filters: Exact-match ``column=value`` filters, as in
                ``find()``.

        Returns:
            ``{"items", "total", "pages", "page", "per_page", "has_next",
            "has_prev", "next_page", "prev_page"}``
        """
        # 1.0 took page/per_page positionally: paginate(2, 20).
        legacy: list[Any] = []
        while criteria and len(legacy) < 2 and not _is_condition(criteria[0]) and (
            criteria[0] is None or isinstance(criteria[0], (int, str))
        ):
            legacy.append(criteria[0])
            criteria = criteria[1:]
        if legacy:
            warnings.warn(
                "Passing page/per_page to paginate() by position is deprecated; "
                "use paginate(page=..., per_page=...).",
                DeprecationWarning,
                stacklevel=2,
            )
            page = legacy[0]
            if len(legacy) > 1:
                per_page = legacy[1]

        page = min(_positive_int(page, 1), _MAX_PAGE)
        per_page = _positive_int(per_page, _DEFAULT_PER_PAGE)
        if max_per_page is not None:
            per_page = min(per_page, max(1, max_per_page))

        if query is None:
            stmt: sa.Select[Any] = sa.select(cls)
        elif isinstance(query, sa.Select):
            stmt = query
        else:
            raise TypeError(
                f"query must be a select() statement such as {cls.__name__}.select(), "
                f"not {type(query).__name__}"
            )

        mapper = sa.inspect(cls)
        conditions = cls._conditions(criteria, filters, "paginate")
        if conditions:
            stmt = stmt.where(*conditions)

        if include_deleted:
            stmt = stmt.execution_options(include_deleted=True)
        include_deleted = bool(stmt.get_execution_options().get("include_deleted", False))

        pk = list(mapper.primary_key)
        if order_by is not None:
            stmt = stmt.order_by(None).order_by(*cls._order_clauses(order_by), *pk)
        else:
            default = [cls.created_at] if "created_at" in mapper.column_attrs else []  # type: ignore[attr-defined]
            stmt = stmt.order_by(*default, *pk)

        session = cls._session()
        offset = (page - 1) * per_page
        rows = list(
            session.execute(stmt.limit(per_page + 1).offset(offset)).unique().scalars()
        )
        has_next = len(rows) > per_page
        items = rows[:per_page]

        total: int | None = None
        if not count:
            pass
        elif not has_next and (items or page == 1):
            total = offset + len(items)  # last page reached: no COUNT needed
        else:
            count_stmt = sa.select(sa.func.count()).select_from(stmt.order_by(None).subquery())
            if include_deleted:
                count_stmt = count_stmt.execution_options(include_deleted=True)
            total = session.scalar(count_stmt) or 0

        pages = None if total is None else -(-total // per_page)
        prev_page = page - 1 if page > 1 else None
        if prev_page is not None and pages is not None:
            prev_page = min(prev_page, pages) or None  # past the end: point at the last page
        return {
            "items": items,
            "total": total,
            "pages": pages,
            "page": page,
            "per_page": per_page,
            "has_next": has_next,
            "has_prev": prev_page is not None,
            "next_page": page + 1 if has_next else None,
            "prev_page": prev_page,
        }


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------


def _json_safe(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (uuid.UUID, Decimal)):
        return str(value)
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _flagged_column(flags: tuple[str, ...], args: Any, kwargs: dict[str, Any]) -> Any:
    info = dict(kwargs.pop("info", None) or {})
    info.update(dict.fromkeys(flags, True))
    return mapped_column(*args, info=info, **kwargs)


def hidden_column(*args: Any, **kwargs: Any) -> Any:
    """A ``mapped_column`` that ``to_dict()`` never serialises (never *read
    out*). Same arguments as ``db.Column``::

        internal_notes = hidden_column(db.Text)

    Shorthand for ``info={"hidden": True}``, which also works on
    ``db.Column``, ``mapped_column`` and ``db.relationship``.
    """
    return _flagged_column(("hidden",), args, kwargs)


def protected_column(*args: Any, **kwargs: Any) -> Any:
    """A ``mapped_column`` that ``update()``/``create_or_abort()`` never set
    from input (never *written in*). Same arguments as ``db.Column``::

        is_admin = protected_column(db.Boolean, default=False)

    Shorthand for ``info={"protected": True}``, which also works on
    ``db.Column``, ``mapped_column`` and ``db.relationship``.
    """
    return _flagged_column(("protected",), args, kwargs)


def secret_column(*args: Any, **kwargs: Any) -> Any:
    """Hidden **and** protected: never read out, never written in. Use for
    password hashes, API keys and tokens::

        password_hash = secret_column(db.String(255), nullable=False)
    """
    return _flagged_column(("hidden", "protected"), args, kwargs)


_flag_cache: weakref.WeakKeyDictionary[type, dict[str, frozenset[str]]] = weakref.WeakKeyDictionary()


def _flagged_keys(cls: type, flag: str) -> frozenset[str]:
    """Attribute names on ``cls`` whose column or relationship has
    ``info={flag: True}``."""
    per_cls = _flag_cache.setdefault(cls, {})
    keys = per_cls.get(flag)
    if keys is None:
        mapper = sa.inspect(cls)
        found = set()
        for attr in mapper.column_attrs:
            if attr.info.get(flag) or any(c.info.get(flag) for c in attr.columns):
                found.add(attr.key)
        for rel in mapper.relationships:
            if rel.info.get(flag):
                found.add(rel.key)
        keys = per_cls[flag] = frozenset(found)
    return keys


class SerializerMixin:
    """``to_dict()`` with hidden fields, depth control and cycle safety."""

    #: Never serialised, at any depth. Use for secrets such as password hashes.
    #: Columns can instead be marked with ``hidden_column(...)`` or
    #: ``info={"hidden": True}``; both mechanisms are combined.
    __hidden_fields__: ClassVar[frozenset[str]] = frozenset()

    def to_dict(
        self,
        depth: int | None = 1,
        exclude: Iterable[str] = (),
        json_safe: bool = False,
        _seen: set[int] | None = None,
    ) -> dict[str, Any]:
        """
        Dictionary of column values and related objects.

        Args:
            depth: How many relationship levels to follow. ``0`` returns
                columns only, ``None`` follows every level. Objects already
                serialised higher in the tree are skipped, so bidirectional
                relationships never recurse forever.
            exclude: Extra field names to leave out of this object.
            json_safe: Convert datetimes/dates to ISO strings, UUIDs and
                Decimals to ``str`` and enums to their value, so the result
                can go straight to ``jsonify``.
        """
        skip = set(exclude) | self.__hidden_fields__ | _flagged_keys(type(self), "hidden")
        seen = set() if _seen is None else _seen
        seen.add(id(self))
        mapper = sa.inspect(type(self))

        data: dict[str, Any] = {}
        for attr in mapper.column_attrs:
            if attr.key not in skip:
                value = getattr(self, attr.key)
                data[attr.key] = _json_safe(value) if json_safe else value

        if depth is not None and depth <= 0:
            return data
        child_depth = None if depth is None else depth - 1

        def dump(obj: Any) -> dict[str, Any]:
            return obj.to_dict(depth=child_depth, json_safe=json_safe, _seen=seen)

        for rel in mapper.relationships:
            if rel.key in skip:
                continue
            value = getattr(self, rel.key)
            if value is None:
                data[rel.key] = None
            elif rel.uselist:
                data[rel.key] = [dump(o) for o in value if id(o) not in seen]
            elif id(value) not in seen:
                data[rel.key] = dump(value)
        return data


# ---------------------------------------------------------------------------
# Batteries-included combination
# ---------------------------------------------------------------------------


class BaseModelMixin(UUIDMixin, TimestampMixin, CRUDMixin, SerializerMixin):
    """UUID key + timestamps + CRUD/query helpers + ``to_dict()``."""
