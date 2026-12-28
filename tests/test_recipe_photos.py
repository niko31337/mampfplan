"""Own photos for recipes: upload in the app (also afterwards) and via the MCP server."""

import re

import httpx
import pytest
from sqlalchemy import select

from app import converter
from app.config import Settings
from app.db import SessionLocal
from app.models import Recipe, Space
from app.services import images
from app.services.images import UPLOAD_HOST, ImageCache
from tests.conftest import TOKEN
from tests.test_mcp import Claude, enable

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 500
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 500


@pytest.fixture
def cache(tmp_path, monkeypatch):
    offline = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    cache = ImageCache(tmp_path / "cache", offline, 400, upload_directory=tmp_path / "recipe_images")
    monkeypatch.setattr(images, "get_image_cache", lambda: cache)
    return cache


def recipe(title: str) -> Recipe:
    with SessionLocal() as db:
        return db.scalars(select(Recipe).where(Recipe.title == title)).one()


def create(web, title="Pfannkuchen", **files):
    web.get("/recipes/new")
    data = {"title": title, "ingredients": "200 g Mehl\n2 Eier", "steps": "Backen.", "csrf_token": web.client.cookies.get("mp_csrf")}
    return web.client.post(f"{web.base}/recipes/new", data=data, files=files or None, follow_redirects=False)


def edit(web, recipe_id: int, files=None, **fields):
    data = {"title": "Pfannkuchen", "ingredients": "200 g Mehl", "steps": "Backen.", "csrf_token": web.client.cookies.get("mp_csrf")}
    data.update(fields)
    return web.client.post(f"{web.base}/recipes/{recipe_id}/edit", data=data, files=files, follow_redirects=False)


# --- Storage -------------------------------------------------------------------------------------


def test_uploads_are_kept_apart_from_the_cache_and_never_pruned(cache):
    url = cache.store_upload(JPEG)
    assert url.startswith(f"https://{UPLOAD_HOST}/") and url.endswith(".jpg")
    assert cache.store_upload(JPEG) == url  # same content, same address
    path, mime = cache.lookup(url)
    assert path.parent == cache.upload_directory and mime == "image/jpeg"
    for name in ("a", "b", "c"):  # fill the (tiny) cache far beyond its limit
        (cache.directory / f"{name}.jpg").write_bytes(b"x" * 300)
    cache.prune()
    assert cache.get(url) == (path, "image/jpeg")
    assert cache.store_upload(b"<svg onload=alert(1)>") is None  # only real pictures
    assert cache.store_upload(b"\x00\x00\x01\x00icon") is None  # no favicons
    assert cache.store_upload(b"\xff\xd8\xff" + b"x" * images.MAX_UPLOAD_BYTES) is None  # too big
    assert cache.get(f"https://{UPLOAD_HOST}/{'0' * 64}.jpg") is None  # unknown: nothing is fetched


def test_default_folder_lies_next_to_the_database():
    from pathlib import Path

    assert Settings(database_url="sqlite:////data/mampfplan.db").recipe_image_path == Path("/data/recipe_images")
    assert Settings(recipe_image_dir="/srv/fotos").recipe_image_path == Path("/srv/fotos")


# --- In the app ----------------------------------------------------------------------------------


def test_add_photo_to_an_existing_recipe_later(web, cache):
    assert create(web).status_code == 303
    pancake = recipe("Pfannkuchen")
    assert pancake.image_url is None
    form = web.get(f"/recipes/{pancake.id}/edit").text
    assert 'enctype="multipart/form-data"' in form and 'name="photo"' in form
    assert 'name="remove_image"' not in form  # nothing to remove yet

    assert edit(web, pancake.id, files={"photo": ("pfannkuchen.jpg", JPEG, "image/jpeg")}).status_code == 303
    url = recipe("Pfannkuchen").image_url
    assert url.startswith(f"https://{UPLOAD_HOST}/")
    detail = web.get(f"/recipes/{pancake.id}").text
    src = re.search(r'<img class="hero" src="([^"]+)"', detail)[1].replace("&amp;", "&")
    served = web.client.get(src)
    assert served.status_code == 200 and served.content == JPEG and served.headers["content-type"] == "image/jpeg"
    assert "Pfannkuchen" in web.get("/history").text  # undoable like every edit

    form = web.get(f"/recipes/{pancake.id}/edit").text
    assert 'name="remove_image"' in form
    edit(web, pancake.id)  # saving without a new photo keeps the picture
    assert recipe("Pfannkuchen").image_url == url
    edit(web, pancake.id, files={"photo": ("neu.png", PNG, "image/png")}, remove_image="1")  # new photo wins
    assert recipe("Pfannkuchen").image_url.endswith(".png")
    edit(web, pancake.id, remove_image="1")
    assert recipe("Pfannkuchen").image_url is None


