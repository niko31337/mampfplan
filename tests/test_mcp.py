"""MCP server for AI assistants (feature flag „mcp“ per household)."""

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import today
from app.db import SessionLocal
from app.main import app
from app.models import PlanEntry, Recipe, ShoppingItem, Space, StockItem
from app.services import recipes as recipe_service
from app.services.history import record
from tests.conftest import BASE, TOKEN


def enable(web, *flags: str):
    with SessionLocal() as db:
        space_id = db.scalars(select(Space).where(Space.token == TOKEN)).one().id
    assert web.post(f"/households/{space_id}/features", {"features": list(flags)}).status_code == 303


class Claude:
    """An MCP client without cookies or CSRF token – like the AI service calling the server."""

    def __init__(self):
        self.client = TestClient(app)
        self.next_id = 0

    def raw(self, payload, **headers):
        return self.client.post(f"{BASE}/mcp", content=json.dumps(payload), headers={
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream", **headers,
        })  # fmt: skip

    def rpc(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        response = self.raw({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["id"] == self.next_id
        return body

    def call(self, tool: str, **arguments) -> dict:
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments})["result"]
        assert result["isError"] is False, result["content"][0]["text"]
        assert json.loads(result["content"][0]["text"]) == json.loads(json.dumps(result["structuredContent"]))
        return result["structuredContent"]

    def fails(self, tool: str, **arguments) -> str:
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments})["result"]
        assert result["isError"] is True
        return result["content"][0]["text"]


@pytest.fixture
def claude(web):
    enable(web, "mcp", "pantry")
    return Claude()


def shopping() -> list[tuple[str, float | None, str, bool]]:
    with SessionLocal() as db:
        return [(i.name, i.amount, i.unit, i.checked) for i in db.scalars(select(ShoppingItem).order_by(ShoppingItem.id))]


def make_recipe(title: str, ingredients: list[tuple[float | None, str, str]]) -> int:
    with SessionLocal() as db:
        space = db.scalars(select(Space).where(Space.token == TOKEN)).one()
        with record(db, space.id, "Anna", "test") as act:
            recipe = recipe_service.create_recipe(act, db, space.id, "Anna", title, None, "", ingredients)
        return recipe.id


# --- Protocol ------------------------------------------------------------------------------------


