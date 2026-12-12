"""Pantry (stock) and emergency supply – only for households with the feature flag „pantry“."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException
from app.config import today
from app.i18n import _
from app.models import StockItem
from app.routers import shopping as shopping_router
from app.services import features, history
from app.services import pantry as service
from app.services import shopping as shopping_service
from app.services import shops as shop_service
from app.services.ingredients import format_quantity, parse_line
from app.web import Ctx, get_ctx, redirect, render

router = APIRouter(prefix="/s/{token}")

NumberField = Annotated[str, Form(max_length=20)]
MAX_AMOUNT = 1_000_000


def pantry_ctx(ctx: Annotated[Ctx, Depends(get_ctx)]) -> Ctx:
    if not features.has(ctx.space, features.PANTRY):
        raise HTTPException(404, "Nicht gefunden")  # area invisible without the feature flag
    return ctx


PantryCtx = Annotated[Ctx, Depends(pantry_ctx)]


def _number(raw: str, label: str, allow_empty: bool = True) -> float | None:
    raw = (raw or "").strip().replace(",", ".")
    if not raw:
        if allow_empty:
            return None
        raise service.PantryError(_("%(label)s fehlt.", label=label))
    try:
        value = float(raw)
    except ValueError as exc:
        raise service.PantryError(_("%(label)s muss eine Zahl sein.", label=label)) from exc
    if not 0 <= value <= MAX_AMOUNT:
        raise service.PantryError(_("%(label)s muss eine Zahl sein.", label=label))
    return value


def _context(ctx: Ctx, error: str | None = None) -> dict:
    view = service.overview(ctx.db, ctx.space, today())
    return {
        "view": view,
        "groups": service.GROUPS,
        "shops": shop_service.shops_of(ctx.db, ctx.space.id),
        "error": error,
        "step": service.step,
        "base_amount": service.base_amount,
        "soon_limit": service.EXPIRY_WARNING_DAYS,
    }


def _respond(ctx: Ctx, toast: str | None = None, error: str | None = None):
    status = 400 if error else 200
    if ctx.is_partial:
        return render(ctx, "partials/pantry_body.html", status_code=status, toast=toast, **_context(ctx, error))
    if error:
        return render(ctx, "pantry.html", status_code=status, **_context(ctx, error))
    return redirect(f"{ctx.base}/pantry")


def _get_item(ctx: Ctx, item_id: int) -> StockItem:
    item = ctx.db.get(StockItem, item_id)
    if item is None or item.space_id != ctx.space.id:
        raise HTTPException(404, "Produkt nicht gefunden")
    return item


@router.get("/pantry")
def pantry_page(ctx: PantryCtx):
    return render(ctx, "pantry.html", **_context(ctx))


@router.post("/pantry/add")
def add(
    ctx: PantryCtx,
    name: Annotated[str, Form(max_length=120)],
    target: NumberField = "",
    group: Annotated[str, Form(max_length=20)] = "",
):
    amount, unit, clean = parse_line(name)
    try:
        wanted = _number(target, _("Soll"))
        with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("„%(name)s“ in den Vorrat aufgenommen", name=clean[:60])) as act:
            item, merged = service.add_item(ctx.db, act, ctx.space.id, clean, amount, unit, wanted, group or None)
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    stock = format_quantity(item.amount, item.unit)
    return _respond(ctx, _("Vorrat „%(name)s“: %(amount)s", name=item.name, amount=stock))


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


@router.post("/pantry/{item_id}/adjust")
def adjust(ctx: PantryCtx, item_id: int, direction: Annotated[str, Form(pattern="^(up|down)$")]):
    """−/+ buttons: take something out of the pantry or put something in."""
    item = _get_item(ctx, item_id)
    delta = service.step(item) * (1 if direction == "up" else -1)
    new_amount = max(0.0, (item.amount or 0) + delta)
    if new_amount != item.amount:
        with history.record(
            ctx.db, ctx.space.id, ctx.member.name,
            history.msg("Vorrat „%(name)s“ auf %(amount)s geändert", name=item.name[:60], amount=format_quantity(new_amount, item.unit)),
        ) as act:
            act.updating(item)
            item.amount = new_amount
    return _respond(ctx)


@router.post("/pantry/{item_id}/edit")
def edit(
    ctx: PantryCtx,
    item_id: int,
    name: Annotated[str, Form(max_length=120)],
    amount: NumberField = "",
    unit: Annotated[str, Form(max_length=20)] = "",
    target: NumberField = "",
    group: Annotated[str, Form(max_length=20)] = "other",
    unit_weight: NumberField = "",
    best_before: Annotated[str, Form(max_length=10)] = "",
):
    item = _get_item(ctx, item_id)
    try:
        new_name = shopping_service.clean_name(name)[:100]
        if not new_name:
            raise service.PantryError(_("Bitte gib einen Namen ein."))
        values = {
            "name": new_name,
            "amount": _number(amount, _("Menge")) or 0.0,
            "unit": unit.strip()[:20],
            "target": _number(target, _("Soll")),
            "group": group if group in service.GROUPS else "other",
            "unit_weight": _number(unit_weight, _("Inhalt je Stück")) or None,
            "best_before": _date(best_before),
        }
    except service.PantryError as exc:
        return _respond(ctx, error=str(exc))
    with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("Vorrat „%(name)s“ bearbeitet", name=new_name[:60])) as act:
        act.updating(item)
        for key, value in values.items():
            setattr(item, key, value)
    return _respond(ctx, _("Gespeichert"))


def _date(raw: str) -> date | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise service.PantryError(_("Bitte ein gültiges Datum angeben.")) from exc


@router.post("/pantry/{item_id}/delete")
def delete(ctx: PantryCtx, item_id: int):
    item = _get_item(ctx, item_id)
    name = item.name
    with history.record(ctx.db, ctx.space.id, ctx.member.name, history.msg("„%(name)s“ aus dem Vorrat entfernt", name=name[:60])) as act:
        act.deleting(item)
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
        shopping_service.add_item(
            ctx.db, act, ctx.space.id, item.name, missing or None, item.unit if missing else "",
            added_by=ctx.member.name, shop_id=shop.id,
        )
    text = format_quantity(missing, item.unit) + " " + item.name if missing else item.name
    return _respond(ctx, _("„%(name)s“ hinzugefügt", name=text.strip()))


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

