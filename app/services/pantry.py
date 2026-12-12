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
from app.models import Member, Space, StockItem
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


# --- Stock ---------------------------------------------------------------------------------------


def items_of(db: Session, space_id: int) -> list[StockItem]:
    return list(db.scalars(select(StockItem).where(StockItem.space_id == space_id)))


def sorted_items(items: list[StockItem]) -> list[StockItem]:
    return sorted(items, key=lambda i: i.name.casefold())


class PantryError(Exception):
    pass


def add_item(
    db: Session,
    act: Action,
    space_id: int,
    name: str,
    amount: float | None,
    unit: str,
    target: float | None = None,
    group: str | None = None,
) -> tuple[StockItem, bool]:
    """Adds a product or increases the amount of the same product (same name and unit). Returns (item, merged?)."""
    name = clean_name(name)[:100]
    unit = unit.strip()[:20]
    if not name:
        from app.i18n import _

        raise PantryError(_("Bitte gib einen Namen ein."))
    for item in items_of(db, space_id):
        if item.name.casefold() == name.casefold() and item.unit.casefold() == unit.casefold():
            act.updating(item)
            item.amount = (item.amount or 0) + (amount if amount is not None else 1)
            if target is not None:
                item.target = target
            if group in GROUPS:
                item.group = group
            return item, True
    if len(items_of(db, space_id)) >= MAX_ITEMS:
        from app.i18n import _

        raise PantryError(_("Höchstens %(max)s Produkte im Vorrat.", max=MAX_ITEMS))
    item = StockItem(
        space_id=space_id,
        name=name,
        amount=amount if amount is not None else 1,
        unit=unit,
        target=target,
        group=group if group in GROUPS else guess_group(db, name),
    )
    db.add(item)
    db.flush()
    act.created(item)
    return item, False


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
    expiring: list[StockItem]
    expired: list[StockItem]

    @property
    def groups_short(self) -> list[GroupStatus]:
        return [g for g in self.groups if not g.ok]

    @property
    def alert_count(self) -> int:
        return len(self.below_target) + len(self.groups_short) + len(self.expired)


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
    soon = today + timedelta(days=EXPIRY_WARNING_DAYS)
    dated = sorted((i for i in items if i.best_before and (i.amount or 0) > 0), key=lambda i: i.best_before)
    return Overview(
        persons=count,
        days=n_days,
        groups=groups,
        below_target=sorted_items([i for i in items if is_below_target(i)]),
        expiring=[i for i in dated if today <= i.best_before <= soon],
        expired=[i for i in dated if i.best_before < today],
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
