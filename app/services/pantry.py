"""Pantry (stock) and emergency supply.

Every product has a current amount and optionally a target amount ("Soll") in the same unit.
On top of that, the emergency supply compares the stock per food group with the recommendation of
the German Federal Office of Civil Protection (BBK, "Ratgeber für Notfallvorsorge"): amounts per
person for 10 days, scaled to the household's number of people and days.
"""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.i18n import N_
from app.models import Member, Space, StockBatch, StockItem, StorageLocation
from app.services import shopping as shopping_service
from app.services import shops as shop_service
from app.services.history import Action
from app.services.shopping import _stem_key, clean_name, guess_category

DEFAULT_DAYS = 10
MAX_PERSONS = 30
MAX_DAYS = 365
EXPIRY_WARNING_DAYS = 30
MAX_ITEMS = 500


@dataclass(frozen=True)
class FoodGroup:
    key: str
    label: str  # German source text
    per_person: float | None  # recommended amount per person for 10 days (kg or l); None: no recommendation
    base_unit: str  # "kg" or "l"
    examples: str


# BBK recommendation for one person and 10 days (about 2,200 kcal per day)
GROUPS: dict[str, FoodGroup] = {
    g.key: g
    for g in [
        FoodGroup("drinks", N_("Getränke"), 20.0, "l", N_("Wasser, Saft")),
        FoodGroup("grains", N_("Getreide, Brot, Kartoffeln, Nudeln, Reis"), 3.5, "kg", N_("Reis, Nudeln, Haferflocken, Knäckebrot")),
        FoodGroup("vegetables", N_("Gemüse & Hülsenfrüchte"), 4.0, "kg", N_("Bohnen, Linsen, Erbsen, Mais (in Dosen oder Gläsern)")),
        FoodGroup("fruit", N_("Obst & Nüsse"), 2.5, "kg", N_("Obstkonserven, Trockenobst, Nüsse")),
        FoodGroup("dairy", N_("Milch & Milchprodukte"), 2.6, "kg", N_("H-Milch, Hartkäse, Milchpulver")),
        FoodGroup("protein", N_("Fisch, Fleisch, Eier"), 1.5, "kg", N_("Thunfisch, Fleischkonserven, Eipulver")),
        FoodGroup("fats", N_("Fette & Öle"), 0.357, "kg", N_("Speiseöl, Butterschmalz")),
        FoodGroup("other", N_("Sonstiges"), None, "kg", N_("Zucker, Honig, Salz, Fertiggerichte, Brühe")),
    ]
}  # fmt: skip

# unit (lower case) -> factor to kg or l
_METRIC = {"mg": 0.000001, "g": 0.001, "gr": 0.001, "kg": 1.0, "ml": 0.001, "cl": 0.01, "dl": 0.1, "l": 1.0, "liter": 1.0}

_GROUP_WORDS = [
    ("drinks", r"wasser|saft|schorle|tee\b|limo|cola|getränk|sprudel|water|juice|eau|jus|agua|zumo"),
    ("fats", r"\böl\b|öl$|speiseöl|olivenöl|rapsöl|butter|schmalz|margarine|\bfett|\boil\b|huile|aceite"),
    ("dairy", r"milch|käse|joghurt|quark|sahne|milk|cheese|lait|fromage|leche|queso"),
    ("protein", r"thunfisch|fisch|fleisch|wurst|schinken|eier|\bei\b|eipulver|sardine|makrele|hering|lachs|corned|tuna|fish|meat|egg|thon|viande|oeuf|œuf|atún|carne|huevo"),
    ("fruit", r"obst|pfirsich|ananas|apfel|äpfel|birne|mandarine|kirsch|rosine|trocken|dattel|feige|aprikose|nüss|nuss|mandel|cashew|banane|fruit|fruta|nuts?\b|noix"),
    ("vegetables", r"bohne|linse|erbse|kichererbse|mais|tomate|gemüse|karotte|möhre|rotkohl|sauerkraut|gurke|pilz|champignon|spinat|bean|lentil|pea|vegetable|légume|haricot|verdura|judía|lenteja"),
    ("grains", r"reis|nudel|pasta|spaghetti|mehl|hafer|flocken|müsli|brot|knäcke|zwieback|kartoffel|grieß|couscous|bulgur|quinoa|rice|flour|oat|bread|potato|riz|farine|pain|arroz|harina|pan\b"),
]
_CATEGORY_GROUPS = {
    "Getränke": "drinks",
    "Brot & Backwaren": "grains",
    "Milch, Käse & Eier": "dairy",
    "Fleisch, Fisch & Wurst": "protein",
}


