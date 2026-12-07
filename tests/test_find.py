import pytest

from flask_modelkit import InvalidSortError

from .models import Author, Customer, Post


@pytest.fixture
def people(app):
    for name in ["ada", "adam", "bob", "cy", "dee"]:
        Author.create(name=name)


def names(rows):
    return sorted(a.name for a in rows)


def test_find_with_conditions(people):
    assert names(Author.find(Author.name.like("ad%"))) == ["ada", "adam"]
    assert names(Author.find(Author.name.in_(["bob", "cy", "zz"]))) == ["bob", "cy"]
    assert names(Author.find(Author.name >= "c")) == ["cy", "dee"]


def test_find_or_and_not_without_imports(people):
    assert names(Author.find((Author.name == "ada") | (Author.name == "bob"))) == ["ada", "bob"]
    assert names(Author.find(~Author.name.like("ad%"))) == ["bob", "cy", "dee"]
    assert names(Author.find(Author.name.like("%d%") & ~Author.name.like("%m"))) == ["ada", "dee"]


def test_find_combines_conditions_and_keywords(people):
    assert names(Author.find(Author.name.like("ad%"), name="adam")) == ["adam"]
    assert names(Author.find(name="cy")) == ["cy"]
    assert len(Author.find()) == 5


def test_find_order_by_and_limit(people):
    assert [a.name for a in Author.find(order_by="-name")] == ["dee", "cy", "bob", "adam", "ada"]
    assert [a.name for a in Author.find(order_by=Author.name, limit=2)] == ["ada", "adam"]
    assert Author.find(limit=0) == []
    with pytest.raises(InvalidSortError):
        Author.find(order_by="nope")


def test_find_one(people):
    assert Author.find_one(Author.name.like("b%")).name == "bob"
    assert Author.find_one(order_by="-name").name == "dee"
    assert Author.find_one(name="zz") is None


def test_boolean_column_as_condition(app):
    Customer.create(name="a", email="a@x.io", password_hash="h", is_vip=True)
    Customer.create(name="b", email="b@x.io", password_hash="h")
    assert [c.name for c in Customer.find(Customer.is_vip)] == ["a"]
    assert [c.name for c in Customer.find(~Customer.is_vip)] == ["b"]


def test_find_rejects_non_conditions(people):
    with pytest.raises(TypeError, match=r"Author.get\(id\)"):
        Author.find("some-id")
    with pytest.raises(TypeError, match="SQL conditions"):
        Author.find(True)  # e.g. a comparison evaluated in Python
    with pytest.raises(TypeError, match="nope"):
        Author.find(nope=1)


def test_old_names_take_conditions(people):
    assert names(Author.filter_all(Author.name.like("ad%"))) == ["ada", "adam"]
    assert Author.filter_one(Author.name == "cy").name == "cy"
    assert Author.filter_all(name="bob")[0].name == "bob"


def test_count_and_exists_take_conditions(people, sql):
    sql.clear()
    assert Author.count_all() == 5
    assert Author.count_all(Author.name.like("ad%")) == 2
    assert Author.filter_and_count_all(Author.name.like("ad%"), name="ada") == 1
    assert Author.exists(Author.name > "c")
    assert not Author.exists(Author.name > "z")
    assert all("count(" in s.lower() or "exists" in s.lower() for s in sql)


def test_soft_deleted_rows(app):
    keep, gone = Post.create(title="keep"), Post.create(title="gone")
    gone.soft_delete()
    assert [p.title for p in Post.find(Post.title.like("%"))] == ["keep"]
    assert len(Post.find(include_deleted=True)) == 2
    assert Post.find_one(title="gone") is None
    assert Post.find_one(title="gone", include_deleted=True) is gone
    assert Post.count_all() == 1 and Post.count_all(include_deleted=True) == 2
    assert not Post.exists(title="gone") and Post.exists(title="gone", include_deleted=True)


def test_paginate_takes_conditions(people):
    page = Author.paginate(Author.name.like("ad%") | (Author.name == "dee"), per_page=2, order_by="name")
    assert [a.name for a in page["items"]] == ["ada", "adam"]
    assert page["total"] == 3 and page["next_page"] == 2


def search(q):
    """The search recipe from the docs."""
    words = q[:100].split()[:10]
    return [Customer.name.icontains(w, autoescape=True) | Customer.email.icontains(w, autoescape=True) for w in words]


def test_search_recipe(app):
    for name, email in [("Ada Obi", "ada@lagos.ng"), ("Bob", "bob@x.io"), ("50% Off", "deals@x.io"), ("500 Off", "x@x.io")]:
        Customer.create(name=name, email=email, password_hash="h")
    found = lambda q: sorted(c.name for c in Customer.paginate(*search(q))["items"])  # noqa: E731
    assert found("ADA") == ["Ada Obi"]
    assert found("ada lagos") == ["Ada Obi"]          # each word matches some field
    assert found("ada bob") == []                     # every word must match
    assert found("50%") == ["50% Off"]                # % is literal, not a wildcard
    assert found("5_0") == []                         # _ is literal too
    assert len(found("   ")) == 4                     # empty search lists everything


def test_paginate_positional_page_is_deprecated(people):
    with pytest.warns(DeprecationWarning, match="by position"):
        page = Author.paginate(2, 2)
    assert (page["page"], page["per_page"], len(page["items"])) == (2, 2, 2)
    with pytest.warns(DeprecationWarning):
        page = Author.paginate(1, 2, Author.name.like("ad%"))
    assert page["total"] == 2
