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
        {"name": "Rote Linsen", "unit": "Dose", "target": "4,5", "group": "vegetables", "unit_weight": "400"},
        htmx=True,
    )  # fmt: skip
    assert response.status_code == 200
    web.post(f"/pantry/{lentils.id}/store", {"amount": "3", "best_before": "2027-05-01"}, htmx=True)
    edited = stock()["Rote Linsen"]
    assert (edited.amount, edited.unit, edited.target, edited.unit_weight, edited.best_before) == (
        3, "Dose", 4.5, 400, date(2027, 5, 1)
    )
    assert web.post(f"/pantry/{lentils.id}/edit", {"name": "X", "target": "viel"}, htmx=True).status_code == 400
    assert web.post(f"/pantry/{lentils.id}/store", {"amount": "viel"}, htmx=True).status_code == 400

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
    web.post("/pantry/add", {"name": "1 Glas Honig", "best_before": (today() - timedelta(days=1)).isoformat()})
    web.post("/pantry/add", {"name": "2 Dose Mais", "best_before": (today() + timedelta(days=5)).isoformat()})
    web.post("/pantry/add", {"name": "1 kg Reis", "best_before": (today() + timedelta(days=200)).isoformat()})
    web.post("/pantry/add", {"name": "1 l Wasser"})  # no date
    with SessionLocal() as db:
        view = pantry.overview(db, db.get(Space, space().id), today())
        assert [b.item.name for b in view.expired] == ["Honig"]
        assert [b.item.name for b in view.expiring] == ["Mais"]
        assert [b.item.name for b in view.upcoming] == ["Mais", "Reis"]  # next to expire first
    page = web.get("/pantry").text
    assert "Als Nächstes ablaufend" in page
    page = page[page.index("pantry-upcoming"):page.index("pantry-alerts")]
    assert page.index("Honig") < page.index("Mais") < page.index("Reis")
    assert "in 5 Tagen" in page and "abgelaufen" in page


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


# --- Batches, storage locations, best-before dates -----------------------------------------------


def location_ids() -> dict[str, int]:
    from app.models import StorageLocation

    with SessionLocal() as db:
        return {loc.name: loc.id for loc in db.scalars(select(StorageLocation))}


def batches(name: str) -> list[tuple[float, date | None, str | None]]:
    with SessionLocal() as db:
        item = db.scalars(select(StockItem).where(StockItem.name == name)).one()
        return [
            (b.amount, b.best_before, b.location.name if b.location else None)
            for b in pantry.batches_of(db, item)
        ]  # fmt: skip


def test_storage_locations_manage(pantry_web):
    web = pantry_web
    for name in ("Keller", "Erdgeschoss", "keller"):
        web.post("/pantry/locations", {"name": name}, htmx=True)
    assert list(location_ids()) == ["Keller", "Erdgeschoss"]  # duplicates ignoring case refused
    ids = location_ids()
    assert web.post("/pantry/locations", {"name": "KELLER"}, htmx=True).status_code == 400
    web.post(f"/pantry/locations/{ids['Erdgeschoss']}/move", {"direction": "up"}, htmx=True)
    with SessionLocal() as db:
        assert [loc.name for loc in pantry.locations_of(db, space().id)] == ["Erdgeschoss", "Keller"]
    web.post(f"/pantry/locations/{ids['Keller']}/rename", {"name": "Vorratskeller"}, htmx=True)
    assert "Vorratskeller" in location_ids()

    web.post("/pantry/add", {"name": "5 kg Reis", "location_id": str(ids["Keller"])}, htmx=True)
    web.post(f"/pantry/locations/{ids['Keller']}/delete", htmx=True)
    assert "Vorratskeller" not in location_ids()
    assert batches("Reis") == [(5, None, None)]  # stock stays, without a place
    web.post("/undo")
    assert batches("Reis") == [(5, None, "Vorratskeller")]


