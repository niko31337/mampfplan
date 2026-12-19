"""Pantry (stock) and emergency supply – only for households with the feature flag „pantry“.

Products have batches (amount, best-before date, storage location). Products can be identified by
their barcode (EAN): scanned with the camera on the pantry page or typed in.
"""

from dataclasses import dataclass
from datetime import date
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Query

from app.config import today
from app.i18n import _
from app.models import StockBatch, StockItem, StorageLocation
from app.routers import shopping as shopping_router
from app.services import features, history, product_lookup
from app.services import pantry as service
from app.services import shopping as shopping_service
from app.services import shops as shop_service
from app.services.ingredients import format_quantity, parse_line
from app.web import Ctx, get_ctx, redirect, render

router = APIRouter(prefix="/s/{token}")

NumberField = Annotated[str, Form(max_length=20)]
DateField = Annotated[str, Form(max_length=10)]
MAX_AMOUNT = 1_000_000
NO_LOCATION = "none"


def pantry_ctx(ctx: Annotated[Ctx, Depends(get_ctx)]) -> Ctx:
    if not features.has(ctx.space, features.PANTRY):
        raise HTTPException(404, "Nicht gefunden")  # area invisible without the feature flag
    return ctx


PantryCtx = Annotated[Ctx, Depends(pantry_ctx)]


# --- Form values ---------------------------------------------------------------------------------


def _number(raw: str, label: str) -> float | None:
    raw = (raw or "").strip().replace(",", ".")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise service.PantryError(_("%(label)s muss eine Zahl sein.", label=label)) from exc
    if not 0 <= value <= MAX_AMOUNT:
        raise service.PantryError(_("%(label)s muss eine Zahl sein.", label=label))
    return value


def _date(raw: str) -> date | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise service.PantryError(_("Bitte ein gültiges Datum angeben.")) from exc


def _location_id(ctx: Ctx, raw: str) -> int | None:
    """Storage location of this household from a form value; empty: none."""
    if not raw or not raw.isdigit():
        return None
    location = ctx.db.get(StorageLocation, int(raw))
    if location is None or location.space_id != ctx.space.id:
        raise service.PantryError(_("Diesen Lagerplatz gibt es nicht (mehr)."))
    return location.id


def _ean(raw: str) -> str | None:
    if not (raw or "").strip():
        return None
    code = service.normalize_ean(raw)
    if code is None:
        raise service.PantryError(_("Das ist keine gültige EAN (8 oder 13 Ziffern)."))
    return code


# --- Page ----------------------------------------------------------------------------------------


@dataclass
class Row:
    item: StockItem
    batches: list[StockBatch]
    amount: float  # at the chosen storage location (all: total)


def _filter(ctx: Ctx) -> str:
    """Storage location shown (query parameter, for HTMX requests from the address of the page)."""
    value = ctx.request.query_params.get("location")
    if value is None:
        current = ctx.request.headers.get("HX-Current-URL", "")
        value = (parse_qs(urlsplit(current).query).get("location") or [""])[0]
    return value if value == NO_LOCATION or value.isdigit() else ""


SECTIONS_COOKIE = "mp_pantry_closed"  # + household id: sections collapsed on this device


def _context(ctx: Ctx, error: str | None = None) -> dict:
    view = service.overview(ctx.db, ctx.space, today())
    locations = service.locations_of(ctx.db, ctx.space.id)
    chosen = _filter(ctx)
    if chosen.isdigit() and int(chosen) not in {loc.id for loc in locations}:
        chosen = ""
    sections = []
    for status in view.groups:
        rows = []
        for item in status.items:
            batches = view.batches.get(item.id, [])
            if chosen:
                wanted = None if chosen == NO_LOCATION else int(chosen)
                batches = [b for b in batches if b.location_id == wanted]
                if not batches:
                    continue
            rows.append(Row(item, batches, sum(b.amount or 0 for b in batches) if chosen else item.amount or 0))
        if rows:
            sections.append((status, rows))
    return {
        "view": view,
        "sections": sections,
        "groups": service.GROUPS,
        "locations": locations,
        "location_names": {loc.id: loc.name for loc in locations},
        "chosen": chosen,
        "shops": shop_service.shops_of(ctx.db, ctx.space.id),
        "error": error,
        "soon_limit": service.EXPIRY_WARNING_DAYS,
        "today": today(),
        "closed_sections": set(ctx.request.cookies.get(f"{SECTIONS_COOKIE}_{ctx.space.id}", "").split(".")),
        "locations_open": "/pantry/locations" in ctx.request.url.path,  # stays open while managing
    }


