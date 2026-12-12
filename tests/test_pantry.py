"""Pantry and emergency supply (feature flag „pantry“ per household)."""

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.config import today
from app.db import SessionLocal
from app.models import ShoppingItem, Space, StockItem
from app.services import features, pantry
from tests.conftest import TOKEN


def space() -> Space:
    with SessionLocal() as db:
        return db.scalars(select(Space).where(Space.token == TOKEN)).one()


def enable(web, on: bool = True):
    response = web.post(f"/households/{space().id}/features", {"features": ["pantry"] if on else []})
    assert response.status_code == 303


def stock() -> dict[str, StockItem]:
    with SessionLocal() as db:
        return {i.name: i for i in db.scalars(select(StockItem))}


@pytest.fixture
def pantry_web(web):
    enable(web)
    return web


# --- Feature flag --------------------------------------------------------------------------------


def test_pantry_is_hidden_without_the_feature_flag(web):
    assert web.get("/pantry").status_code == 404
    assert web.post("/pantry/add", {"name": "Reis"}).status_code == 404
    assert "/pantry" not in web.get("/plan").text
    enable(web)
    assert web.get("/pantry").status_code == 200
    assert f'href="{web.base}/pantry"' in web.get("/plan").text  # tab in the navigation
    enable(web, False)
    assert web.get("/pantry").status_code == 404


def test_only_the_admin_household_switches_features(web):
    from tests.test_households_manage import create_household

    other = create_household(web, "Familie Schmidt", "Mia").login("Mia")
    with SessionLocal() as db:
        other_space = db.scalars(select(Space).where(Space.name == "Familie Schmidt")).one()
    assert other.post(f"/households/{other_space.id}/features", {"features": ["pantry"]}).status_code == 404
    assert web.post(f"/households/{other_space.id}/features", {"features": ["pantry", "unknown"]}).status_code == 303
    with SessionLocal() as db:
        assert features.enabled(db.get(Space, other_space.id)) == {"pantry"}
        assert not features.has(db.get(Space, space().id), "pantry")  # per household
    assert other.get("/pantry").status_code == 200


# --- Stock ---------------------------------------------------------------------------------------


def test_add_merge_adjust_edit_delete(pantry_web):
    web = pantry_web
    web.post("/pantry/add", {"name": "5 kg Reis", "target": "8"}, htmx=True)
    web.post("/pantry/add", {"name": "2 kg Reis"}, htmx=True)
    rice = stock()["Reis"]
    assert (rice.amount, rice.unit, rice.target, rice.group) == (7, "kg", 8, "grains")

    web.post(f"/pantry/{rice.id}/adjust", {"direction": "up"}, htmx=True)
    assert stock()["Reis"].amount == 8
    web.post("/pantry/add", {"name": "500 g Linsen"})
    lentils = stock()["Linsen"]
    assert lentils.group == "vegetables"
    web.post(f"/pantry/{lentils.id}/adjust", {"direction": "down"})
    assert stock()["Linsen"].amount == 400  # step 100 for g
    for _ in range(6):
        web.post(f"/pantry/{lentils.id}/adjust", {"direction": "down"})
    assert stock()["Linsen"].amount == 0  # never below 0

    response = web.post(
        f"/pantry/{lentils.id}/edit",
        {"name": "Rote Linsen", "amount": "3", "unit": "Dose", "target": "4,5", "group": "vegetables",
         "unit_weight": "400", "best_before": "2027-05-01"},
        htmx=True,
    )  # fmt: skip
    assert response.status_code == 200
    edited = stock()["Rote Linsen"]
    assert (edited.amount, edited.unit, edited.target, edited.unit_weight, edited.best_before) == (
        3, "Dose", 4.5, 400, date(2027, 5, 1)
    )
    assert web.post(f"/pantry/{lentils.id}/edit", {"name": "X", "amount": "viel"}, htmx=True).status_code == 400

    web.post(f"/pantry/{lentils.id}/delete")
    assert "Rote Linsen" not in stock()
    web.post("/undo")
    assert "Rote Linsen" in stock()


def test_items_of_other_households_are_off_limits(pantry_web):
    with SessionLocal() as db:
        other = Space(token="other-token-0123456789abcdefghij", name="Andere", features="pantry")
        db.add(other)
        db.flush()
        item = StockItem(space_id=other.id, name="Fremd", amount=1, unit="", group="other")
        db.add(item)
        db.commit()
        item_id = item.id
    assert pantry_web.post(f"/pantry/{item_id}/delete").status_code == 404
    assert pantry_web.post(f"/pantry/{item_id}/adjust", {"direction": "up"}).status_code == 404


# --- Comparison with targets and the emergency supply --------------------------------------------


def test_warning_below_target_and_shopping_the_missing_amount(pantry_web):
    web = pantry_web
    web.post("/pantry/add", {"name": "3 l Speiseöl", "target": "5"})
    page = web.get("/pantry").text
    assert "Unter der Soll-Menge" in page
    assert 'class="tab-badge"' in page  # badge in the navigation
    oil = stock()["Speiseöl"]
    web.post(f"/pantry/{oil.id}/shop", htmx=True)
    with SessionLocal() as db:
        item = db.scalars(select(ShoppingItem)).one()
    assert (item.name, item.amount, item.unit) == ("Speiseöl", 2, "l")


