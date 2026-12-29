from sqlalchemy import select

from app.db import SessionLocal
from app.models import CatalogItem, ShoppingItem
from tests.test_plan import make_recipe
from tests.test_shopping_categories import item_names


def items():
    with SessionLocal() as db:
        return [(i.name, i.amount, i.unit, i.checked, i.category) for i in db.scalars(select(ShoppingItem).order_by(ShoppingItem.id))]


def first_id():
    with SessionLocal() as db:
        return db.scalars(select(ShoppingItem.id).order_by(ShoppingItem.id)).first()


def test_catalog_is_seeded(web):
    with SessionLocal() as db:
        names = set(db.scalars(select(CatalogItem.name)))
    assert {"Milch", "Zahnpasta", "Spülmittel", "Toilettenpapier"} <= names


def test_add_parses_amount_and_guesses_category(web):
    web.post("/shopping/add", {"name": "2 l Milch"})
    assert items() == [("Milch", 2.0, "l", False, "Milch, Käse & Eier")]


def test_add_free_text_item(web):
    web.post("/shopping/add", {"name": "Tintenpatronen"})
    assert items() == [("Tintenpatronen", None, "", False, "Sonstiges")]


def test_category_is_guessed_from_partial_catalog_match(web):
    web.post("/shopping/add", {"name": "Geburtstagskerzen"})
    assert items()[0][4] == "Haushalt & Reinigung"


def test_same_item_is_merged(web):
    web.post("/shopping/add", {"name": "500 g Mehl"})
    web.post("/shopping/add", {"name": "250 g Mehl"})
    assert items() == [("Mehl", 750.0, "g", False, "Vorrat & Konserven")]
    web.post("/undo")
    assert items() == [("Mehl", 500.0, "g", False, "Vorrat & Konserven")]


def test_different_unit_is_not_merged(web):
    web.post("/shopping/add", {"name": "1 kg Mehl"})
    web.post("/shopping/add", {"name": "2 Packungen Mehl"})
    assert len(items()) == 2


def test_check_off_removes_from_open_list_and_undo(web):
    web.post("/shopping/add", {"name": "Milch"})
    web.post("/shopping/add", {"name": "Brot"})
    item_id = first_id()
    response = web.post(f"/shopping/{item_id}/toggle", htmx=True)
    assert response.status_code == 200
    page = response.text
    open_part, done_part = page.split("<h2>Gekauft</h2>", 1)
    # check item names specifically: the (empty) category „Milch, Käse & Eier“ also contains „Milch“
    assert item_names(open_part) == ["Brot"]
    assert item_names(done_part) == ["Milch"]

    web.post("/undo")
    assert items()[0][3] is False


def test_clear_checked_and_undo(web):
    web.post("/shopping/add", {"name": "Milch"})
    web.post(f"/shopping/{first_id()}/toggle")
    web.post("/shopping/clear-checked")
    assert items() == []
    web.post("/undo")
    assert len(items()) == 1 and items()[0][3] is True


def test_recipe_ingredients_to_list_with_selection(web):
    recipe_id = make_recipe(web, "Pfannkuchen", "250 g Mehl\n3 Eier\n500 ml Milch")
    page = web.get(f"/recipes/{recipe_id}").text
    assert "Auswahl auf die Einkaufsliste" in page
    with SessionLocal() as db:
        from app.models import RecipeIngredient

        ids = {i.name: i.id for i in db.scalars(select(RecipeIngredient))}
    web.client.post(
        f"{web.base}/recipes/{recipe_id}/shop",
        data={"ingredient_ids": [ids["Mehl"], ids["Eier"]]},
        headers={"X-CSRF-Token": web.client.cookies.get("mp_csrf")},
        follow_redirects=False,
    )
    assert sorted(i[0] for i in items()) == ["Eier", "Mehl"]


def test_suggest_and_catalog_search(web):
    suggestions = web.get("/shopping/suggest?name=zahn").text
    assert "Zahnpasta" in suggestions and "Zahnbürste" in suggestions
    assert "Zahnpasta" in web.get("/shopping/catalog?q=zahnpasta").text


def test_suggest_escapes_like_wildcards(web):
    assert "Zahnpasta" not in web.get("/shopping/suggest?name=%25").text


def test_catalog_page_marks_items_on_list(web):
    web.post("/shopping/add", {"name": "Milch"})
    assert "✓ Milch" in web.get("/shopping/catalog").text


def test_edit_item_amount_unit_and_name(web):
    web.post("/shopping/add", {"name": "2 l Milch"})
    item_id = first_id()
    page = web.get("/shopping").text
    assert 'data-edit-item' in page and f'hx-post="{web.base}/shopping/{item_id}/edit"' in page
    assert 'name="text" value="2 l Milch"' in page  # prefilled like typed

    response = web.post(f"/shopping/{item_id}/edit", {"text": "3 l Milch"}, htmx=True)
    assert response.status_code == 200 and "„Milch“ geändert" in response.text
    assert items() == [("Milch", 3.0, "l", False, "Milch, Käse & Eier")]

    web.post(f"/shopping/{item_id}/edit", {"text": "1 Packung Zahnpasta"}, htmx=True)  # another product: new category
    name, amount, unit, _checked, category = items()[0]
    assert (name, amount, unit) == ("Zahnpasta", 1.0, "Packung") and category != "Milch, Käse & Eier"

    web.post(f"/shopping/{item_id}/edit", {"text": "Brot"}, htmx=True)  # amount can be removed
    assert items()[0][:3] == ("Brot", None, "")

    web.post("/undo")  # every edit can be undone
    assert items()[0][:3] == ("Zahnpasta", 1.0, "Packung")


def test_edit_keeps_a_corrected_category_and_refuses_empty_names(web):
    web.post("/shopping/add", {"name": "Milch"})
    item_id = first_id()
    web.post(f"/shopping/{item_id}/move", {"category": "Getränke"}, htmx=True)  # household correction
    web.post(f"/shopping/{item_id}/edit", {"text": "2 l milch"}, htmx=True)  # same product (case): category stays
    assert items()[0][1:] == (2.0, "l", False, "Getränke")
    response = web.post(f"/shopping/{item_id}/edit", {"text": "2"}, htmx=True)  # only an amount
    assert "Bitte einen Artikel eingeben." in response.text
    assert items()[0][:3] == ("milch", 2.0, "l")  # unchanged


def test_items_of_other_households_cannot_be_edited(web):
    from app.models import Space

    with SessionLocal() as db:
        other = Space(name="Nachbarn", token="neighbour-token-0123456789abcd")
        db.add(other)
        db.flush()
        item = ShoppingItem(space_id=other.id, shop_id=None, name="Kaviar", category="Sonstiges", position=0)
        db.add(item)
        db.commit()
        foreign_id = item.id
    assert web.post(f"/shopping/{foreign_id}/edit", {"text": "Brot"}, htmx=True).status_code == 404
    with SessionLocal() as db:
        assert db.get(ShoppingItem, foreign_id).name == "Kaviar"