def test_batches_with_own_dates_and_places_fifo(pantry_web):
    web = pantry_web
    web.post("/pantry/locations", {"name": "Keller"})
    web.post("/pantry/locations", {"name": "Küche"})
    ids = location_ids()
    early, late = today() + timedelta(days=20), today() + timedelta(days=300)
    web.post("/pantry/add", {"name": "4 Dose Tomaten", "best_before": late.isoformat(), "location_id": str(ids["Keller"])})
    web.post("/pantry/add", {"name": "2 Dose Tomaten", "best_before": early.isoformat(), "location_id": str(ids["Küche"])})
    web.post("/pantry/add", {"name": "1 Dose Tomaten", "best_before": late.isoformat(), "location_id": str(ids["Keller"])})
    assert batches("Tomaten") == [(2, early, "Küche"), (5, late, "Keller")]  # same place + date merged
    tomatoes = stock()["Tomaten"]
    assert (tomatoes.amount, tomatoes.best_before) == (7, early)

    web.post(f"/pantry/{tomatoes.id}/take", {"amount": "3"}, htmx=True)  # first what expires first
    assert batches("Tomaten") == [(4, late, "Keller")]
    assert stock()["Tomaten"].best_before == late
    web.post("/undo")
    assert batches("Tomaten") == [(2, early, "Küche"), (5, late, "Keller")]

    # − at a filtered location only takes from there
    web.client.headers["HX-Current-URL"] = f"http://testserver{web.base}/pantry?location={ids['Keller']}"
    web.post(f"/pantry/{tomatoes.id}/adjust", {"direction": "down"}, htmx=True)
    del web.client.headers["HX-Current-URL"]
    assert batches("Tomaten") == [(2, early, "Küche"), (4, late, "Keller")]

    with SessionLocal() as db:
        from app.models import StockBatch

        batch_id = db.scalars(select(StockBatch).where(StockBatch.amount == 2)).one().id
    web.post(f"/pantry/batches/{batch_id}/edit", {"amount": "2", "best_before": "", "location_id": str(ids["Keller"])}, htmx=True)
    assert batches("Tomaten") == [(4, late, "Keller"), (2, None, "Keller")]
    web.post(f"/pantry/batches/{batch_id}/delete", htmx=True)
    assert stock()["Tomaten"].amount == 4

    page = web.get(f"/pantry?location={ids['Küche']}").text
    assert "An diesem Lagerplatz liegt nichts." in page
    page = web.get(f"/pantry?location={ids['Keller']}").text
    assert "Tomaten" in page and "gesamt 4 Dose" in page


def test_batches_of_other_households_are_off_limits(pantry_web):
    from app.models import StockBatch, StorageLocation

    with SessionLocal() as db:
        other = Space(token="other-token-0123456789abcdefghij", name="Andere", features="pantry")
        db.add(other)
        db.flush()
        item = StockItem(space_id=other.id, name="Fremd", amount=1, unit="", group="other")
        location = StorageLocation(space_id=other.id, name="Fremdkeller", position=0)
        db.add_all([item, location])
        db.flush()
        batch = StockBatch(space_id=other.id, item_id=item.id, amount=1)
        db.add(batch)
        db.commit()
        batch_id, location_id = batch.id, location.id
    web = pantry_web
    assert web.post(f"/pantry/batches/{batch_id}/delete").status_code == 404
    assert web.post(f"/pantry/locations/{location_id}/delete").status_code == 404
    response = web.post("/pantry/add", {"name": "Reis", "location_id": str(location_id)}, htmx=True)
    assert response.status_code == 400 and "Reis" not in stock()


def test_old_stock_gets_a_batch(web):
    from app.main import app  # noqa: F401

    with SessionLocal() as db:
        db.add(StockItem(space_id=space().id, name="Mehl", amount=2, unit="kg", group="grains", best_before=date(2027, 1, 1)))
        db.add(StockItem(space_id=space().id, name="Zucker", amount=0, unit="kg", group="other"))
        db.commit()
        assert pantry.migrate_batches(db) == 1
        assert pantry.migrate_batches(db) == 0
    assert batches("Mehl") == [(2, date(2027, 1, 1), None)]


# --- Barcodes ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, ean",
    [("4006381333931", "4006381333931"), ("4006 3813 33931", "4006381333931"), ("4006381333932", None),
     ("96385074", "96385074"), ("036000291452", "0036000291452"), ("123", None), ("abc", None)],
)  # fmt: skip
def test_normalize_ean(raw, ean):
    assert pantry.normalize_ean(raw) == ean


def test_open_food_facts_lookup():
    import httpx

    from app.services import product_lookup

    seen = []

    def handler(request):
        seen.append(request.url)
        if "4006381333931" in str(request.url):
            return httpx.Response(200, json={"status": 1, "product": {
                "product_name_de": "Kichererbsen", "brands": "Gut & Günstig,Edeka", "quantity": "6 x 400 g",
                "categories": "Hülsenfrüchte"}})  # fmt: skip
        return httpx.Response(200, json={"status": 0})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    product_lookup.clear_cache()
    product = product_lookup.lookup("4006381333931", client=client)
    assert (product.name, product.brand, product.unit_weight) == ("Kichererbsen", "Gut & Günstig", 400)
    assert product_lookup.lookup("4006381333931", client=client) is product  # cached
    assert product_lookup.lookup("96385074", client=client) is None
    assert len(seen) == 2