def test_invalid_photo_is_refused_and_nothing_changes(web, cache):
    create(web)
    pancake = recipe("Pfannkuchen")
    response = edit(web, pancake.id, files={"photo": ("x.svg", b"<svg/>", "image/svg+xml")}, title="Crêpes")
    assert response.status_code == 422
    assert "JPEG, PNG, WebP oder GIF" in response.text and 'value="Crêpes"' in response.text  # input kept
    assert recipe("Pfannkuchen").image_url is None


def test_new_recipe_with_photo(web, cache):
    assert create(web, "Waffeln", photo=("waffel.jpg", JPEG, "image/jpeg")).status_code == 303
    assert recipe("Waffeln").image_url.startswith(f"https://{UPLOAD_HOST}/")


def test_upload_needs_the_csrf_token(web, cache):
    create(web)
    pancake = recipe("Pfannkuchen")
    response = edit(web, pancake.id, files={"photo": ("x.jpg", JPEG, "image/jpeg")}, csrf_token="falsch")
    assert response.status_code == 403
    assert recipe("Pfannkuchen").image_url is None


# --- Via the MCP server --------------------------------------------------------------------------


@pytest.fixture
def claude(web):
    enable(web, "mcp")
    return Claude()


def test_update_recipe_changes_only_what_is_given(claude, cache, monkeypatch):
    created = claude.call(
        "create_recipe", title="Linsensuppe", servings=4, ingredients=["250 g Linsen", "2 Karotten"],
        steps=["Kochen."], source_url="https://oma.example/linsen",
    )  # fmt: skip
    rid = created["id"]
    updated = claude.call("update_recipe", recipe_id=rid, servings=2)
    assert updated["servings"] == 2 and updated["title"] == "Linsensuppe"
    assert updated["ingredients"] == ["250 g Linsen", "2 Karotten"] and updated["steps"] == created["steps"]

    updated = claude.call(
        "update_recipe", recipe_id=rid, title="Rote Linsensuppe",
        ingredients=["250 g rote Linsen", "1 Zwiebel", "Salz"], steps=["Zwiebel anschwitzen.", "Linsen kochen."],
    )  # fmt: skip
    assert updated["title"] == "Rote Linsensuppe" and updated["servings"] == 2
    assert updated["ingredients"] == ["250 g rote Linsen", "1 Zwiebel", "Salz"]
    assert updated["steps"].startswith("1. Zwiebel anschwitzen.")
    assert "https://oma.example/linsen" in updated["steps"].splitlines()[-1]  # source stays the last line
    assert updated["has_image"] is False

    fetched = []
    monkeypatch.setattr(converter, "fetch_image", lambda url: fetched.append(url) or JPEG)
    updated = claude.call("update_recipe", recipe_id=rid, image_url="https://bilder.example/suppe.jpg")
    assert fetched == ["https://bilder.example/suppe.jpg"] and updated["has_image"] is True
    assert recipe("Rote Linsensuppe").image_url.startswith(f"https://{UPLOAD_HOST}/")  # own copy, never pruned
    assert claude.call("update_recipe", recipe_id=rid, remove_image=True)["has_image"] is False


def test_update_recipe_errors_change_nothing(claude, cache, monkeypatch):
    rid = claude.call("create_recipe", title="Brot", ingredients=["500 g Mehl"])["id"]
    assert "nothing to change" in claude.fails("update_recipe", recipe_id=rid)
    assert "required" in claude.fails("update_recipe", recipe_id="Brot", title="x")
    assert "not found" in claude.fails("update_recipe", recipe_id=999999, title="x")
    assert "https" in claude.fails("update_recipe", recipe_id=rid, title="Neu", image_url="http://bilder.example/b.jpg")
    monkeypatch.setattr(converter, "fetch_image", lambda url: b"<html>kein Bild</html>")
    assert "no JPEG" in claude.fails("update_recipe", recipe_id=rid, title="Neu", image_url="https://bilder.example/b")
    assert recipe("Brot").title == "Brot"  # the title was not changed either


def test_recipes_of_other_households_cannot_be_edited(claude, cache):
    with SessionLocal() as db:
        other = Space(name="Nachbarn", token="neighbour-token-0123456789abcd")
        db.add(other)
        db.flush()
        foreign = Recipe(space_id=other.id, title="Geheimrezept", steps="", source="manual", created_by="Nachbar")
        db.add(foreign)
        db.commit()
        foreign_id = foreign.id
        assert db.scalars(select(Space).where(Space.token == TOKEN)).one().id != other.id
    assert "not found" in claude.fails("update_recipe", recipe_id=foreign_id, title="Gehackt")
    assert recipe("Geheimrezept").title == "Geheimrezept"


def test_create_recipe_with_picture(claude, cache, monkeypatch):
    monkeypatch.setattr(converter, "fetch_image", lambda url: PNG)
    created = claude.call("create_recipe", title="Salat", ingredients=["1 Kopfsalat"], image_url="https://bilder.example/s.png")
    assert created["has_image"] is True and recipe("Salat").image_url.endswith(".png")