def _respond(ctx: Ctx, toast: str | None = None, error: str | None = None):
    status = 400 if error else 200
    if ctx.is_partial:
        return render(ctx, "partials/pantry_body.html", status_code=status, toast=toast, **_context(ctx, error))
    if error:
        return render(ctx, "pantry.html", status_code=status, **_context(ctx, error))
    location = _filter(ctx)
    return redirect(f"{ctx.base}/pantry" + (f"?location={location}" if location else ""))


def _get_item(ctx: Ctx, item_id: int) -> StockItem:
    item = ctx.db.get(StockItem, item_id)
    if item is None or item.space_id != ctx.space.id:
        raise HTTPException(404, "Produkt nicht gefunden")
    return item


def _get_batch(ctx: Ctx, batch_id: int) -> StockBatch:
    batch = ctx.db.get(StockBatch, batch_id)
    if batch is None or batch.space_id != ctx.space.id:
        raise HTTPException(404, "Produkt nicht gefunden")
    return batch


def _get_location(ctx: Ctx, location_id: int) -> StorageLocation:
    location = ctx.db.get(StorageLocation, location_id)
    if location is None or location.space_id != ctx.space.id:
        raise HTTPException(404, "Lagerplatz nicht gefunden")
    return location


@router.get("/pantry")
def pantry_page(ctx: PantryCtx):
    return render(ctx, "pantry.html", **_context(ctx))


# --- Products ------------------------------------------------------------------------------------


@router.post("/pantry/add")
def add(
    ctx: PantryCtx,
    name: Annotated[str, Form(max_length=120)],
    target: NumberField = "",
    group: Annotated[str, Form(max_length=20)] = "",
    best_before: DateField = "",
    location_id: NumberField = "",
    ean: NumberField = "",
    unit_weight: NumberField = "",
    amount: NumberField = "",
    unit: Annotated[str, Form(max_length=20)] = "",
):
    """New stock: „5 kg Reis“ in the name field, or name + amount/unit separately (form after scanning)."""
    if amount.strip():  # separate fields (scan form): the name is taken as it is
        parsed_amount, parsed_unit, clean = None, "", name
    else:
        parsed_amount, parsed_unit, clean = parse_line(name)
    try:
        count = _number(amount, _("Menge"))
        values = {
            "target": _number(target, _("Soll")),
            "group": group or None,
            "best_before": _date(best_before),
            "location_id": _location_id(ctx, location_id),
            "ean": _ean(ean),
            "unit_weight": _number(unit_weight, _("Inhalt je Stück")),
        }
        with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("„%(name)s“ in den Vorrat aufgenommen", name=clean[:60])) as act:
            item, _existed = service.add_item(
                ctx.db, act, ctx.space.id, clean,
                count if count is not None else parsed_amount,
                unit.strip() or parsed_unit,
                **values,
            )  # fmt: skip
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    return _respond(ctx, _("Vorrat „%(name)s“: %(amount)s", name=item.name, amount=format_quantity(item.amount, item.unit)))