@pytest.mark.parametrize(
    "text, grams", [("400 g", 400), ("6 x 0,5 l", 500), ("1 kg", 1000), ("250ml", 250), ("3 Stück", None), ("", None)]
)
def test_parse_quantity(text, grams):
    from app.services import product_lookup

    assert product_lookup.parse_quantity(text) == grams


def test_scan_known_unknown_and_invalid_codes(pantry_web, monkeypatch):
    from app.services import product_lookup

    web = pantry_web
    monkeypatch.setattr(
        product_lookup, "lookup",
        lambda ean, client=None: product_lookup.Product(ean, "Kichererbsen", "Edeka", "400 g", 400, "Hülsenfrüchte")
        if ean == "4006381333931" else None,
    )  # fmt: skip
    page = web.get("/pantry/scan?code=4006381333931").text
    assert 'value="Kichererbsen"' in page and "Open Food Facts" in page
    assert 'value="400"' in page  # content per piece

    web.post("/pantry/add", {"name": "Kichererbsen", "amount": "2", "unit": "Dose", "unit_weight": "400",
                             "ean": "4006381333931", "group": "vegetables"}, htmx=True)  # fmt: skip
    chickpeas = stock()["Kichererbsen"]
    assert (chickpeas.amount, chickpeas.unit, chickpeas.ean) == (2, "Dose", "4006381333931")

    page = web.get("/pantry/scan?code=4006381333931").text  # now known: store / take
    assert f"/pantry/{chickpeas.id}/store" in page and f"/pantry/{chickpeas.id}/take" in page
    web.post("/pantry/add", {"name": "anders", "amount": "1", "ean": "4006381333931"}, htmx=True)
    assert stock()["Kichererbsen"].amount == 3 and "anders" not in stock()  # same EAN → same product

    assert "ist unbekannt" in web.get("/pantry/scan?code=96385074").text
    assert "keine gültige EAN" in web.get("/pantry/scan?code=12345").text
    assert web.post("/pantry/add", {"name": "X", "ean": "12345"}, htmx=True).status_code == 400

    web.post("/pantry/add", {"name": "Mais", "amount": "1", "ean": "96385074"}, htmx=True)
    corn = stock()["Mais"]
    response = web.post(f"/pantry/{corn.id}/edit", {"name": "Mais", "ean": "4006381333931"}, htmx=True)
    assert response.status_code == 400 and "gehört schon" in response.text


def test_pantry_page_shows_scanner_and_locations(pantry_web):
    page = pantry_web.get("/pantry").text
    assert "data-scan-start" in page and "data-zxing-src=" in page
    # htmx runs no <script> tags in boosted pages (allowScriptTags: false): app.js loads ZXing itself
    assert '<script src="/static/zxing.min.js' not in page
    assert "data-scan-photo-input" in page and 'capture="environment"' in page  # photo fallback (works without HTTPS)
    assert 'data-text-camera-error="Die Kamera ließ sich nicht starten (%(error)s)' in page
    assert 'id="locations"' in page


# --- Taking out puts the product on the shopping list ---------------------------------------------


def shopping_items() -> list[tuple[str, float | None, str, int | None]]:
    with SessionLocal() as db:
        return [(i.name, i.amount, i.unit, i.shop_id) for i in db.scalars(select(ShoppingItem).order_by(ShoppingItem.id))]