def guess_group(db: Session, name: str) -> str:
    """Food group from the name (keywords), otherwise from the shopping category."""
    lowered = name.casefold()
    for key, pattern in _GROUP_WORDS:
        if re.search(pattern, lowered):
            return key
    return _CATEGORY_GROUPS.get(guess_category(db, name), "other")


def base_amount(item: StockItem) -> float | None:
    """Amount in kg or l (for the emergency supply); None if it can't be determined (e.g. „3 Dosen“ without content)."""
    factor = _METRIC.get((item.unit or "").casefold().rstrip("."))
    if factor is not None:
        return (item.amount or 0) * factor
    if item.unit_weight:
        return (item.amount or 0) * item.unit_weight / 1000
    return None


def is_below_target(item: StockItem) -> bool:
    return item.target is not None and (item.amount or 0) < item.target


def missing_amount(item: StockItem) -> float:
    return max(0.0, (item.target or 0) - (item.amount or 0))


def step(item: StockItem) -> float:
    """Step of the −/+ buttons: 100 for g and ml, otherwise 1."""
    return 100.0 if (item.unit or "").casefold() in ("g", "gr", "ml") else 1.0


# --- Household settings --------------------------------------------------------------------------


def persons(db: Session, space: Space) -> int:
    if space.pantry_persons:
        return space.pantry_persons
    count = len(db.scalars(select(Member.id).where(Member.space_id == space.id)).all())
    return max(1, count)


def days(space: Space) -> int:
    return space.pantry_days or DEFAULT_DAYS


# --- Stock: products and batches ----------------------------------------------------------------
# A product (StockItem) has batches (StockBatch): an amount at one storage location with one best-before
# date. The product's amount and best_before are the sum and the earliest date of its batches.


class PantryError(Exception):
    pass


def items_of(db: Session, space_id: int) -> list[StockItem]:
    return list(db.scalars(select(StockItem).where(StockItem.space_id == space_id)))


def sorted_items(items: list[StockItem]) -> list[StockItem]:
    return sorted(items, key=lambda i: i.name.casefold())


def batches_of(db: Session, item: StockItem) -> list[StockBatch]:
    """Batches of a product, the ones expiring first first (without date at the end)."""
    batches = db.scalars(select(StockBatch).where(StockBatch.item_id == item.id)).all()
    return sorted(batches, key=_fifo_key)


def _fifo_key(batch: StockBatch):
    return (batch.best_before is None, batch.best_before or date.max, batch.id or 0)


def all_batches(db: Session, space_id: int) -> list[StockBatch]:
    return list(db.scalars(select(StockBatch).where(StockBatch.space_id == space_id)))


def sync(db: Session, act: Action, item: StockItem) -> None:
    """Product amount = sum of the batches, best_before = earliest date of a batch that is not empty."""
    db.flush()
    batches = [b for b in batches_of(db, item) if (b.amount or 0) > 0]
    amount = sum(b.amount for b in batches)
    dated = [b.best_before for b in batches if b.best_before]
    best_before = min(dated) if dated else None
    if item.amount != amount or item.best_before != best_before:
        act.updating(item)
        item.amount = amount
        item.best_before = best_before


def migrate_batches(db: Session) -> int:
    """One-time: products from before batches existed get one batch with their amount and date."""
    with_batches = select(StockBatch.item_id)
    created = 0
    for item in db.scalars(select(StockItem).where(StockItem.amount > 0, StockItem.id.not_in(with_batches))):
        db.add(StockBatch(space_id=item.space_id, item_id=item.id, amount=item.amount, best_before=item.best_before))
        created += 1
    if created:
        db.commit()
    return created