@router.post("/pantry/{item_id}/adjust")
def adjust(ctx: PantryCtx, item_id: int, direction: Annotated[str, Form(pattern="^(up|down)$")]):
    """−: take one step out (the batch expiring first). +: one more into the newest batch."""
    item = _get_item(ctx, item_id)
    step = service.step(item)
    location = _filter(ctx)
    with history.record(
        ctx.db, ctx.space.id, ctx.member.name,
        history.msg("Vorrat „%(name)s“ auf %(amount)s geändert", name=item.name[:60], amount=item.unit or "±"),
    ) as act:
        if direction == "down":
            where = -1 if not location else (None if location == NO_LOCATION else int(location))
            taken, shop = service.take_and_restock(ctx.db, act, item, step, where, added_by=ctx.member.name)
        else:
            batches = service.batches_of(ctx.db, item)
            if location:
                wanted = None if location == NO_LOCATION else int(location)
                batches = [b for b in batches if b.location_id == wanted]
            newest = max(batches, key=lambda b: b.id, default=None)
            if newest is not None:
                service.store(ctx.db, act, item, step, newest.best_before, newest.location_id)
            else:
                service.store(ctx.db, act, item, step, None, int(location) if location.isdigit() else None)
    if direction == "down" and shop is not None:
        return _respond(ctx, _taken_toast(item, taken, shop))
    return _respond(ctx)


def _taken_toast(item: StockItem, taken: float, shop) -> str:
    return _(
        "„%(name)s“ entnommen: %(amount)s – steht jetzt auf der Einkaufsliste (%(shop)s)",
        name=item.name, amount=format_quantity(taken, item.unit), shop=shop_service.display_name(shop),
    )  # fmt: skip


@router.post("/pantry/{item_id}/edit")
def edit(
    ctx: PantryCtx,
    item_id: int,
    name: Annotated[str, Form(max_length=120)],
    unit: Annotated[str, Form(max_length=20)] = "",
    target: NumberField = "",
    group: Annotated[str, Form(max_length=20)] = "other",
    unit_weight: NumberField = "",
    ean: NumberField = "",
    shop_id: NumberField = "",
):
    """Product data; amounts, dates and places belong to the batches."""
    item = _get_item(ctx, item_id)
    try:
        new_name = shopping_service.clean_name(name)[:100]
        if not new_name:
            raise service.PantryError(_("Bitte gib einen Namen ein."))
        code = _ean(ean)
        if code and code != item.ean:
            other = service.find_product(ctx.db, ctx.space.id, ean=code)
            if other is not None and other.id != item.id:
                raise service.PantryError(_("Die EAN gehört schon zu „%(name)s“.", name=other.name))
        values = {
            "name": new_name,
            "unit": unit.strip()[:20],
            "target": _number(target, _("Soll")),
            "group": group if group in service.GROUPS else "other",
            "unit_weight": _number(unit_weight, _("Inhalt je Stück")) or None,
            "ean": code,
        }
        if shop_id:  # list for buying it again (only offered with several lists)
            shop = shop_service.get_shop(ctx.db, ctx.space.id, int(shop_id) if shop_id.isdigit() else None)
            if shop is None:
                raise service.PantryError(_("Diese Einkaufsliste gibt es nicht (mehr)."))
            values["shop_id"] = shop.id
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("Vorrat „%(name)s“ bearbeitet", name=new_name[:60])) as act:
        act.updating(item)
        for key, value in values.items():
            setattr(item, key, value)
    return _respond(ctx, _("Gespeichert"))


@router.post("/pantry/{item_id}/store")
def store(
    ctx: PantryCtx,
    item_id: int,
    amount: NumberField = "1",
    best_before: DateField = "",
    location_id: NumberField = "",
):
    """Put a new batch into the pantry (own best-before date and place)."""
    item = _get_item(ctx, item_id)
    try:
        count = _number(amount, _("Menge")) or 0
        if count <= 0:
            raise service.PantryError(_("Bitte eine Menge größer als 0 angeben."))
        when, where = _date(best_before), _location_id(ctx, location_id)
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    with history.record(
        ctx.db, ctx.space.id, ctx.member.name,
        history.msg("„%(name)s“ eingelagert: %(amount)s", name=item.name[:60], amount=format_quantity(count, item.unit)),
    ) as act:
        service.store(ctx.db, act, item, count, when, where)
    return _respond(ctx, _("„%(name)s“ eingelagert: %(amount)s", name=item.name, amount=format_quantity(count, item.unit)))