def test_only_with_the_feature_flag(web):
    claude = Claude()
    assert claude.raw({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).status_code == 404
    enable(web, "mcp")
    assert claude.rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["serverInfo"]["name"] == "mampfplan"
    other = TestClient(app).post("/s/wrong-token-0123456789abcdefghij/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert other.status_code == 404


def test_handshake_and_tool_list(claude, web):
    init = claude.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})["result"]
    assert init["protocolVersion"] == "2025-06-18"
    assert "tools" in init["capabilities"]
    assert today().isoformat() in init["instructions"]
    assert claude.rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-06-18"

    note = claude.raw({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert note.status_code == 202 and note.content == b""
    assert claude.rpc("ping")["result"] == {}

    names = {t["name"] for t in claude.rpc("tools/list")["result"]["tools"]}
    assert {"add_to_shopping_list", "get_meal_plan", "add_to_meal_plan", "take_from_pantry"} <= names
    enable(web, "mcp")  # without the pantry: no pantry tools
    names = {t["name"] for t in claude.rpc("tools/list")["result"]["tools"]}
    assert "take_from_pantry" not in names and "add_to_shopping_list" in names
    assert claude.rpc("tools/call", {"name": "take_from_pantry", "arguments": {"product": "Honig"}})["error"]["code"] == -32602


def test_protocol_errors(claude):
    assert claude.rpc("does/not/exist")["error"]["code"] == -32601
    bad = claude.client.post(f"{BASE}/mcp", content=b"{nope", headers={"Content-Type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700
    assert claude.raw({"id": 1, "method": "ping"}).json()["error"]["code"] == -32600
    assert claude.client.get(f"{BASE}/mcp").status_code == 405
    batch = claude.raw([{"jsonrpc": "2.0", "id": 7, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"}])
    assert batch.json() == [{"jsonrpc": "2.0", "id": 7, "result": {}}]


def test_any_origin_and_trailing_slash_work(claude):
    """claude.ai may send its own Origin; the secret link is the key, not the origin."""
    response = claude.raw({"jsonrpc": "2.0", "id": 1, "method": "ping"}, Origin="https://claude.ai")
    assert response.status_code == 200 and response.json()["result"] == {}
    slash = claude.client.post(f"{BASE}/mcp/", json={"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert slash.status_code == 200 and slash.json()["id"] == 2


def test_browser_visit_explains_the_endpoint(claude):
    page = claude.client.get(f"{BASE}/mcp")
    assert page.status_code == 405 and "MCP server is active" in page.text


# --- Shopping list -------------------------------------------------------------------------------


def test_shopping_list_tools(claude, web):
    added = claude.call("add_to_shopping_list", items=["250 g Butter", "2 l Milch", "Brot"])["added"]
    assert [a["name"] for a in added] == ["Butter", "Milch", "Brot"]
    claude.call("add_to_shopping_list", items=["250 g Butter"])
    assert shopping() == [("Butter", 500, "g", False), ("Milch", 2, "l", False), ("Brot", None, "", False)]
    with SessionLocal() as db:
        assert {i.added_by for i in db.scalars(select(ShoppingItem))} == {"Claude"}

    lists = claude.call("get_shopping_list")["lists"]
    assert [i["name"] for i in lists[0]["items"]] == ["Butter", "Milch", "Brot"]

    claude.call("update_shopping_items", items=["butter"], action="check")
    assert shopping()[0][3] is True
    assert [i["name"] for i in claude.call("get_shopping_list")["lists"][0]["items"]] == ["Milch", "Brot"]
    claude.call("update_shopping_items", items=["Brot"], action="remove")
    assert [n for n, *_ in shopping()] == ["Butter", "Milch"]
    assert "No item" in claude.fails("update_shopping_items", items=["Kaviar"])

    # the history shows Claude, and the app can undo it
    assert "Claude" in web.get("/history").text
    web.post("/undo")
    assert [n for n, *_ in shopping()] == ["Butter", "Milch", "Brot"]


def test_shopping_list_with_several_stores(claude, web):
    web.post("/shops", {"kind": "lidl"})
    web.post("/shops", {"kind": "dm"})
    added = claude.call("add_to_shopping_list", items=["Zahnpasta"], shop="dm")["added"]
    assert added[0]["shop"] == "dm"
    again = claude.call("add_to_shopping_list", items=["Zahnpasta"])["added"]  # goes where it was bought last
    assert again[0]["shop"] == "dm"
    assert "ambiguous" not in claude.fails("add_to_shopping_list", items=["X"], shop="Aldi")
    lists = claude.call("get_shopping_list", shop="dm")["lists"]
    assert len(lists) == 1 and lists[0]["items"][0]["name"] == "Zahnpasta"


# --- Recipes and meal plan -----------------------------------------------------------------------


def test_planning_a_week(claude):
    pasta = make_recipe("Spaghetti Bolognese", [(500, "g", "Spaghetti"), (400, "g", "Hackfleisch")])
    curry = make_recipe("Linsencurry", [(250, "g", "rote Linsen")])
    found = claude.call("search_recipes", query="linsen")["recipes"]
    assert [r["id"] for r in found] == [curry]
    assert claude.call("get_recipe", recipe_id=pasta)["ingredients"] == ["500 g Spaghetti", "400 g Hackfleisch"]

    monday = today() + timedelta(days=7 - today().weekday())
    planned = claude.call("add_to_meal_plan", entries=[
        {"date": monday.isoformat(), "recipe_id": pasta},
        {"date": (monday + timedelta(days=1)).isoformat(), "recipe_id": curry},
        {"date": (monday + timedelta(days=2)).isoformat(), "note": "Pizza bestellen"},
    ])["planned"]  # fmt: skip
    assert [p["title"] for p in planned] == ["Spaghetti Bolognese", "Linsencurry", "Pizza bestellen"]

    plan = claude.call("get_meal_plan", start_date=monday.isoformat(), days=7)
    assert plan["days"][0]["weekday"] == "Monday"
    assert [e["title"] for e in plan["days"][0]["entries"]] == ["Spaghetti Bolognese"]

    result = claude.call("meal_plan_to_shopping_list", start_date=monday.isoformat())
    assert result["ingredients_added"] == 3
    assert [(n, a, u) for n, a, u, _ in shopping()] == [("Spaghetti", 500, "g"), ("Hackfleisch", 400, "g"), ("rote Linsen", 250, "g")]

    claude.call("remove_from_meal_plan", entry_ids=[planned[2]["entry_id"]])
    with SessionLocal() as db:
        assert db.scalars(select(PlanEntry)).all().__len__() == 2
    assert "not found" in claude.fails("add_to_meal_plan", entries=[{"date": monday.isoformat(), "recipe_id": 9999}])
    assert "date" in claude.fails("add_to_meal_plan", entries=[{"date": "nächsten Montag", "note": "x"}])
    assert "unknown entry_id" in claude.fails("remove_from_meal_plan", entry_ids=[424242])


# --- Pantry --------------------------------------------------------------------------------------


def test_pantry_take_store_and_restock(claude, web):
    web.post("/pantry/locations", {"name": "Keller"})
    web.post("/pantry/locations", {"name": "Küche"})
    stored = claude.call("add_to_pantry", product="3 Glas Honig", location="keller", best_before="2027-06-01")
    assert stored == {
        "product": "Honig", "stored": "3 Glas", "now_in_stock": "3 Glas", "new_product": True,
        "location": "Keller", "best_before": "2027-06-01",
    }  # fmt: skip
    claude.call("add_to_pantry", product="Honig", amount=1, location="Küche")

    # „Ich habe Honig aus dem Kellerlager entnommen“
    taken = claude.call("take_from_pantry", product="honig", location="Kellerlager")
    assert taken == {"product": "Honig", "taken": "1 Glas", "left_in_stock": "3 Glas", "added_to_shopping_list": "Einkaufsliste"}
    assert shopping() == [("Honig", 1, "Glas", False)]
    claude.call("take_from_pantry", product="Honig", amount=1, add_to_shopping_list=False)
    assert shopping() == [("Honig", 1, "Glas", False)]

    pantry = claude.call("get_pantry", location="Keller")
    assert [(p["name"], [b["amount"] for b in p["batches"]]) for p in pantry["products"]] == [("Honig", [1])]
    assert pantry["locations"] == ["Keller", "Küche"]

    assert claude.call("take_from_pantry", product="Honig", location="Küche", amount=5)["taken"] == "1 Glas"  # only 1 there
    assert "not in stock at Küche" in claude.fails("take_from_pantry", product="Honig", location="Küche")
    assert "No product" in claude.fails("take_from_pantry", product="Kaviar")
    assert "No storage location" in claude.fails("take_from_pantry", product="Honig", location="Garage")
    with SessionLocal() as db:
        assert db.scalars(select(StockItem)).one().amount == 1


def test_pantry_product_matching(claude):
    claude.call("add_to_pantry", product="2 Dose Kidneybohnen")
    claude.call("add_to_pantry", product="1 Dose weiße Bohnen")
    assert "ambiguous" in claude.fails("take_from_pantry", product="Bohnen")
    claude.call("add_to_pantry", product="1 kg Karotten")
    assert claude.call("take_from_pantry", product="Karotte")["product"] == "Karotten"  # same stem
    assert claude.call("take_from_pantry", product="Kidneybohnen")["taken"] == "1 Dose"
    claude.call("add_to_pantry", product="Kidneybohnen", amount=3)  # same product, same unit
    with SessionLocal() as db:
        assert [i.name for i in db.scalars(select(StockItem))] == ["Kidneybohnen", "weiße Bohnen", "Karotten"]
        assert db.scalars(select(StockItem).where(StockItem.name == "Kidneybohnen")).one().amount == 4


def test_more_page_shows_connector_address(web):
    assert "/mcp" not in web.get("/more").text
    enable(web, "mcp")
    page = web.get("/more").text
    assert f"/s/{TOKEN}/mcp</div>" in page and "Benutzerdefinierten Konnektor" in page


def test_oversized_requests_are_refused_without_buffering(claude):
    from app.routers.mcp import MAX_BODY

    big = b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "pad": "' + b"x" * MAX_BODY + b'"}'
    response = claude.client.post(f"{BASE}/mcp", content=big, headers={"Content-Type": "application/json"})
    assert response.status_code == 413

    def chunks():  # no Content-Length (chunked upload): the limit applies while reading
        yield b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "pad": "'
        for _ in range(MAX_BODY // 65536 + 2):
            yield b"x" * 65536
        yield b'"}'

    response = claude.client.post(f"{BASE}/mcp", content=chunks(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413
    assert claude.rpc("ping")["result"] == {}  # normal requests still work


# --- Creating recipes ----------------------------------------------------------------------------


def test_create_recipe_then_plan_it(claude, web):
    created = claude.call(
        "create_recipe",
        title="Omas Linsensuppe",
        servings=4,
        ingredients=["250 g Linsen", "2 Karotten", "1 EL Essig", "Salz"],
        steps=["Linsen waschen.", "Mit Karotten 30 Minuten kochen.", "Mit Essig und Salz abschmecken."],
        source_url="https://oma.example/linsen",
    )
    assert created["title"] == "Omas Linsensuppe" and created["servings"] == 4
    assert created["ingredients"] == ["250 g Linsen", "2 Karotten", "1 EL Essig", "Salz"]
    assert created["steps"].startswith("1. Linsen waschen.") and "3. Mit Essig" in created["steps"]
    assert "https://oma.example/linsen" in created["steps"].splitlines()[-1]  # source stays the last line
    assert "note" not in created

    found = claude.call("search_recipes", query="linsen")["recipes"]
    assert [r["id"] for r in found] == [created["id"]]
    monday = today() + timedelta(days=7 - today().weekday())
    claude.call("add_to_meal_plan", entries=[{"date": monday.isoformat(), "recipe_id": created["id"]}])
    assert "Omas Linsensuppe" in web.get(f"/recipes/{created['id']}").text
    assert "Claude" in web.get("/history").text

    again = claude.call("create_recipe", title="omas linsensuppe", ingredients="1 kg Linsen\nWasser")  # text works too
    assert again["note"].endswith(f"(id {created['id']})") and again["servings"] is None


def test_create_recipe_validates_its_input(claude):
    assert "title is required" in claude.fails("create_recipe", title=" ", ingredients=["Mehl"])
    assert "ingredients is required" in claude.fails("create_recipe", title="Brot")
    assert "servings" in claude.fails("create_recipe", title="Brot", ingredients=["Mehl"], servings=0)
    assert "https" in claude.fails("create_recipe", title="Brot", ingredients=["Mehl"], source_url="http://x.example")
    assert "at most 100" in claude.fails("create_recipe", title="Brot", ingredients=[f"{i} g Mehl" for i in range(101)])
    assert "list of strings" in claude.fails("create_recipe", title="Brot", ingredients=[{"name": "Mehl"}])


def test_delete_recipe(claude, web):
    created = claude.call("create_recipe", title="Testrezept", ingredients=["1 Ei"])
    tools = {t["name"]: t for t in claude.rpc("tools/list")["result"]["tools"]}
    assert tools["delete_recipe"]["annotations"]["destructiveHint"] is True
    assert tools["create_recipe"]["annotations"]["destructiveHint"] is False

    deleted = claude.call("delete_recipe", recipe_id=created["id"])
    assert deleted["deleted"] == {"id": created["id"], "title": "Testrezept"}
    assert claude.call("search_recipes", query="Testrezept")["count"] == 0
    assert web.get(f"/recipes/{created['id']}").status_code == 404
    assert "not found" in claude.fails("delete_recipe", recipe_id=created["id"])  # already gone
    assert "required" in claude.fails("delete_recipe", recipe_id="Testrezept")  # names are not enough

    history = web.get("/history").text
    assert "Testrezept" in history and "Claude" in history  # can be undone there


def test_recipes_of_other_households_cannot_be_deleted(claude, web):
    with SessionLocal() as db:
        other = Space(name="Nachbarn", token="other-token-0123456789abcdefgh")
        db.add(other)
        db.flush()
        with record(db, other.id, "Nachbar", "x") as act:
            recipe = recipe_service.create_recipe(act, db, other.id, "Nachbar", "Geheimrezept", None, "", [(1, "", "Ei")])
        db.commit()
        foreign_id = recipe.id
    assert "not found" in claude.fails("delete_recipe", recipe_id=foreign_id)
    with SessionLocal() as db:
        assert db.get(Recipe, foreign_id).deleted_at is None