def test_emergency_supply_per_group_scaled_to_household(pantry_web):
    web = pantry_web
    web.post("/pantry/settings", {"persons": "2", "days": "10"})
    web.post("/pantry/add", {"name": "40 l Wasser"})  # 2 × 20 l → enough
    web.post("/pantry/add", {"name": "4 kg Nudeln"})  # needs 7 kg
    web.post("/pantry/add", {"name": "6 Dose Thunfisch"})  # no weight yet → not counted
    with SessionLocal() as db:
        view = pantry.overview(db, db.get(Space, space().id), today())
    by_key = {g.group.key: g for g in view.groups}
    assert by_key["drinks"].ok and by_key["drinks"].required == 40
    assert not by_key["grains"].ok and by_key["grains"].required == 7
    assert by_key["grains"].days_covered == pytest.approx(4 / 0.7)
    assert [i.name for i in by_key["protein"].uncounted] == ["Thunfisch"]

    tuna = stock()["Thunfisch"]
    web.post(f"/pantry/{tuna.id}/edit", {"name": "Thunfisch", "amount": "6", "unit": "Dose", "group": "protein", "unit_weight": "250"})
    with SessionLocal() as db:
        view = pantry.overview(db, db.get(Space, space().id), today())
    protein = next(g for g in view.groups if g.group.key == "protein")
    assert protein.current == pytest.approx(1.5) and not protein.uncounted
    assert not protein.ok  # 3 kg for 2 people

    page = web.get("/pantry").text
    assert "Notvorrat für 2 Personen und 10 Tage" in page
    assert "Notvorrat für 10 Tage unterschritten" in page


def test_persons_default_to_profiles_and_days_scale(pantry_web):
    with SessionLocal() as db:
        s = db.get(Space, space().id)
        assert pantry.persons(db, s) == 2  # Anna, Ben
        s.pantry_days = 20
        db.commit()
        grains = next(g for g in pantry.overview(db, s, today()).groups if g.group.key == "grains")
    assert grains.required == pytest.approx(3.5 * 2 * 2)


def test_expiry_warnings(pantry_web):
    web = pantry_web
    web.post("/pantry/add", {"name": "1 Glas Honig"})
    web.post("/pantry/add", {"name": "2 Dose Mais"})
    honey, corn = stock()["Honig"], stock()["Mais"]
    web.post(f"/pantry/{honey.id}/edit", {"name": "Honig", "amount": "1", "unit": "Glas", "best_before": (today() - timedelta(days=1)).isoformat()})
    web.post(f"/pantry/{corn.id}/edit", {"name": "Mais", "amount": "2", "unit": "Dose", "best_before": (today() + timedelta(days=5)).isoformat()})
    with SessionLocal() as db:
        view = pantry.overview(db, db.get(Space, space().id), today())
    assert [i.name for i in view.expired] == ["Honig"]
    assert [i.name for i in view.expiring] == ["Mais"]


# --- Hint on the shopping list -------------------------------------------------------------------


def test_shopping_list_warns_about_items_in_stock(pantry_web):
    web = pantry_web
    web.post("/pantry/add", {"name": "6 Dose Kidneybohnen"})
    web.post("/pantry/add", {"name": "2 l H-Milch"})
    response = web.post("/shopping/add", {"name": "Kidneybohnen"}, htmx=True)
    assert "Schon im Vorrat: 6 Dose" in response.text  # toast
    web.post("/shopping/add", {"name": "Milch"}, htmx=True)
    page = web.get("/shopping").text
    assert page.count('class="stock-hint"') == 2
    assert "Schon im Vorrat: 2 l" in page
    web.post("/shopping/add", {"name": "Kokosmilch"}, htmx=True)
    assert web.get("/shopping").text.count('class="stock-hint"') == 2  # „Kokosmilch“ is not milk


def test_no_hint_without_feature_or_when_empty(web):
    with SessionLocal() as db:
        db.add(StockItem(space_id=space().id, name="Reis", amount=5, unit="kg", group="grains"))
        db.add(StockItem(space_id=space().id, name="Mehl", amount=0, unit="kg", group="grains"))
        db.commit()
    assert "Schon im Vorrat" not in web.post("/shopping/add", {"name": "Reis"}, htmx=True).text
    enable(web)
    assert "Schon im Vorrat" in web.post("/shopping/add", {"name": "Reis"}, htmx=True).text
    web.post("/shopping/add", {"name": "Mehl"}, htmx=True)  # stock 0 kg → no hint
    assert web.get("/shopping").text.count('class="stock-hint"') == 1


@pytest.mark.parametrize(
    "name, group",
    [("Mineralwasser", "drinks"), ("Haferflocken", "grains"), ("Kichererbsen", "vegetables"), ("Trockenobst", "fruit"),
     ("H-Milch", "dairy"), ("Thunfisch", "protein"), ("Rapsöl", "fats"), ("Zucker", "other")],
)  # fmt: skip
def test_food_group_guess(web, name, group):
    with SessionLocal() as db:
        assert pantry.guess_group(db, name) == group


def test_pantry_page_in_all_languages(pantry_web):
    pantry_web.post("/pantry/add", {"name": "5 kg Reis", "target": "10"})
    for code in ("en", "fr", "es"):
        pantry_web.client.cookies.set("mp_lang", code)
        page = pantry_web.get("/pantry").text
        assert "Notvorrat" not in page.split('id="i18n"')[0]  # (the JSON block holds German keys)