def find_product(db: Session, space_id: int, name: str = "", unit: str = "", ean: str | None = None) -> StockItem | None:
    items = items_of(db, space_id)
    if ean:
        for item in items:
            if item.ean == ean:
                return item
    name = clean_name(name).casefold()
    for item in items:
        if name and item.name.casefold() == name and item.unit.casefold() == unit.strip().casefold():
            return item
    return None


def create_product(
    db: Session,
    act: Action,
    space_id: int,
    name: str,
    unit: str = "",
    target: float | None = None,
    group: str | None = None,
    unit_weight: float | None = None,
    ean: str | None = None,
) -> StockItem:
    from app.i18n import _

    name = clean_name(name)[:100]
    if not name:
        raise PantryError(_("Bitte gib einen Namen ein."))
    if len(items_of(db, space_id)) >= MAX_ITEMS:
        raise PantryError(_("Höchstens %(max)s Produkte im Vorrat.", max=MAX_ITEMS))
    item = StockItem(
        space_id=space_id,
        name=name,
        amount=0,
        unit=unit.strip()[:20],
        target=target,
        group=group if group in GROUPS else guess_group(db, name),
        unit_weight=unit_weight or None,
        ean=ean or None,
    )
    db.add(item)
    db.flush()
    act.created(item)
    return item


def store(
    db: Session,
    act: Action,
    item: StockItem,
    amount: float,
    best_before: date | None = None,
    location_id: int | None = None,
) -> StockBatch | None:
    """Put an amount into the pantry. Same place and same date → the existing batch grows."""
    if amount <= 0:
        return None
    for batch in batches_of(db, item):
        if batch.location_id == location_id and batch.best_before == best_before:
            act.updating(batch)
            batch.amount = (batch.amount or 0) + amount
            sync(db, act, item)
            return batch
    batch = StockBatch(
        space_id=item.space_id, item_id=item.id, location_id=location_id, amount=amount, best_before=best_before
    )
    db.add(batch)
    db.flush()
    act.created(batch)
    sync(db, act, item)
    return batch


def take(db: Session, act: Action, item: StockItem, amount: float, location_id: int | None = -1) -> float:
    """Take an amount out – first from the batch expiring first (FIFO). Empty batches disappear.

    With `location_id` (other than -1) only from that place. Returns the amount actually taken.
    """
    left = amount
    for batch in batches_of(db, item):
        if left <= 0:
            break
        if location_id != -1 and batch.location_id != location_id:
            continue
        part = min(left, batch.amount or 0)
        left -= part
        if part >= (batch.amount or 0):
            act.deleting(batch)
        else:
            act.updating(batch)
            batch.amount -= part
    sync(db, act, item)
    return amount - left


def add_item(
    db: Session,
    act: Action,
    space_id: int,
    name: str,
    amount: float | None,
    unit: str,
    target: float | None = None,
    group: str | None = None,
    best_before: date | None = None,
    location_id: int | None = None,
    ean: str | None = None,
    unit_weight: float | None = None,
) -> tuple[StockItem, bool]:
    """Store a product: the existing one (same EAN, or same name and unit) or a new one. Returns (item, existed?)."""
    item = find_product(db, space_id, name, unit, ean)
    existed = item is not None
    if item is None:
        item = create_product(db, act, space_id, name, unit, target, group, unit_weight, ean)
    else:
        changes = {
            "target": target if target is not None else item.target,
            "group": group if group in GROUPS else item.group,
            "ean": item.ean or ean or None,
            "unit_weight": item.unit_weight or unit_weight or None,
        }
        if any(getattr(item, k) != v for k, v in changes.items()):
            act.updating(item)
            for key, value in changes.items():
                setattr(item, key, value)
    store(db, act, item, amount if amount is not None else 1, best_before, location_id)
    return item, existed


def restock_shop(db: Session, item: StockItem):
    """The list where the product is bought again: its own one, otherwise the first list."""
    return shop_service.get_shop(db, item.space_id, item.shop_id) or shop_service.shops_of(db, item.space_id)[0]