def test_taking_out_puts_the_product_on_the_shopping_list(pantry_web):
    web = pantry_web
    web.post("/pantry/add", {"name": "3 Glas Honig"})
    honey = stock()["Honig"]
    response = web.post(f"/pantry/{honey.id}/adjust", {"direction": "down"}, htmx=True)
    assert "steht jetzt auf der Einkaufsliste" in response.text
    response = web.post(f"/pantry/{honey.id}/take", {"amount": "1"}, htmx=True)
    assert stock()["Honig"].amount == 1
    assert [(n, a, u) for n, a, u, _ in shopping_items()] == [("Honig", 2, "Glas")]  # merged
    web.post("/undo")  # undo takes back both: stock and shopping list
    assert stock()["Honig"].amount == 2
    assert [(n, a, u) for n, a, u, _ in shopping_items()] == [("Honig", 1, "Glas")]
    web.post(f"/pantry/{honey.id}/take", {"amount": "5"}, htmx=True)  # only 2 left
    assert stock()["Honig"].amount == 0
    assert [(n, a) for n, a, _, _ in shopping_items()] == [("Honig", 3)]
    response = web.post(f"/pantry/{honey.id}/take", {"amount": "1"}, htmx=True)  # nothing left → nothing added
    assert [(n, a) for n, a, _, _ in shopping_items()] == [("Honig", 3)]
    assert "steht jetzt" not in response.text
    web.post(f"/pantry/{honey.id}/adjust", {"direction": "up"}, htmx=True)  # + never touches the list
    assert [(n, a) for n, a, _, _ in shopping_items()] == [("Honig", 3)]


def test_restock_goes_to_the_products_own_list(pantry_web):
    from app.models import Shop

    web = pantry_web
    web.post("/shops", {"kind": "lidl"})
    web.post("/shops", {"kind": "dm"})
    with SessionLocal() as db:
        shops = {s.kind: s.id for s in db.scalars(select(Shop))}
    first = min(shops.values())
    web.post("/pantry/add", {"name": "4 Dose Mais"})
    corn = stock()["Mais"]
    web.post(f"/pantry/{corn.id}/take", {"amount": "1"}, htmx=True)
    assert shopping_items()[-1][3] == first  # no own list yet → first list

    page = web.get("/pantry").text
    assert 'name="shop_id"' in page  # choice offered with several lists
    web.post(f"/pantry/{corn.id}/edit", {"name": "Mais", "unit": "Dose", "shop_id": str(shops["lidl"])}, htmx=True)
    assert stock()["Mais"].shop_id == shops["lidl"]
    web.post(f"/pantry/{corn.id}/take", {"amount": "1"}, htmx=True)
    assert shopping_items()[-1][3] == shops["lidl"]

    web.post(f"/pantry/{corn.id}/shop", {"shop_id": str(shops["dm"])}, htmx=True)  # chosen explicitly → remembered
    assert stock()["Mais"].shop_id == shops["dm"]
    web.post(f"/shops/{shops['dm']}/delete")
    assert stock()["Mais"].shop_id is None  # list gone → first list again
    assert web.post(f"/pantry/{corn.id}/edit", {"name": "Mais", "shop_id": "99999"}, htmx=True).status_code == 400


def test_pantry_search_field(pantry_web):
    pantry_web.post("/pantry/add", {"name": "Kichererbsen", "amount": "1", "ean": "4006381333931"}, htmx=True)
    page = pantry_web.get("/pantry").text
    assert "data-pantry-search" in page
    assert 'data-search="Kichererbsen 4006381333931"' in page  # name and EAN are searchable


def test_search_sits_right_above_the_stock_list(pantry_web):
    pantry_web.post("/pantry/add", {"name": "Kichererbsen"}, htmx=True)
    page = pantry_web.get("/pantry").text
    body = page[page.index('<div id="pantry"'):]
    search = body.index('id="pantry-search"')
    assert 'hx-preserve="true"' in body[search - 200 : search + 300]  # survives HTMX swaps of #pantry
    assert body.index('data-section="supply"') < search < body.index('class="pantry-group"')


def test_pantry_sections_collapse_and_stay_collapsed(pantry_web):
    pantry_web.post("/pantry/add", {"name": "Reis", "target": "5"}, htmx=True)  # below target → hints
    pantry_web.post("/pantry/add", {"name": "Milch", "best_before": "2020-01-01"}, htmx=True)  # expired
    page = pantry_web.get("/pantry").text
    for key in ("upcoming", "alerts", "supply"):
        assert f'data-section="{key}" open>' in page
    assert f'data-sections-cookie="mp_pantry_closed_{space().id}"' in page
    pantry_web.client.cookies.set(f"mp_pantry_closed_{space().id}", "alerts.supply")
    page = pantry_web.get("/pantry").text
    assert 'data-section="upcoming" open>' in page
    assert 'data-section="alerts">' in page and 'data-section="supply">' in page
    swapped = pantry_web.post("/pantry/add", {"name": "Nudeln"}, htmx=True).text  # also after an HTMX swap
    assert 'data-section="supply">' in swapped