@router.post("/pantry/{item_id}/take")
def take(ctx: PantryCtx, item_id: int, amount: NumberField = "1"):
    """Take out – first what expires first."""
    item = _get_item(ctx, item_id)
    try:
        count = _number(amount, _("Menge")) or 0
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    with history.record(
        ctx.db, ctx.space.id, ctx.member.name,
        history.msg("„%(name)s“ entnommen: %(amount)s", name=item.name[:60], amount=format_quantity(count, item.unit)),
    ) as act:
        taken, shop = service.take_and_restock(ctx.db, act, item, count, added_by=ctx.member.name)
    if shop is None:
        return _respond(ctx, _("„%(name)s“ entnommen: %(amount)s", name=item.name, amount=format_quantity(taken, item.unit)))
    return _respond(ctx, _taken_toast(item, taken, shop))


@router.post("/pantry/{item_id}/delete")
def delete(ctx: PantryCtx, item_id: int):
    item = _get_item(ctx, item_id)
    name = item.name
    with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("„%(name)s“ aus dem Vorrat entfernt", name=name[:60])) as act:
        service.delete_product(ctx.db, act, item)
    return _respond(ctx, _("„%(name)s“ entfernt", name=name[:40]))


@router.post("/pantry/{item_id}/shop")
def shop_missing(ctx: PantryCtx, item_id: int, shop_id: Annotated[int | None, Form()] = None):
    """Put the missing amount (target − stock) on the shopping list."""
    item = _get_item(ctx, item_id)
    missing = service.missing_amount(item)
    try:
        shop = shop_service.resolve_shop(ctx.db, ctx.space.id, shop_id)
    except shop_service.ShopError as exc:
        raise shopping_router.shop_error(exc) from exc
    with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("„%(name)s“ auf die Einkaufsliste gesetzt", name=item.name[:60])) as act:
        if shop_id and item.shop_id != shop.id:  # chosen explicitly: buy it there next time too
            act.updating(item)
            item.shop_id = shop.id
        shopping_service.add_item(
            ctx.db, act, ctx.space.id, item.name, missing or None, item.unit if missing else "",
            added_by=ctx.member.name, shop_id=shop.id,
        )  # fmt: skip
    text = format_quantity(missing, item.unit) + " " + item.name if missing else item.name
    return _respond(ctx, _("„%(name)s“ hinzugefügt", name=text.strip()))


# --- Batches -------------------------------------------------------------------------------------


@router.post("/pantry/batches/{batch_id}/edit")
def edit_batch(
    ctx: PantryCtx,
    batch_id: int,
    amount: NumberField = "",
    best_before: DateField = "",
    location_id: NumberField = "",
):
    batch = _get_batch(ctx, batch_id)
    item = batch.item
    try:
        count = _number(amount, _("Menge")) or 0
        when, where = _date(best_before), _location_id(ctx, location_id)
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("Vorrat „%(name)s“ bearbeitet", name=item.name[:60])) as act:
        if count <= 0:
            act.deleting(batch)
        else:
            act.updating(batch)
            batch.amount, batch.best_before, batch.location_id = count, when, where
        service.sync(ctx.db, act, item)
    return _respond(ctx, _("Gespeichert"))


@router.post("/pantry/batches/{batch_id}/delete")
def delete_batch(ctx: PantryCtx, batch_id: int):
    batch = _get_batch(ctx, batch_id)
    item = batch.item
    with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("Vorrat „%(name)s“ bearbeitet", name=item.name[:60])) as act:
        act.deleting(batch)
        service.sync(ctx.db, act, item)
    return _respond(ctx)