def put_on_shopping_list(db: Session, act: Action, item: StockItem, amount: float, added_by: str | None):
    """After taking something out: put the taken amount on the shopping list (merges with an open entry).

    Returns the list (shop) it went to.
    """
    shop = restock_shop(db, item)
    shopping_service.add_item(
        db, act, item.space_id, item.name, amount or None, item.unit if amount else "",
        added_by=added_by, shop_id=shop.id,
    )  # fmt: skip
    return shop


def take_and_restock(
    db: Session, act: Action, item: StockItem, amount: float, location_id: int | None = -1, added_by: str | None = None
):
    """Take out (FIFO) and put what was taken on the shopping list. Returns (taken amount, shop or None)."""
    taken = take(db, act, item, amount, location_id)
    shop = put_on_shopping_list(db, act, item, taken, added_by) if taken > 0 else None
    return taken, shop


def delete_product(db: Session, act: Action, item: StockItem) -> None:
    for batch in batches_of(db, item):
        act.deleting(batch)
    db.flush()
    act.deleting(item)


# --- Storage locations ---------------------------------------------------------------------------

MAX_LOCATIONS = 20


def locations_of(db: Session, space_id: int) -> list[StorageLocation]:
    return list(
        db.scalars(
            select(StorageLocation)
            .where(StorageLocation.space_id == space_id)
            .order_by(StorageLocation.position, StorageLocation.id)
        )
    )


def _location_name(db: Session, space_id: int, name: str, exclude_id: int | None = None) -> str:
    from app.i18n import _

    name = re.sub(r"\s+", " ", name or "").strip()
    if not name:
        raise PantryError(_("Bitte gib einen Namen ein."))
    if len(name) > 50:
        raise PantryError(_("Der Name ist zu lang (höchstens %(max)s Zeichen).", max=50))
    for location in locations_of(db, space_id):
        if location.id != exclude_id and location.name.casefold() == name.casefold():
            raise PantryError(_("Den Lagerplatz „%(name)s“ gibt es schon.", name=name))
    return name


def add_location(db: Session, act: Action, space_id: int, name: str) -> StorageLocation:
    from app.i18n import _

    existing = locations_of(db, space_id)
    if len(existing) >= MAX_LOCATIONS:
        raise PantryError(_("Höchstens %(max)s Lagerplätze möglich.", max=MAX_LOCATIONS))
    location = StorageLocation(
        space_id=space_id,
        name=_location_name(db, space_id, name),
        position=max((loc.position for loc in existing), default=-1) + 1,
    )
    db.add(location)
    db.flush()
    act.created(location)
    return location


def rename_location(db: Session, act: Action, location: StorageLocation, name: str) -> None:
    name = _location_name(db, location.space_id, name, exclude_id=location.id)
    if name != location.name:
        act.updating(location)
        location.name = name


def move_location(db: Session, act: Action, location: StorageLocation, direction: str) -> None:
    locations = locations_of(db, location.space_id)
    index = next(i for i, loc in enumerate(locations) if loc.id == location.id)
    target = index - 1 if direction == "up" else index + 1
    if not 0 <= target < len(locations):
        return
    locations[index], locations[target] = locations[target], locations[index]
    for position, loc in enumerate(locations):
        if loc.position != position:
            act.updating(loc)
            loc.position = position


def delete_location(db: Session, act: Action, location: StorageLocation) -> int:
    """Deletes a place; its batches stay in stock without a place. Returns their number."""
    batches = db.scalars(select(StockBatch).where(StockBatch.location_id == location.id)).all()
    for batch in batches:
        act.updating(batch)
        batch.location_id = None
    db.flush()
    act.deleting(location)
    return len(batches)


# --- Barcodes (EAN/GTIN) -------------------------------------------------------------------------


