"""Tools of the MCP server: what an AI assistant (e.g. Claude) may read and do in a household.

Each tool takes JSON arguments and returns a JSON-serialisable dict. Changes go through the normal undo
history (shown as done by „Claude“), so they can be undone in the app.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app import converter
from app.config import now, today
from app.i18n import WEEKDAYS
from app.models import KIND_NOTE, KIND_RECIPE, PlanEntry, ShoppingItem, Space, StockItem
from app.recipe_sources.base import safe_https_url
from app.services import features, history, images
from app.services import pantry as pantry_service
from app.services import recipes as recipe_service
from app.services import shopping as shopping_service
from app.services import shops as shop_service
from app.services.ingredients import MAX_SERVINGS, format_quantity, parse_line

ACTOR = "Claude"  # shown in the history and as „added by“
MAX_ITEMS = 50
MAX_INGREDIENTS = 100
MAX_STEPS = 60


class ToolError(Exception):
    """A problem the assistant should see (wrong name, ambiguous product …) – not a server error."""

    def __init__(self, message: str, ambiguous: bool = False):
        super().__init__(message)
        self.ambiguous = ambiguous


@dataclass
class Tool:
    name: str
    title: str
    description: str
    input_schema: dict
    run: Callable[[Session, Space, dict], dict]
    read_only: bool = False
    feature: str | None = None  # only offered when the household has this feature
    destructive: bool = False  # deletes something (clients may ask the user first)


# --- Helpers -------------------------------------------------------------------------------------


def _key(text: str) -> str:
    return " ".join(str(text or "").casefold().split())


def _date(value: Any, field: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ToolError(f"{field}: expected a date like 2026-12-24, got {value!r}") from exc


def _text(args: dict, field: str, required: bool = True, max_length: int = 200) -> str:
    value = args.get(field)
    if value is None or str(value).strip() == "":
        if required:
            raise ToolError(f"{field} is required")
        return ""
    return str(value).strip()[:max_length]


def _number(args: dict, field: str) -> float | None:
    value = args.get(field)
    if value is None or value == "":
        return None
    try:
        number = float(str(value).replace(",", "."))
    except ValueError as exc:
        raise ToolError(f"{field} must be a number") from exc
    if not 0 <= number <= 1_000_000:
        raise ToolError(f"{field} must be between 0 and 1000000")
    return number


def _list(args: dict, field: str) -> list:
    value = args.get(field)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ToolError(f"{field} must be a non-empty list")
    if len(value) > MAX_ITEMS:
        raise ToolError(f"at most {MAX_ITEMS} entries in {field}")
    return value


def _qty(amount: float | None, unit: str) -> str:
    return format_quantity(amount, unit) if amount else ""


def _record(db: Session, space: Space, description: str):
    return history.record(db, space.id, ACTOR, description)


def _choose(candidates: list, label: Callable[[Any], str], wanted: str, what: str):
    """Exact (case-insensitive) match, else the only partial match; otherwise a helpful error."""
    key = _key(wanted)
    exact = [c for c in candidates if _key(label(c)) == key]
    if len(exact) == 1:
        return exact[0]
    partial = exact or [c for c in candidates if key and (key in _key(label(c)) or _key(label(c)) in key)]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        names = ", ".join(sorted({label(c) for c in candidates})) or "none"
        raise ToolError(f"No {what} matches {wanted!r}. Available: {names}")
    names = ", ".join(sorted({label(c) for c in partial}))
    raise ToolError(f"{wanted!r} is ambiguous ({what}): {names}. Please be more specific.", ambiguous=True)


def _shop(db: Session, space: Space, name: str | None):
    shops = shop_service.shops_of(db, space.id)
    if not name:
        return None
    return _choose(shops, shop_service.display_name, name, "shopping list")


def _shop_for_item(db: Session, space: Space, name: str):
    """Without a given list: where this item was put last time, otherwise the first list."""
    shops = shop_service.shops_of(db, space.id)
    clean = _key(shopping_service.clean_name(name))
    recent = db.execute(
        select(ShoppingItem.name, ShoppingItem.shop_id)
        .where(ShoppingItem.space_id == space.id, ShoppingItem.shop_id.is_not(None))
        .order_by(ShoppingItem.created_at.desc(), ShoppingItem.id.desc())
        .limit(500)
    ).all()
    last = next((shop_id for item_name, shop_id in recent if _key(item_name) == clean), None)
    return next((s for s in shops if s.id == last), shops[0])


def _shopping_dict(item: ShoppingItem) -> dict:
    return {
        "id": item.id,
        "name": item.name,
        "amount": item.amount,
        "unit": item.unit or None,
        "category": item.category,
        "checked": bool(item.checked),
        "added_by": item.added_by,
    }


# --- Shopping list -------------------------------------------------------------------------------


def get_shopping_list(db: Session, space: Space, args: dict) -> dict:
    wanted = _shop(db, space, args.get("shop"))
    include_checked = bool(args.get("include_checked"))
    items = db.scalars(
        select(ShoppingItem).where(ShoppingItem.space_id == space.id).order_by(ShoppingItem.position, ShoppingItem.id)
    ).all()
    result = []
    for shop in shop_service.shops_of(db, space.id):
        if wanted is not None and shop.id != wanted.id:
            continue
        mine = [i for i in items if i.shop_id == shop.id and (include_checked or not i.checked)]
        result.append({"shop": shop_service.display_name(shop), "items": [_shopping_dict(i) for i in mine]})
    return {"lists": result}


def add_to_shopping_list(db: Session, space: Space, args: dict) -> dict:
    entries = _list(args, "items")
    chosen = _shop(db, space, args.get("shop"))
    parsed = []
    for raw in entries:
        if not isinstance(raw, str) or not raw.strip():
            raise ToolError("items must be texts like '250 g Butter' or 'Milch'")
        amount, unit, name = parse_line(raw.strip()[:150])
        if not name:
            raise ToolError(f"no item name in {raw!r}")
        parsed.append((amount, unit, name))
    added = []
    label = ", ".join(n for _, _, n in parsed)[:60]
    with _record(db, space, history.msg("„%(name)s“ auf die Einkaufsliste gesetzt", name=label)) as act:
        for amount, unit, name in parsed:
            shop = chosen or _shop_for_item(db, space, name)
            item, merged = shopping_service.add_item(
                db, act, space.id, name, amount, unit, added_by=ACTOR, shop_id=shop.id
            )
            added.append({
                "name": item.name, "quantity": _qty(item.amount, item.unit) or None,
                "shop": shop_service.display_name(shop), "merged_with_existing": merged,
            })  # fmt: skip
    return {"added": added}


def update_shopping_items(db: Session, space: Space, args: dict) -> dict:
    names = _list(args, "items")
    action = args.get("action") or "check"
    if action not in ("check", "uncheck", "remove"):
        raise ToolError("action must be check, uncheck or remove")
    items = list(db.scalars(select(ShoppingItem).where(ShoppingItem.space_id == space.id)))
    pool = [i for i in items if i.checked] if action == "uncheck" else [i for i in items if not i.checked]
    targets = [_choose(pool, lambda i: i.name, str(name), "item on the shopping list") for name in names]
    text = {
        "check": "„%(name)s“ abgehakt",
        "uncheck": "„%(name)s“ wieder auf die Liste gesetzt",
        "remove": "„%(name)s“ von der Einkaufsliste entfernt",
    }[action]
    done = []
    with _record(db, space, history.msg(text, name=", ".join(t.name for t in targets)[:60])) as act:
        for item in {t.id: t for t in targets}.values():
            done.append(item.name)
            if action == "remove":
                act.deleting(item)
                continue
            act.updating(item)
            item.checked = action == "check"
            item.checked_at = now() if item.checked else None
            item.checked_by = ACTOR if item.checked else None
    return {"action": action, "items": done}


# --- Recipes and meal plan -----------------------------------------------------------------------


def search_recipes(db: Session, space: Space, args: dict) -> dict:
    query = _text(args, "query", required=False, max_length=100)
    limit = min(int(args.get("limit") or 50), 200)
    recipes = recipe_service.search_recipes(db, space.id, query)
    return {
        "count": len(recipes),
        "recipes": [
            {
                "id": r.id,
                "title": r.title,
                "servings": r.servings,
                "main_ingredients": [i.name for i in r.ingredients[:8]],
            }
            for r in recipes[:limit]
        ],
    }


def get_recipe(db: Session, space: Space, args: dict) -> dict:
    recipe = recipe_service.get_recipe(db, space.id, int(args.get("recipe_id") or 0))
    if recipe is None:
        raise ToolError("recipe not found – use search_recipes to get valid ids")
    return {
        "id": recipe.id,
        "title": recipe.title,
        "servings": recipe.servings,
        "ingredients": [_qty(i.amount, i.unit) + (" " if i.amount else "") + i.name for i in recipe.ingredients],
        "steps": recipe.steps,
        "source_url": recipe.source_url,
        "has_image": bool(recipe.image_url),
    }


def _strings(args: dict, field: str, limit: int, required: bool) -> list[str]:
    """A list of strings; a single string is split into lines."""
    value = args.get(field)
    if value is None or value == "" or value == []:
        if required:
            raise ToolError(f"{field} is required")
        return []
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list) or not all(isinstance(v, str | int | float) for v in value):
        raise ToolError(f"{field} must be a list of strings")
    lines = [str(v).strip() for v in value if str(v).strip()]
    if len(lines) > limit:
        raise ToolError(f"at most {limit} entries in {field}")
    return lines


def create_recipe(db: Session, space: Space, args: dict) -> dict:
    title = _text(args, "title", max_length=200)
    servings = _servings(args)
    ingredients = _ingredients(args, required=True)
    steps = converter.format_steps(_strings(args, "steps", MAX_STEPS, required=False))
    raw_link = _text(args, "source_url", required=False, max_length=500)
    link = safe_https_url(raw_link) if raw_link else None
    if raw_link and not link:
        raise ToolError("source_url must be an https:// address")
    steps = converter.with_source_line(steps, link)[:20000]
    image = _image_from_link(args)
    same = [r.id for r in recipe_service.search_recipes(db, space.id, title) if _key(r.title) == _key(title)]
    with _record(db, space, history.msg("Rezept „%(title)s“ angelegt", title=title[:60])) as act:
        recipe = recipe_service.create_recipe(
            act, db, space.id, ACTOR, title, servings, steps, ingredients, image_url=image, source_url=link
        )
    result = get_recipe(db, space, {"recipe_id": recipe.id})
    if same:
        result["note"] = f"a recipe with the same title already existed (id {', '.join(map(str, same))})"
    return result


def _image_from_link(args: dict) -> str | None:
    """Fetch the picture behind image_url (same SSRF rules as the recipe converter) and keep it."""
    link = _text(args, "image_url", required=False, max_length=2000)
    if not link:
        return None
    if not safe_https_url(link):
        raise ToolError("image_url must be an https:// address of a picture")
    data = converter.fetch_image(link)
    stored = images.get_image_cache().store_upload(data) if data else None
    if not stored:
        raise ToolError("image_url: no JPEG, PNG, WebP or GIF picture (max. 3 MB) could be loaded from this address")
    return stored


def _servings(args: dict) -> int | None:
    servings = args.get("servings")
    if servings in (None, ""):
        return None
    if isinstance(servings, bool) or not isinstance(servings, int | float) or not 1 <= int(servings) <= MAX_SERVINGS:
        raise ToolError(f"servings must be a whole number from 1 to {MAX_SERVINGS}")
    return int(servings)


def _ingredients(args: dict, required: bool) -> list[tuple[float | None, str, str]] | None:
    lines = _strings(args, "ingredients", MAX_INGREDIENTS, required=required)
    if not lines:
        return None
    parsed = [p for p in (parse_line(line[:200]) for line in lines) if p[2]]
    if not parsed:
        raise ToolError("ingredients: no ingredient names found")
    return parsed


def update_recipe(db: Session, space: Space, args: dict) -> dict:
    recipe_id = args.get("recipe_id")
    if not isinstance(recipe_id, int) or isinstance(recipe_id, bool):
        raise ToolError("recipe_id (a number from search_recipes) is required")
    recipe = recipe_service.get_recipe(db, space.id, recipe_id)
    if recipe is None:
        raise ToolError("recipe not found – use search_recipes to get valid ids")
    fields = ("title", "servings", "ingredients", "steps", "image_url", "remove_image")
    if not any(args.get(f) not in (None, "", [], False) for f in fields):
        raise ToolError(f"nothing to change – give at least one of: {', '.join(fields)}")
    title = _text(args, "title", required=False, max_length=200) or recipe.title
    servings = _servings(args)
    ingredients = _ingredients(args, required=False)
    steps = None
    if args.get("steps") not in (None, "", []):
        steps = converter.format_steps(_strings(args, "steps", MAX_STEPS, required=False))
        if recipe.source_url:  # the source stays the last line
            steps = converter.with_source_line(steps, recipe.source_url)
    image = _image_from_link(args)  # fetched before anything changes
    with _record(db, space, history.msg("Rezept „%(title)s“ bearbeitet", title=title[:60])) as act:
        act.updating(recipe)
        recipe.title = title
        if servings is not None:
            recipe.servings = servings
        if steps is not None:
            recipe.steps = steps[:20000]
        if image:
            recipe.image_url = image
        elif args.get("remove_image") is True:
            recipe.image_url = None
        if ingredients is not None:
            recipe_service.replace_ingredients(act, db, recipe, ingredients)
    return get_recipe(db, space, {"recipe_id": recipe.id})


def delete_recipe(db: Session, space: Space, args: dict) -> dict:
    recipe_id = args.get("recipe_id")
    if not isinstance(recipe_id, int) or isinstance(recipe_id, bool):
        raise ToolError("recipe_id (a number from search_recipes) is required")
    recipe = recipe_service.get_recipe(db, space.id, recipe_id)
    if recipe is None:
        raise ToolError("recipe not found – use search_recipes to get valid ids")
    title = recipe.title
    with _record(db, space, history.msg("Rezept „%(title)s“ gelöscht", title=title[:60])) as act:
        act.updating(recipe)
        recipe.deleted_at = now()
    return {"deleted": {"id": recipe_id, "title": title}, "undo": "can be undone in the app (history)"}


def _entry_dict(entry: PlanEntry) -> dict:
    title = (entry.recipe.title if entry.recipe else "") if entry.kind == KIND_RECIPE else (entry.note or "")
    return {
        "entry_id": entry.id,
        "kind": entry.kind,
        "title": title,
        "recipe_id": entry.recipe_id,
        "cooked": bool(entry.cooked),
    }


def get_meal_plan(db: Session, space: Space, args: dict) -> dict:
    start = _date(args["start_date"], "start_date") if args.get("start_date") else today()
    days = max(1, min(int(args.get("days") or 7), 31))
    end = start + timedelta(days=days - 1)
    entries = db.scalars(
        select(PlanEntry)
        .options(selectinload(PlanEntry.recipe))
        .where(PlanEntry.space_id == space.id, PlanEntry.day >= start, PlanEntry.day <= end)
        .order_by(PlanEntry.day, PlanEntry.position, PlanEntry.id)
    ).all()
    by_day: dict[date, list] = {start + timedelta(days=i): [] for i in range(days)}
    for entry in entries:
        by_day[entry.day].append(_entry_dict(entry))
    return {
        "today": today().isoformat(),
        "days": [
            {"date": d.isoformat(), "weekday": WEEKDAYS["en"][d.weekday()], "entries": e} for d, e in by_day.items()
        ],
    }


def _next_position(db: Session, space: Space, day: date) -> int:
    last = db.scalars(
        select(PlanEntry.position)
        .where(PlanEntry.space_id == space.id, PlanEntry.day == day)
        .order_by(PlanEntry.position.desc())
        .limit(1)
    ).first()
    return 0 if last is None else last + 1


def add_to_meal_plan(db: Session, space: Space, args: dict) -> dict:
    wanted = _list(args, "entries")
    prepared = []
    for raw in wanted:
        if not isinstance(raw, dict):
            raise ToolError("each entry needs date and recipe_id or note")
        day = _date(raw.get("date"), "date")
        if raw.get("recipe_id"):
            recipe = recipe_service.get_recipe(db, space.id, int(raw["recipe_id"]))
            if recipe is None:
                raise ToolError(f"recipe {raw['recipe_id']} not found – use search_recipes to get valid ids")
            prepared.append((day, recipe, None))
        elif str(raw.get("note") or "").strip():
            prepared.append((day, None, str(raw["note"]).strip()[:300]))
        else:
            raise ToolError("each entry needs recipe_id or note")
    planned = []
    first = prepared[0]
    title = first[1].title if first[1] else first[2]
    with _record(db, space, history.msg("„%(title)s“ für %(day)s eingeplant", title=title[:60], day=first[0])) as act:
        for day, recipe, note in prepared:
            entry = PlanEntry(
                space_id=space.id, day=day, position=_next_position(db, space, day),
                kind=KIND_RECIPE if recipe else KIND_NOTE, recipe_id=recipe.id if recipe else None, note=note,
            )  # fmt: skip
            db.add(entry)
            db.flush()
            act.created(entry)
            planned.append({"date": day.isoformat(), "entry_id": entry.id, "title": recipe.title if recipe else note})
    return {"planned": planned}


def remove_from_meal_plan(db: Session, space: Space, args: dict) -> dict:
    ids = [int(i) for i in _list(args, "entry_ids")]
    entries = [db.get(PlanEntry, i) for i in ids]
    if any(e is None or e.space_id != space.id for e in entries):
        raise ToolError("unknown entry_id – use get_meal_plan to get valid ids")
    removed = [_entry_dict(e) for e in entries]
    first = entries[0]
    with _record(db, space, history.msg("„%(label)s“ vom %(day)s entfernt", label=removed[0]["title"][:60], day=first.day)) as act:
        for entry in entries:
            act.deleting(entry)
    return {"removed": removed}


def meal_plan_to_shopping_list(db: Session, space: Space, args: dict) -> dict:
    start = _date(args.get("start_date"), "start_date")
    end = _date(args["end_date"], "end_date") if args.get("end_date") else start + timedelta(days=6)
    if end < start or (end - start).days > 31:
        raise ToolError("end_date must be after start_date (at most 31 days)")
    chosen = _shop(db, space, args.get("shop"))
    entries = db.scalars(
        select(PlanEntry)
        .options(selectinload(PlanEntry.recipe))
        .where(PlanEntry.space_id == space.id, PlanEntry.kind == KIND_RECIPE)
        .where(PlanEntry.day >= start, PlanEntry.day <= end, PlanEntry.cooked.is_(False))
        .order_by(PlanEntry.day, PlanEntry.position)
    ).all()
    recipes = [e.recipe for e in entries if e.recipe is not None and e.recipe.deleted_at is None]
    if not recipes:
        raise ToolError("no planned recipes in this period")
    count = 0
    with _record(db, space, history.msg("Zutaten von „%(title)s“ auf die Einkaufsliste gesetzt", title=", ".join(r.title for r in recipes)[:60])) as act:  # fmt: skip
        for recipe in recipes:
            for ing in recipe.ingredients:
                shop = chosen or _shop_for_item(db, space, ing.name)
                shopping_service.add_item(
                    db, act, space.id, ing.name, ing.amount, ing.unit, recipe_id=recipe.id, added_by=ACTOR, shop_id=shop.id
                )  # fmt: skip
                count += 1
    return {"recipes": [r.title for r in recipes], "ingredients_added": count}


# --- Pantry --------------------------------------------------------------------------------------


def _location(db: Session, space: Space, name: str | None):
    if not name:
        return None
    locations = pantry_service.locations_of(db, space.id)
    return _choose(locations, lambda loc: loc.name, name, "storage location")


def _product(db: Session, space: Space, name: str, ean: str | None = None) -> StockItem:
    if ean:
        found = pantry_service.find_product(db, space.id, ean=pantry_service.normalize_ean(ean))
        if found is not None:
            return found
    items = pantry_service.items_of(db, space.id)
    try:
        return _choose(items, lambda i: i.name, name, "product in the pantry")
    except ToolError as exc:
        if exc.ambiguous:
            raise
        stemmed = pantry_service.in_stock(items, name)  # „Karotte“ ~ „Karotten“, „Linsen“ ~ „rote Linsen“
        if len(stemmed) == 1:
            return stemmed[0]
        raise


def _batch_dict(batch, names: dict) -> dict:
    return {
        "amount": batch.amount,
        "best_before": batch.best_before.isoformat() if batch.best_before else None,
        "location": names.get(batch.location_id),
    }


def get_pantry(db: Session, space: Space, args: dict) -> dict:
    view = pantry_service.overview(db, space, today())
    names = {loc.id: loc.name for loc in pantry_service.locations_of(db, space.id)}
    location = _location(db, space, args.get("location"))
    query = _key(args.get("query") or "")
    products = []
    for item in pantry_service.sorted_items(pantry_service.items_of(db, space.id)):
        if query and query not in _key(item.name) and query != (item.ean or ""):
            continue
        batches = view.batches.get(item.id, [])
        if location is not None:
            batches = [b for b in batches if b.location_id == location.id]
            if not batches:
                continue
        products.append({
            "name": item.name, "amount": item.amount, "unit": item.unit or None, "target": item.target,
            "below_target": pantry_service.is_below_target(item), "group": item.group, "ean": item.ean,
            "batches": [_batch_dict(b, names) for b in batches],
        })  # fmt: skip
    return {
        "today": today().isoformat(),
        "locations": list(names.values()),
        "products": products,
        "expired": [{"name": b.item.name, **_batch_dict(b, names)} for b in view.expired],
        "expiring_next": [{"name": b.item.name, **_batch_dict(b, names)} for b in view.upcoming],
        "emergency_supply_short": [g.group.label for g in view.groups_short],
    }


def take_from_pantry(db: Session, space: Space, args: dict) -> dict:
    item = _product(db, space, _text(args, "product", max_length=100))
    amount = _number(args, "amount") or pantry_service.step(item)
    location = _location(db, space, args.get("location"))
    restock = args.get("add_to_shopping_list", True) is not False
    where = location.id if location is not None else -1
    have = sum(b.amount for b in pantry_service.batches_of(db, item) if where == -1 or b.location_id == where)
    if have <= 0:
        place = f" at {location.name}" if location is not None else ""
        raise ToolError(f"{item.name} is not in stock{place}")
    with _record(
        db, space, history.msg("„%(name)s“ entnommen: %(amount)s", name=item.name[:60], amount=format_quantity(amount, item.unit))
    ) as act:  # fmt: skip
        if restock:
            taken, shop = pantry_service.take_and_restock(db, act, item, amount, where, added_by=ACTOR)
        else:
            taken, shop = pantry_service.take(db, act, item, amount, where), None
    return {
        "product": item.name,
        "taken": _qty(taken, item.unit),
        "left_in_stock": _qty(item.amount, item.unit) or "0",
        "added_to_shopping_list": shop_service.display_name(shop) if shop else None,
    }


def add_to_pantry(db: Session, space: Space, args: dict) -> dict:
    raw = _text(args, "product", max_length=120)
    amount = _number(args, "amount")
    unit = _text(args, "unit", required=False, max_length=20)
    if amount is None and not unit:
        parsed_amount, parsed_unit, name = parse_line(raw)  # „5 kg Reis“
        amount, unit = parsed_amount, parsed_unit
    else:
        name = raw
    best_before = _date(args["best_before"], "best_before") if args.get("best_before") else None
    location = _location(db, space, args.get("location"))
    ean = None
    if args.get("ean"):
        ean = pantry_service.normalize_ean(str(args["ean"]))
        if ean is None:
            raise ToolError("ean is not a valid EAN-8/EAN-13")
    try:
        existing = _product(db, space, name, ean)
    except ToolError:
        existing = None
    if existing is not None and (not unit or _key(unit) == _key(existing.unit)):
        name, unit = existing.name, existing.unit  # same product, even if spelled a bit differently
    with _record(db, space, history.msg("„%(name)s“ in den Vorrat aufgenommen", name=name[:60])) as act:
        try:
            item, existed = pantry_service.add_item(
                db, act, space.id, name, amount if amount is not None else 1, unit,
                best_before=best_before, location_id=location.id if location else None, ean=ean,
            )  # fmt: skip
        except pantry_service.PantryError as exc:
            raise ToolError(str(exc)) from exc
    return {
        "product": item.name,
        "stored": _qty(amount if amount is not None else 1, item.unit),
        "now_in_stock": _qty(item.amount, item.unit),
        "new_product": not existed,
        "location": location.name if location else None,
        "best_before": best_before.isoformat() if best_before else None,
    }


# --- Registry ------------------------------------------------------------------------------------

_SHOP_ARG = {"type": "string", "description": "Name of the shopping list (store), e.g. 'Lidl'. Optional."}
_DATE = {"type": "string", "format": "date", "description": "ISO date, e.g. 2026-12-24"}
_IMAGE_ARG = {
    "type": "string",
    "description": "Optional https address of a picture of the dish (JPEG, PNG, WebP or GIF, max. 3 MB). "
    "The server downloads it once and keeps its own copy.",
}

TOOLS = [
    Tool(
        "get_shopping_list", "Show shopping list",
        "Returns the open items on the household's shopping lists (one list per store), grouped by store.",
        {"type": "object", "properties": {
            "shop": _SHOP_ARG,
            "include_checked": {"type": "boolean", "description": "Also items already in the cart. Default false."},
        }},
        get_shopping_list, read_only=True,
    ),
    Tool(
        "add_to_shopping_list", "Add to shopping list",
        "Puts items on the shopping list. Each item is free text in the household's language, optionally with "
        "amount and unit first, e.g. '250 g Butter', '2 l Milch', 'Brot'. Same open items are merged. Without "
        "`shop` each item goes to the store it was bought at last time, otherwise to the first list.",
        {"type": "object", "required": ["items"], "properties": {
            "items": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_ITEMS},
            "shop": _SHOP_ARG,
        }},
        add_to_shopping_list,
    ),
    Tool(
        "update_shopping_items", "Check off or remove shopping items",
        "Marks items on the shopping list as bought ('check'), puts them back ('uncheck') or deletes them "
        "('remove'). Items are matched by name.",
        {"type": "object", "required": ["items"], "properties": {
            "items": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_ITEMS},
            "action": {"type": "string", "enum": ["check", "uncheck", "remove"], "default": "check"},
        }},
        update_shopping_items,
    ),
    Tool(
        "search_recipes", "Search recipes",
        "Searches the household's own recipe collection by title or ingredient (empty query: all recipes). "
        "Use the ids to plan meals.",
        {"type": "object", "properties": {
            "query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        }},
        search_recipes, read_only=True,
    ),
    Tool(
        "get_recipe", "Show recipe",
        "Returns a recipe with ingredients and steps.",
        {"type": "object", "required": ["recipe_id"], "properties": {"recipe_id": {"type": "integer"}}},
        get_recipe, read_only=True,
    ),
    Tool(
        "create_recipe", "Create recipe",
        "Saves a new recipe in the household's collection, e.g. one the user dictates or one you worked out "
        "together. Ingredients one per line, amount and unit first in metric units ('400 g Spaghetti', "
        "'2 EL Olivenöl', '1 Zwiebel', 'Salz'); steps as a list, they get numbered automatically. Write in the "
        "household's language. Returns the saved recipe with its id (use it with add_to_meal_plan).",
        {"type": "object", "required": ["title", "ingredients"], "properties": {
            "title": {"type": "string", "maxLength": 200},
            "servings": {"type": "integer", "minimum": 1, "maximum": MAX_SERVINGS},
            "ingredients": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_INGREDIENTS},
            "steps": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_STEPS},
            "source_url": {"type": "string", "description": "Optional https link where the recipe comes from"},
            "image_url": _IMAGE_ARG,
        }},
        create_recipe,
    ),
    Tool(
        "update_recipe", "Edit recipe",
        "Changes a recipe (id from search_recipes). Only the fields you give change: title, servings, "
        "ingredients (replaces the whole list – send all of them, one per line with amount first), steps "
        "(replaces all steps; numbered automatically), image_url to add or replace the picture, remove_image "
        "to drop it. Use get_recipe first to see the current version. Can be undone in the app.",
        {"type": "object", "required": ["recipe_id"], "properties": {
            "recipe_id": {"type": "integer"},
            "title": {"type": "string", "maxLength": 200},
            "servings": {"type": "integer", "minimum": 1, "maximum": MAX_SERVINGS},
            "ingredients": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_INGREDIENTS},
            "steps": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_STEPS},
            "image_url": _IMAGE_ARG,
            "remove_image": {"type": "boolean", "description": "Remove the recipe's picture"},
        }},
        update_recipe,
    ),
    Tool(
        "delete_recipe", "Delete recipe",
        "Deletes a recipe from the household's collection by its id (from search_recipes). Only do this when the "
        "user clearly asked to delete that recipe; confirm the title with them if unsure. Entries already in "
        "the meal plan keep their title. Can be undone in the app.",
        {"type": "object", "required": ["recipe_id"], "properties": {"recipe_id": {"type": "integer"}}},
        delete_recipe, destructive=True,
    ),
    Tool(
        "get_meal_plan", "Show meal plan",
        "Returns the meal plan per day (recipes and notes), starting today unless start_date is given. "
        "Also returns today's date – use it to work out 'next week' (weeks start on Monday).",
        {"type": "object", "properties": {
            "start_date": _DATE, "days": {"type": "integer", "minimum": 1, "maximum": 31, "default": 7},
        }},
        get_meal_plan, read_only=True,
    ),
    Tool(
        "add_to_meal_plan", "Plan meals",
        "Adds recipes (by recipe_id from search_recipes) or free-text notes (e.g. 'Pizza bestellen') to days of "
        "the meal plan. Existing entries stay; a day can have several. To plan a week: check get_meal_plan, "
        "pick varied recipes with search_recipes, then add them here in one call.",
        {"type": "object", "required": ["entries"], "properties": {
            "entries": {"type": "array", "minItems": 1, "maxItems": MAX_ITEMS, "items": {
                "type": "object", "required": ["date"], "properties": {
                    "date": _DATE, "recipe_id": {"type": "integer"}, "note": {"type": "string"},
                },
            }},
        }},
        add_to_meal_plan,
    ),
    Tool(
        "remove_from_meal_plan", "Remove meal plan entries",
        "Removes entries (entry_id from get_meal_plan) from the meal plan.",
        {"type": "object", "required": ["entry_ids"], "properties": {
            "entry_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1},
        }},
        remove_from_meal_plan,
    ),
    Tool(
        "meal_plan_to_shopping_list", "Shop for the meal plan",
        "Puts all ingredients of the planned (not yet cooked) recipes between start_date and end_date "
        "(default: 7 days) on the shopping list.",
        {"type": "object", "required": ["start_date"], "properties": {
            "start_date": _DATE, "end_date": _DATE, "shop": _SHOP_ARG,
        }},
        meal_plan_to_shopping_list,
    ),
    Tool(
        "get_pantry", "Show pantry",
        "Returns the stock in the pantry: products with amount, target amount, batches (amount, best-before "
        "date, storage location), what is expired or expires next, and storage locations.",
        {"type": "object", "properties": {
            "query": {"type": "string", "description": "Filter by product name or EAN"},
            "location": {"type": "string", "description": "Only this storage location, e.g. 'Keller'"},
        }},
        get_pantry, read_only=True, feature=features.PANTRY,
    ),
    Tool(
        "take_from_pantry", "Take from pantry",
        "Records that something was taken out of the pantry, e.g. 'Ich habe Honig aus dem Keller genommen'. "
        "Takes the batch that expires first (optionally only at `location`). Unless add_to_shopping_list is "
        "false, the taken amount is put on the shopping list so it gets bought again. Default amount: one "
        "piece (100 for g/ml).",
        {"type": "object", "required": ["product"], "properties": {
            "product": {"type": "string"}, "amount": {"type": "number", "exclusiveMinimum": 0},
            "location": {"type": "string"}, "add_to_shopping_list": {"type": "boolean", "default": True},
        }},
        take_from_pantry, feature=features.PANTRY,
    ),
    Tool(
        "add_to_pantry", "Store in pantry",
        "Records new stock: `product` is free text, may start with amount and unit ('5 kg Reis', '3 Dose Mais'), "
        "or give amount/unit separately. Optional best-before date and storage location.",
        {"type": "object", "required": ["product"], "properties": {
            "product": {"type": "string"}, "amount": {"type": "number", "exclusiveMinimum": 0},
            "unit": {"type": "string"}, "best_before": _DATE, "location": {"type": "string"},
            "ean": {"type": "string"},
        }},
        add_to_pantry, feature=features.PANTRY,
    ),
]  # fmt: skip

TOOLS_BY_NAME = {t.name: t for t in TOOLS}


def tools_for(space: Space) -> list[Tool]:
    return [t for t in TOOLS if t.feature is None or features.has(space, t.feature)]


def instructions(db: Session, space: Space) -> str:
    shops = ", ".join(shop_service.display_name(s) for s in shop_service.shops_of(db, space.id))
    parts = [
        f"Mampfplan of the household '{space.name}': meal plan, recipes and shopping lists"
        + (", plus the pantry (stock with best-before dates and storage locations)." if features.has(space, features.PANTRY) else "."),
        f"Today is {today().isoformat()} ({WEEKDAYS['en'][today().weekday()]}). Weeks start on Monday.",
        f"Shopping lists (stores): {shops}.",
        "Item and product names are in the household's language (usually German); keep them in that language.",
        "Everything you change can be undone in the app.",
    ]
    if features.has(space, features.PANTRY):
        locations = ", ".join(loc.name for loc in pantry_service.locations_of(db, space.id))
        if locations:
            parts.append(f"Storage locations: {locations}.")
    return " ".join(parts)