# --- Barcode -------------------------------------------------------------------------------------


@router.get("/pantry/scan")
def scan(ctx: PantryCtx, code: Annotated[str, Query(max_length=40)] = ""):
    """Result of a scanned (or typed) barcode: store/take for a known product, otherwise a prefilled form."""
    ean = service.normalize_ean(code)
    context = {"code": code.strip(), "ean": ean, "item": None, "product": None, "group_guess": "other"}
    if ean:
        item = service.find_product(ctx.db, ctx.space.id, ean=ean)
        context["item"] = item
        if item is None:
            product = product_lookup.lookup(ean)
            context["product"] = product
            if product:
                context["group_guess"] = service.guess_group(ctx.db, f"{product.name} {product.categories}")
    return render(
        ctx, "partials/pantry_scan.html",
        groups=service.GROUPS, locations=service.locations_of(ctx.db, ctx.space.id), **context,
    )  # fmt: skip


# --- Storage locations ---------------------------------------------------------------------------


@router.post("/pantry/locations")
def add_location(ctx: PantryCtx, name: Annotated[str, Form(max_length=100)]):
    try:
        with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("Lagerplatz „%(name)s“ angelegt", name=name.strip()[:50])) as act:
            service.add_location(ctx.db, act, ctx.space.id, name)
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    return _respond(ctx, _("Gespeichert"))


@router.post("/pantry/locations/{location_id}/rename")
def rename_location(ctx: PantryCtx, location_id: int, name: Annotated[str, Form(max_length=100)]):
    location = _get_location(ctx, location_id)
    try:
        with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("Lagerplatz „%(name)s“ umbenannt", name=location.name[:50])) as act:
            service.rename_location(ctx.db, act, location, name)
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    return _respond(ctx, _("Gespeichert"))


@router.post("/pantry/locations/{location_id}/move")
def move_location(ctx: PantryCtx, location_id: int, direction: Annotated[str, Form(pattern="^(up|down)$")]):
    location = _get_location(ctx, location_id)
    with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("Lagerplätze umsortiert")) as act:
        service.move_location(ctx.db, act, location, direction)
    return _respond(ctx)


@router.post("/pantry/locations/{location_id}/delete")
def delete_location(ctx: PantryCtx, location_id: int):
    location = _get_location(ctx, location_id)
    name = location.name
    with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("Lagerplatz „%(name)s“ gelöscht", name=name[:50])) as act:
        service.delete_location(ctx.db, act, location)
    return _respond(ctx, _("„%(name)s“ entfernt", name=name[:40]))


# --- Settings ------------------------------------------------------------------------------------


@router.post("/pantry/settings")
def settings(ctx: PantryCtx, persons: NumberField = "", days: NumberField = ""):
    try:
        count = _number(persons, _("Personen"))
        n_days = _number(days, _("Tage"))
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    ctx.space.pantry_persons = min(int(count), service.MAX_PERSONS) if count else None
    ctx.space.pantry_days = min(int(n_days), service.MAX_DAYS) if n_days else None
    ctx.db.commit()
    return _respond(ctx, _("Gespeichert"))


# --- Shopping list hint --------------------------------------------------------------------------


def stock_hints(ctx: Ctx, names: list[tuple[int, str]]) -> dict[int, str]:
    """For the shopping list: which items are already in the pantry (id -> „2 kg“)."""
    if not features.has(ctx.space, features.PANTRY):
        return {}
    items = service.items_of(ctx.db, ctx.space.id)
    hints = {}
    for key, name in names:
        found = service.in_stock(items, name)
        if found:
            hints[key] = ", ".join(format_quantity(i.amount, i.unit) or i.name for i in found[:2])
    return hints


def stock_toast(ctx: Ctx, name: str) -> str | None:
    hint = stock_hints(ctx, [(0, name)]).get(0)
    return _("Schon im Vorrat: %(stock)s", stock=hint) if hint else None