def normalize_ean(raw: str) -> str | None:
    """EAN-8, UPC-A (12), EAN-13 or GTIN-14 with valid check digit; None otherwise.

    UPC-A becomes EAN-13 (leading 0), so the same pack is found whichever way a scanner reports it.
    """
    code = re.sub(r"[\s-]", "", raw or "")
    if not code.isdigit() or len(code) not in (8, 12, 13, 14):
        return None
    digits = [int(c) for c in code]
    body, check = digits[:-1], digits[-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    if (10 - total % 10) % 10 != check:
        return None
    return "0" + code if len(code) == 12 else code


# --- Comparison and warnings ---------------------------------------------------------------------


@dataclass
class GroupStatus:
    group: FoodGroup
    required: float | None  # kg/l for the household and the configured days; None: no recommendation
    current: float  # counted kg/l
    days: int
    items: list[StockItem] = field(default_factory=list)
    uncounted: list[StockItem] = field(default_factory=list)  # amount without weight („3 Dosen“)

    @property
    def ok(self) -> bool:
        return self.required is None or self.current >= self.required - 1e-9

    @property
    def percent(self) -> int:
        if not self.required:
            return 100
        return min(100, round(self.current / self.required * 100))

    @property
    def days_covered(self) -> float | None:
        """For how many days the stock of this group lasts the household (by the recommendation)."""
        if not self.required:
            return None
        return self.current / (self.required / self.days)


@dataclass
class Overview:
    persons: int
    days: int
    groups: list[GroupStatus]
    below_target: list[StockItem]
    expiring: list[StockBatch]  # within EXPIRY_WARNING_DAYS
    expired: list[StockBatch]
    upcoming: list[StockBatch]  # the next batches to reach their best-before date
    batches: dict[int, list[StockBatch]] = field(default_factory=dict)  # item id -> batches (FIFO order)

    @property
    def groups_short(self) -> list[GroupStatus]:
        return [g for g in self.groups if not g.ok]

    @property
    def alert_count(self) -> int:
        return len(self.below_target) + len(self.groups_short) + len(self.expired)


UPCOMING_LIMIT = 8


def overview(db: Session, space: Space, today: date) -> Overview:
    items = items_of(db, space.id)
    count, n_days = persons(db, space), days(space)
    groups = []
    for group in GROUPS.values():
        members = [i for i in items if (i.group if i.group in GROUPS else "other") == group.key]
        counted = [(i, base_amount(i)) for i in members]
        required = group.per_person * count * n_days / DEFAULT_DAYS if group.per_person else None
        status = GroupStatus(
            group=group,
            required=required,
            current=sum(v for _, v in counted if v),
            days=n_days,
            items=sorted_items(members),
            uncounted=[i for i, v in counted if v is None and (i.amount or 0) > 0],
        )
        groups.append(status)
    batches: dict[int, list[StockBatch]] = {}
    for batch in sorted(all_batches(db, space.id), key=_fifo_key):
        batches.setdefault(batch.item_id, []).append(batch)
    soon = today + timedelta(days=EXPIRY_WARNING_DAYS)
    dated = sorted(
        (b for bs in batches.values() for b in bs if b.best_before and (b.amount or 0) > 0), key=_fifo_key
    )
    return Overview(
        persons=count,
        days=n_days,
        groups=groups,
        below_target=sorted_items([i for i in items if is_below_target(i)]),
        expiring=[b for b in dated if today <= b.best_before <= soon],
        expired=[b for b in dated if b.best_before < today],
        upcoming=[b for b in dated if b.best_before >= today][:UPCOMING_LIMIT],
        batches=batches,
    )


def alert_count(db: Session, space: Space, today: date) -> int:
    return overview(db, space, today).alert_count


# --- Shopping list hint --------------------------------------------------------------------------


def _words(name: str) -> set[str]:
    return set(_stem_key(name).split())


def in_stock(items: list[StockItem], name: str) -> list[StockItem]:
    """Products in stock (amount > 0) that match an item name: same stem („Karotten“ = „Karotte“)
    or all words of the shorter name contained in the longer one („Linsen“ ~ „rote Linsen“)."""
    wanted = _words(name)
    if not wanted:
        return []
    found = []
    for item in items:
        if (item.amount or 0) <= 0:
            continue
        have = _words(item.name)
        if have and (wanted <= have or have <= wanted):
            found.append(item)
    return found
