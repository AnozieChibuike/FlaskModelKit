import json

import pytest
from sqlalchemy.orm import selectinload

from flask_modelkit import InvalidSortError

from .models import Author, Book, Counter, Member, Post


def make_authors(n):
    return [Author.create(name=f"a{i:02d}") for i in range(n)]


def names(page):
    return [a.name for a in page["items"]]


def test_metadata(app):
    make_authors(25)
    first = Author.paginate(page=1, per_page=10)
    middle = Author.paginate(page=2, per_page=10)
    last = Author.paginate(page=3, per_page=10)
    assert {k: v for k, v in first.items() if k != "items"} == {
        "total": 25, "pages": 3, "page": 1, "per_page": 10,
        "has_next": True, "has_prev": False, "next_page": 2, "prev_page": None,
    }
    assert (middle["has_prev"], middle["prev_page"], middle["next_page"]) == (True, 1, 3)
    assert (len(last["items"]), last["has_next"], last["next_page"], last["total"]) == (5, False, None, 25)


def test_every_row_appears_once(app):
    make_authors(23)
    seen = []
    page = 1
    while page:
        result = Author.paginate(page=page, per_page=4)
        seen += names(result)
        page = result["next_page"]
    assert seen == [f"a{i:02d}" for i in range(23)]


def test_empty_table(app):
    result = Author.paginate()
    assert (result["items"], result["total"], result["pages"], result["has_next"]) == ([], 0, 0, False)


def test_page_past_the_end(app):
    make_authors(7)
    result = Author.paginate(page=9, per_page=5)
    assert result["items"] == [] and result["total"] == 7 and result["pages"] == 2
    assert result["prev_page"] == 2 and result["has_prev"] and not result["has_next"]


@pytest.mark.parametrize(
    "page, per_page, expected",
    [
        ("2", "3", (2, 3)),
        (" 2 ", None, (2, 10)),
        (None, None, (1, 10)),
        ("abc", "x", (1, 10)),
        ("2.5", "", (1, 10)),
        (0, 0, (1, 10)),
        (-4, -1, (1, 10)),
        (True, True, (1, 10)),
    ],
)
def test_page_and_per_page_from_request_args(app, page, per_page, expected):
    result = Author.paginate(page=page, per_page=per_page)
    assert (result["page"], result["per_page"]) == expected


def test_per_page_is_capped(app):
    make_authors(3)
    assert Author.paginate(per_page=10_000)["per_page"] == 100
    assert Author.paginate(per_page="500", max_per_page=50)["per_page"] == 50
    assert Author.paginate(per_page=500, max_per_page=None)["per_page"] == 500


def test_huge_page_number_does_not_overflow(app):
    make_authors(2)
    result = Author.paginate(page=str(10**30), per_page=100)
    assert result["items"] == [] and result["total"] == 2 and result["page"] == 2**31 - 1


def test_filters(app):
    for i in range(6):
        Author.create(name="even" if i % 2 == 0 else "odd")
    result = Author.paginate(per_page=2, name="even")
    assert result["total"] == 3 and set(names(result)) == {"even"}
    with pytest.raises(TypeError, match="nope"):
        Author.paginate(nope=1)


def test_order_by_strings(app):
    for n in ["b", "a", "c", "a"]:
        Author.create(name=n)
    assert names(Author.paginate(order_by="name")) == ["a", "a", "b", "c"]
    assert names(Author.paginate(order_by="-name")) == ["c", "b", "a", "a"]
    assert names(Author.paginate(order_by=" -name , created_at ")) == ["c", "b", "a", "a"]
    assert names(Author.paginate(order_by=["name"])) == ["a", "a", "b", "c"]


def test_order_by_expression(app):
    for n in ["b", "a", "c"]:
        Author.create(name=n)
    assert names(Author.paginate(order_by=Author.name.desc())) == ["c", "b", "a"]
    assert names(Author.paginate(order_by=[Author.name])) == ["a", "b", "c"]


def test_order_by_ties_are_stable_across_pages(app):
    for i in range(9):
        Author.create(name="same")
    ids = []
    for page in (1, 2, 3):
        ids += [a.id for a in Author.paginate(page=page, per_page=3, order_by="-name")["items"]]
    assert len(set(ids)) == 9


def test_order_by_unknown_or_hidden_field_is_a_400(app):
    with pytest.raises(InvalidSortError) as exc:
        Author.paginate(order_by="name,-drop table,books")
    err = exc.value
    assert err.code == 400 and err.fields == ["drop table", "books"]
    body = json.loads(err.get_body())
    assert body["error"] == "invalid_sort" and body["fields"] == ["drop table", "books"]

    with pytest.raises(InvalidSortError):
        Member.paginate(order_by="password_hash")
    with pytest.raises(InvalidSortError):
        Member.paginate(order_by="api_key")
    assert "password_hash" not in Member.sortable_fields()
    assert "email" in Member.sortable_fields()


def test_custom_query(app):
    for n in ["ada", "bob", "adam", "cy"]:
        Author.create(name=n)
    stmt = Author.select().where(Author.name.like("ad%"))
    result = Author.paginate(query=stmt, per_page=1)
    assert result["total"] == 2 and names(result) == ["ada"]
    # order_by replaces the query's own order
    stmt = Author.select().order_by(Author.name)
    assert names(Author.paginate(query=stmt, order_by="-name"))[0] == "cy"
    assert names(Author.paginate(query=stmt))[0] == "ada"


def test_custom_query_must_be_select(app):
    with pytest.raises(TypeError, match="select"):
        Author.paginate(query="SELECT * FROM author")


def test_eager_loaded_collections(app):
    for i in range(3):
        a = Author.create(name=str(i))
        for j in range(3):
            Book.create(title=f"{i}{j}", author=a)
    stmt = Author.select().options(selectinload(Author.books))
    result = Author.paginate(query=stmt, per_page=2)
    assert len(result["items"]) == 2 and all(len(a.books) == 3 for a in result["items"])


def test_soft_deleted_rows(app):
    posts = [Post.create(title=str(i)) for i in range(5)]
    posts[0].soft_delete()
    posts[1].soft_delete()
    assert Post.paginate(per_page=2)["total"] == 3
    assert Post.paginate(per_page=2, include_deleted=True)["total"] == 5
    # include_deleted set on the query applies to the count too
    assert Post.paginate(query=Post.select(include_deleted=True), per_page=2)["total"] == 5


def test_count_false_skips_count_query(app, sql):
    make_authors(5)
    sql.clear()
    result = Author.paginate(per_page=2, count=False)
    assert (result["total"], result["pages"], result["has_next"], result["next_page"]) == (None, None, True, 2)
    assert len(result["items"]) == 2 and len(sql) == 1
    last = Author.paginate(page=3, per_page=2, count=False)
    assert (last["has_next"], len(last["items"])) == (False, 1)


def test_count_skipped_when_last_page_is_reached(app, sql):
    make_authors(5)
    sql.clear()
    assert Author.paginate(page=1, per_page=10)["total"] == 5
    assert Author.paginate(page=2, per_page=3)["total"] == 5
    assert not any("count(" in s.lower() for s in sql)
    Author.paginate(page=1, per_page=3)
    assert any("count(" in s.lower() for s in sql)


def test_model_without_timestamps(app):
    for i in range(4):
        Counter.create(label=str(i))
    assert [c.label for c in Counter.paginate(per_page=10)["items"]] == ["0", "1", "2", "3"]
    assert [c.label for c in Counter.paginate(order_by="-id")["items"]] == ["3", "2", "1", "0"]
