// Mampfplan – Client-Logik. Kein Inline-JS wegen der Content-Security-Policy.
// Enthält: kleine Helfer, Drag & Drop, Offline-Warteschlange mit Synchronisation, Display-Sperre, Service Worker.
"use strict";

/* ------------------------------------------------------------------ Hilfsfunktionen */

const base = () => document.body.dataset.base || "";
const csrfToken = () => {
  try {
    return JSON.parse(document.body.getAttribute("hx-headers") || "{}")["X-CSRF-Token"] || "";
  } catch {
    return "";
  }
};

// Übersetzungen: base.html legt sie als JSON-Datenblock ab (kein Inline-Skript wegen der CSP).
const TEXTS = (() => {
  try {
    return JSON.parse(document.getElementById("i18n")?.textContent || "{}");
  } catch {
    return {};
  }
})();
function t(msgid, vars = {}) {
  return (TEXTS[msgid] || msgid).replace(/%\((\w+)\)s/g, (_, key) => String(vars[key] ?? ""));
}

function showToast(text) {
  const slot = document.getElementById("toast");
  if (!slot) return;
  slot.replaceChildren();
  const div = document.createElement("div");
  div.className = "toast";
  div.textContent = text;
  slot.appendChild(div);
}

const listEl = () => document.getElementById("shopping-list");

/* ------------------------------------------------------------------ Klick-Helfer */

document.addEventListener("click", (event) => {
  const allBtn = event.target.closest("[data-check-all]");
  if (allBtn) {
    const boxes = document.querySelectorAll(`${allBtn.dataset.checkAll} input[type=checkbox]`);
    const everythingChecked = [...boxes].every((box) => box.checked);
    boxes.forEach((box) => (box.checked = !everythingChecked));
    allBtn.textContent = everythingChecked ? t("Alle wählen") : t("Keine wählen");
  }
  const copyBtn = event.target.closest("[data-copy]");
  if (copyBtn) {
    const text = document.querySelector(copyBtn.dataset.copy)?.textContent.trim();
    if (text && navigator.clipboard) {
      navigator.clipboard.writeText(text).then(() => {
        const old = copyBtn.textContent;
        copyBtn.textContent = t("Kopiert ✓");
        setTimeout(() => (copyBtn.textContent = old), 1500);
      });
    }
  }
  if (event.target.closest("[data-reload]")) location.reload();
});

// Sicherheitsabfrage für Formulare mit data-confirm
document.addEventListener(
  "submit",
  (event) => {
    const message = event.target.dataset?.confirm;
    if (message && !window.confirm(message)) {
      event.preventDefault();
      event.stopPropagation();
    }
  },
  true
);

// Formulare mit data-reset-on-success nach erfolgreichem HTMX-Request leeren.
// Die gewählte Einkaufsliste (Radio-Buttons) bleibt stehen – wer mehrere Artikel für denselben Laden einträgt,
// muss nicht jedes Mal neu wählen.
document.addEventListener("htmx:afterRequest", (event) => {
  const el = event.detail.elt;
  if (el?.matches?.("[data-reset-on-success]") && event.detail.successful) {
    const chosen = [...el.querySelectorAll("input[type=radio]:checked")];
    el.reset();
    chosen.forEach((radio) => (radio.checked = true));
  }
});

// Aufklappmenüs (Artikel auf andere Liste, Rezept auf anderen Tag …) schließen, sobald man daneben tippt
document.addEventListener("click", (event) => {
  document.querySelectorAll("details.move-menu[open]").forEach((menu) => {
    if (!menu.contains(event.target)) menu.open = false;
  });
  // nach Auswahl eines Menüeintrags schließen
  const choice = event.target.closest(".move-menu .menu-item");
  if (choice) choice.closest("details").open = false;
});

/* ------------------------------------------------------------------ Einkaufslisten ein-/ausklappen */
// Welche Listen (Läden) eingeklappt sind, merkt sich das Gerät in einem Cookie – der Server rendert sie
// dann gleich eingeklappt (kein Aufblitzen nach dem Neuladen der Liste).

document.addEventListener(
  "toggle",
  (event) => {
    const details = event.target;
    if (!details.matches?.("details.shop-list")) return;
    const list = details.closest("#shopping-list");
    const cookie = list?.dataset.closedCookie;
    if (!cookie) return;
    const closed = [...list.querySelectorAll("details.shop-list:not([open])")].map((d) => d.dataset.shop);
    const path = base() || "/";
    document.cookie = `${cookie}=${closed.join(".")}; path=${path}; max-age=31536000; samesite=lax`;
  },
  true
);

/* ------------------------------------------------------------------ Vorrat: Bereiche ein-/ausklappen */
// Wie bei den Einkaufslisten: eingeklappte Bereiche (Ablaufend, Hinweise, Notvorrat) merkt sich das Gerät in
// einem Cookie, der Server rendert sie gleich eingeklappt – auch nach jedem HTMX-Austausch von #pantry.

document.addEventListener(
  "toggle",
  (event) => {
    const details = event.target;
    if (!details.matches?.("details.pantry-section")) return;
    const root = details.closest("#pantry");
    const cookie = root?.dataset.sectionsCookie;
    if (!cookie) return;
    const closed = [...root.querySelectorAll("details.pantry-section:not([open])")].map((d) => d.dataset.section);
    const path = base() || "/";
    document.cookie = `${cookie}=${closed.join(".")}; path=${path}; max-age=31536000; samesite=lax`;
  },
  true
);

/* ------------------------------------------------------------------ Offline-Warteschlange */
// Abhaken und Umsortieren funktionieren auch ohne Verbindung: Die Aktion wird lokal gemerkt
// (localStorage) und später der Reihe nach an den Server geschickt. Die Server-Endpunkte sind
// idempotent (Abhaken setzt einen Zustand, Sortieren setzt eine Reihenfolge) – doppeltes Senden schadet nicht.

const QUEUE_KEY = "mampfplan.queue";
const QUEUEABLE = /\/shopping\/(?:\d+\/toggle|\d+\/move|reorder|categories\/order)$/;
const TOGGLE = /\/shopping\/(\d+)\/toggle$/;
const MOVE = /\/shopping\/(\d+)\/move$/;

function loadQueue() {
  try {
    return JSON.parse(localStorage.getItem(QUEUE_KEY) || "[]");
  } catch {
    return [];
  }
}

function saveQueue(queue) {
  try {
    localStorage.setItem(QUEUE_KEY, JSON.stringify(queue));
  } catch {
    /* Speicher voll/gesperrt: dann geht die Aktion eben verloren */
  }
}

const pairValue = (pairs, key) => pairs.find(([k]) => k === key)?.[1];

function queueKey(entry) {
  const category = pairValue(entry.pairs, "category") || "";
  const shop = pairValue(entry.pairs, "shop_id") || "";
  return `${entry.path}|${shop}|${category}`;
}

function enqueue(entry) {
  const key = queueKey(entry);
  // Gleiche Aktion (z. B. mehrmals dasselbe Häkchen) → nur der letzte Stand zählt.
  const queue = loadQueue().filter((e) => queueKey(e) !== key);
  queue.push(entry);
  saveQueue(queue);
}

function requestPairs(config) {
  const data = config.formData ?? config.parameters;
  if (!data) return [];
  if (typeof data.entries === "function" && !(data instanceof Map)) return [...data.entries()].map(([k, v]) => [k, String(v)]);
  return Object.entries(data).map(([k, v]) => [k, String(v)]);
}

function onNetworkFailure(event) {
  const config = event.detail.requestConfig;
  const path = config?.path || event.detail.pathInfo?.requestPath || "";
  if (config?.verb === "post" && QUEUEABLE.test(path)) {
    enqueue({ path, pairs: requestPairs(config) });
    connectionTrouble = true;
    updateBanner();
    scheduleRetry();
    showToast(t("📴 Gemerkt – wird übertragen, sobald du wieder Verbindung hast."));
  } else {
    showToast(t("Keine Verbindung zum Server."));
  }
}
document.addEventListener("htmx:sendError", onNetworkFailure);
document.addEventListener("htmx:timeout", onNetworkFailure);

document.addEventListener("htmx:responseError", (event) => {
  const xhr = event.detail.xhr;
  // Der Server kann eine eigene Meldung mitschicken (z. B. „Bitte wähle eine Einkaufsliste.“)
  const message = xhr.getResponseHeader("X-Mampf-Message");
  if (message) {
    showToast(decodeURIComponent(message));
    const picker = document.querySelector(".shop-picker");
    picker?.classList.add("needs-choice");
    setTimeout(() => picker?.classList.remove("needs-choice"), 2500);
    return;
  }
  showToast(xhr.status === 403 ? t("Sitzung abgelaufen – bitte Seite neu laden.") : t("Das hat leider nicht geklappt."));
});

let flushing = false;
let retryTimer = null;
// true, solange Übertragungen gescheitert sind – erst dann zeigt das Banner etwas an (sonst würde jede
// normale Sortier-Aktion kurz „wird übertragen“ aufblitzen lassen).
let connectionTrouble = false;

async function flushQueue() {
  if (flushing || !loadQueue().length) return;
  flushing = true;
  updateBanner();
  let sent = 0;
  try {
    for (let queue = loadQueue(); queue.length; queue = loadQueue()) {
      const entry = queue[0];
      let response;
      try {
        response = await fetch(entry.path, {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRF-Token": csrfToken(),
            "Content-Type": "application/x-www-form-urlencoded",
            "HX-Request": "true",
          },
          body: new URLSearchParams(entry.pairs),
          signal: AbortSignal.timeout(8000),
        });
      } catch {
        connectionTrouble = true;
        break; // weiterhin offline
      }
      if (response.status >= 500) {
        connectionTrouble = true;
        break; // später erneut versuchen
      }
      // Erfolg oder dauerhafter Fehler (z. B. Artikel inzwischen gelöscht): Eintrag verwerfen
      saveQueue(loadQueue().filter((e) => queueKey(e) !== queueKey(entry)));
      sent += 1;
    }
  } finally {
    flushing = false;
    updateBanner();
  }
  if (loadQueue().length) {
    scheduleRetry();
  } else if (sent) {
    if (connectionTrouble) showToast(t("✓ Änderungen synchronisiert"));
    connectionTrouble = false;
    updateBanner();
    if (listEl()) refreshShoppingList(); // aktueller Stand vom Server, inkl. Rückgängig-Button
    else refreshUndoButton();
  }
}

// Seiten ohne Einkaufsliste (z. B. Ladenreihenfolge): nur den Rückgängig-Button auf den neuen Stand bringen
function refreshUndoButton() {
  if (window.htmx && document.getElementById("undo-slot")) {
    htmx.ajax("GET", location.pathname + location.search, { target: "#undo-slot", select: "#undo-slot", swap: "outerHTML" });
  }
}

function scheduleRetry() {
  clearTimeout(retryTimer);
  retryTimer = setTimeout(flushQueue, 10000);
}

// Während ein Artikel oder eine Kategorie gezogen wird, darf die Liste nicht ausgetauscht werden –
// sonst verschwindet der laufende Ziehvorgang samt eingeblendeten Ablageflächen. Danach wird nachgeholt.
let dragActive = false;
let refreshAfterDrag = false;

function setDragActive(active) {
  dragActive = active;
  if (!active && refreshAfterDrag) {
    refreshAfterDrag = false;
    refreshShoppingList();
  }
}

document.addEventListener("htmx:beforeSwap", (event) => {
  if (dragActive && event.detail.target?.id === "shopping-list") {
    event.detail.shouldSwap = false;
    refreshAfterDrag = true;
  }
});

function refreshShoppingList() {
  if (dragActive) {
    refreshAfterDrag = true;
    return;
  }
  if (listEl() && window.htmx) {
    htmx.ajax("GET", `${base()}/shopping/list`, { target: "#shopping-list", swap: "outerHTML" });
  }
}

window.addEventListener("online", () => {
  updateBanner();
  flushQueue();
});
window.addEventListener("offline", updateBanner);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") {
    flushQueue();
    syncWakeLock();
  }
});

function updateBanner() {
  const banner = document.getElementById("sync-banner");
  if (!banner) return;
  const pending = loadQueue().length;
  let text = "";
  const many = pending > 1;
  const trouble = connectionTrouble || !navigator.onLine;
  if (pending && trouble && flushing) {
    text = t(many ? "🔄 %(num)s Änderungen werden übertragen …" : "🔄 %(num)s Änderung wird übertragen …", { num: pending });
  } else if (pending && trouble) {
    text = t(many ? "📴 Keine Verbindung – %(num)s Änderungen warten auf Übertragung" : "📴 Keine Verbindung – %(num)s Änderung wartet auf Übertragung", { num: pending });
  } else if (!navigator.onLine) text = t("📴 Offline – Abhaken und Ansehen funktioniert weiterhin");
  banner.textContent = text;
  banner.hidden = !text;
}

/* ------------------------------------------------------------------ Optimistische Anzeige der Einkaufsliste */
// Beim Abhaken wird der Artikel sofort verschoben – der Server-Antwort (oder dem Offline-Puffer) muss man nicht abwarten.

// Leere Kategorie: markieren und per hidden-Attribut ausblenden – außer während ein Artikel gezogen wird,
// dann dient sie als Ablagefläche.
function markEmpty(section, empty) {
  if (!section) return;
  section.classList.toggle("is-empty", empty);
  section.hidden = empty && !listEl()?.classList.contains("is-dragging-item");
}

function showDropTargets(show) {
  listEl()?.classList.toggle("is-dragging-item", show);
  document.querySelectorAll("#shopping-list .shop-groups .shop-group.is-empty").forEach((group) => (group.hidden = !show));
}

// Kürzel rechts neben dem Namen: offen = wer eingetragen hat, gekauft = wer in den Wagen gelegt hat.
function setBadge(row, text, color, title) {
  let badge = row.querySelector(".who");
  if (!text) {
    badge?.remove();
    return;
  }
  if (!badge) {
    badge = document.createElement("span");
    row.querySelector(".shop-name").after(badge);
  }
  badge.className = `who who-${color}`;
  badge.textContent = text;
  badge.title = title;
  badge.setAttribute("aria-label", title);
}

function setItemState(id, checked) {
  const list = listEl();
  const row = list?.querySelector(`.shop-item[data-id="${CSS.escape(String(id))}"]`);
  if (!row || row.classList.contains("is-done") === checked) return;
  const check = row.querySelector(".check");
  const group = row.closest(".shop-group");
  if (checked) {
    const me = list.dataset;
    setBadge(row, me.myBadge, me.myColor, t("in den Wagen gelegt von %(name)s", { name: me.myName }));
  } else {
    setBadge(row, row.dataset.addedBadge, row.dataset.addedColor, t("eingetragen von %(name)s", { name: row.dataset.addedBy }));
  }

  if (checked) {
    let done = list.querySelector(".shop-done");
    if (!done) {
      done = document.createElement("section");
      done.className = "shop-group shop-done";
      const heading = document.createElement("h2");
      heading.textContent = t("Gekauft");
      done.appendChild(heading);
      list.appendChild(done);
    }
    row.classList.add("is-done");
    row.querySelector(".item-handle")?.remove();
    row.querySelector(".delete-btn")?.remove();
    row.querySelector(".move-menu")?.remove();
    check.classList.add("is-on");
    check.textContent = "✓";
    check.setAttribute("hx-vals", '{"state": "0"}');
    done.querySelector("h2").after(row);
    if (group && !group.classList.contains("shop-done") && !group.querySelector(".shop-item")) {
      markEmpty(group, true); // bleibt als (versteckte) Ablagefläche fürs Ziehen erhalten
    }
  } else {
    const container = ensureGroup(list, row.dataset.shop, row.dataset.category);
    row.classList.remove("is-done");
    check.classList.remove("is-on");
    check.textContent = "";
    check.setAttribute("hx-vals", '{"state": "1"}');
    if (!row.querySelector(".item-handle")) {
      const handle = document.createElement("span");
      handle.className = "drag-handle item-handle";
      handle.textContent = "⠿";
      row.prepend(handle);
    }
    container.appendChild(row);
    if (!list.querySelector(".shop-done .shop-item")) list.querySelector(".shop-done")?.remove();
  }
  initSortables();
}

function shopGroups(list, shop) {
  const all = [...list.querySelectorAll(".shop-groups")];
  return all.find((g) => g.dataset.shop === String(shop)) || all[0];
}

function ensureGroup(list, shop, category) {
  const groups = shopGroups(list, shop);
  shop = groups.dataset.shop;
  let section = [...groups.querySelectorAll(".shop-group")].find((g) => g.dataset.category === category);
  if (!section) {
    section = document.createElement("section");
    section.className = "shop-group";
    section.dataset.category = category;
    const heading = document.createElement("h2");
    const name = document.createElement("span");
    name.textContent = t(category);
    const handle = document.createElement("span");
    handle.className = "drag-handle cat-handle";
    handle.textContent = "⠿";
    heading.append(name, handle);
    const items = document.createElement("div");
    items.className = "shop-items";
    items.dataset.category = category;
    items.dataset.shop = shop;
    items.dataset.reorderUrl = `${base()}/shopping/reorder`;
    items.dataset.moveUrl = `${base()}/shopping/__ID__/move`;
    section.append(heading, items);
    groups.appendChild(section);
  }
  markEmpty(section, false);
  groups.closest(".shop-list")?.querySelector(".shop-empty")?.remove();
  return section.querySelector(".shop-items");
}

function applyReorder(shop, category, ids) {
  const containers = [...document.querySelectorAll("#shopping-list .shop-items")];
  const container =
    containers.find((c) => c.dataset.category === category && (!shop || c.dataset.shop === String(shop))) ||
    containers.find((c) => c.dataset.category === category);
  if (!container) return;
  ids.forEach((id) => {
    const row = container.querySelector(`.shop-item[data-id="${CSS.escape(String(id))}"]`);
    if (row) container.appendChild(row);
  });
}

// Wartende Aktionen auf die (evtl. veraltete) Anzeige anwenden, z. B. nach dem Laden aus dem Offline-Cache.
function applyPending() {
  if (!listEl()) return;
  for (const entry of loadQueue()) {
    const toggle = TOGGLE.exec(entry.path);
    const move = MOVE.exec(entry.path);
    const shop = pairValue(entry.pairs, "shop_id");
    if (move) {
      const category = pairValue(entry.pairs, "category");
      const row = listEl().querySelector(`.shop-item[data-id="${CSS.escape(move[1])}"]`);
      if (category && row && !row.classList.contains("is-done")) {
        const source = row.closest(".shop-group");
        const target = shop || row.dataset.shop;
        ensureGroup(listEl(), target, category).appendChild(row);
        row.dataset.category = category;
        row.dataset.shop = target;
        if (source && !source.querySelector(".shop-item")) markEmpty(source, true);
        applyReorder(target, category, entry.pairs.filter(([k]) => k === "ids").map(([, v]) => v));
      }
    } else if (toggle) {
      const state = entry.pairs.find(([k]) => k === "state")?.[1];
      if (state === "0" || state === "1") setItemState(toggle[1], state === "1");
    } else if (entry.path.endsWith("/shopping/reorder")) {
      const category = pairValue(entry.pairs, "category");
      applyReorder(shop, category, entry.pairs.filter(([k]) => k === "ids").map(([, v]) => v));
    } else if (entry.path.endsWith("/categories/order")) {
      const groups = shopGroups(listEl(), shop);
      if (!groups) continue;
      const value = (key) => entry.pairs.find(([k]) => k === key)?.[1];
      const section = (name) => [...groups.children].find((g) => g.dataset.category === name);
      const moved = section(value("category"));
      if (moved) {
        const before = section(value("before"));
        const after = section(value("after"));
        if (before) groups.insertBefore(moved, before);
        else if (after) after.after(moved);
      } else {
        entry.pairs
          .filter(([k]) => k === "categories")
          .forEach(([, name]) => {
            const s = section(name);
            if (s) groups.appendChild(s);
          });
      }
    }
  }
}

document.addEventListener("htmx:beforeRequest", (event) => {
  const config = event.detail.requestConfig;
  const match = TOGGLE.exec(config?.path || "");
  if (match && config.verb === "post") {
    const state = requestPairs(config).find(([k]) => k === "state")?.[1];
    if (state === "0" || state === "1") setItemState(match[1], state === "1");
  }
});

/* ------------------------------------------------------------------ Drag & Drop (SortableJS) */

// Sortieren/Verschieben: Die Seite zeigt nach dem Ablegen schon den neuen Stand. Die Änderung geht über
// dieselbe Warteschlange wie Offline-Aktionen – der Reihe nach, ohne dass bei schnellem Ziehen über eine
// langsame Leitung etwas verloren geht. Danach wird die Liste einmal frisch geladen (nie während des Ziehens).
function postOrder(url, values) {
  const pairs = [];
  for (const [key, value] of Object.entries(values)) {
    (Array.isArray(value) ? value : [value]).forEach((v) => pairs.push([key, String(v)]));
  }
  enqueue({ path: url, pairs });
  flushQueue();
}

function visibleSibling(element, direction) {
  let sibling = direction === "next" ? element.nextElementSibling : element.previousElementSibling;
  while (sibling && (sibling.hidden || sibling.classList.contains("is-empty"))) {
    sibling = direction === "next" ? sibling.nextElementSibling : sibling.previousElementSibling;
  }
  return sibling;
}

function initSortables() {
  if (!window.Sortable) return;
  // forceFallback: eigener Zeiger-Modus statt natives HTML5-Drag&Drop – gleiches Verhalten für Maus und Touch.
  const common = {
    animation: 150,
    ghostClass: "sortable-ghost",
    chosenClass: "sortable-chosen",
    forceFallback: true,
    fallbackTolerance: 3,
    fallbackOnBody: true,
    // Automatisch scrollen, sobald der Finger in die Nähe des Rands kommt. Der Bereich ist bewusst groß:
    // Unten liegen die Navigationsleiste der App und die Gestenleiste des Handys.
    scroll: true,
    scrollSensitivity: 120,
    scrollSpeed: 18,
    bubbleScroll: true,
  };

  document.querySelectorAll("#shopping-list .shop-items").forEach((container) => {
    if (Sortable.get(container)) return;
    Sortable.create(container, {
      ...common,
      group: "shop-items", // gemeinsame Gruppe: Artikel dürfen in andere Kategorien gezogen werden
      handle: ".item-handle",
      draggable: ".shop-item:not(.is-done)",
      // Beim Ziehen eines Artikels auch leere Kategorien als Ablagefläche zeigen
      onStart: () => {
        setDragActive(true);
        showDropTargets(true);
      },
      onEnd: (event) => {
        showDropTargets(false);
        setDragActive(false);
        const target = event.to;
        const ids = [...target.querySelectorAll(".shop-item")].map((row) => row.dataset.id);
        const shop = target.dataset.shop;
        if (event.from === target) {
          if (event.oldIndex !== event.newIndex) {
            postOrder(target.dataset.reorderUrl, { shop_id: shop, category: target.dataset.category, ids });
          }
          return;
        }
        // auch in eine andere Liste (Laden) möglich
        const row = event.item;
        row.dataset.category = target.dataset.category;
        row.dataset.shop = shop;
        markEmpty(target.closest(".shop-group"), false);
        target.closest(".shop-list")?.querySelector(".shop-empty")?.remove();
        if (!event.from.querySelector(".shop-item")) markEmpty(event.from.closest(".shop-group"), true);
        postOrder(target.dataset.moveUrl.replace("__ID__", row.dataset.id), {
          shop_id: shop,
          category: target.dataset.category,
          ids,
        });
      },
    });
  });

  // Kategorien in einer Liste: vor die nächste (bzw. hinter die vorige) sichtbare Kategorie einfügen.
  // Der Server merkt sich das dauerhaft – auch relativ zu gerade leeren, ausgeblendeten Kategorien.
  document.querySelectorAll("#shopping-list .shop-groups").forEach((groups) => initCategorySortable(groups, common));

  // Seite „Ladenreihenfolge“: alle Kategorien einer Liste, die vollständige Reihenfolge wird übernommen
  const storeOrder = document.getElementById("category-order");
  if (storeOrder && !Sortable.get(storeOrder)) {
    Sortable.create(storeOrder, {
      ...common,
      handle: ".cat-handle",
      onStart: () => setDragActive(true),
      onEnd: (event) => {
        setDragActive(false);
        if (event.oldIndex === event.newIndex) return;
        const categories = [...storeOrder.children].map((row) => row.dataset.category);
        postOrder(storeOrder.dataset.orderUrl, { shop_id: storeOrder.dataset.shop, categories });
      },
    });
  }

  // Einstellungen: Reihenfolge der Einkaufslisten
  const shopOrder = document.getElementById("shop-order");
  if (shopOrder && !Sortable.get(shopOrder)) {
    Sortable.create(shopOrder, {
      ...common,
      handle: ".shop-handle",
      onEnd: (event) => {
        if (event.oldIndex === event.newIndex) return;
        const rows = [...shopOrder.children];
        rows.forEach((row, index) => {
          const [up, down] = row.querySelectorAll(".no-js-order button");
          if (up) up.disabled = index === 0;
          if (down) down.disabled = index === rows.length - 1;
        });
        postOrder(shopOrder.dataset.orderUrl, { ids: rows.map((row) => row.dataset.id) });
      },
    });
  }

  // Wochenplan: Einträge auf einen anderen Tag ziehen (dort kommen sie zusätzlich dazu)
  document.querySelectorAll("#week .day-entries").forEach((container) => {
    if (Sortable.get(container)) return;
    Sortable.create(container, {
      ...common,
      group: "plan-entries",
      handle: ".entry-handle",
      draggable: ".entry",
      onStart: () => document.getElementById("week")?.classList.add("is-dragging-entry"),
      onEnd: (event) => {
        document.getElementById("week")?.classList.remove("is-dragging-entry");
        if (event.from === event.to && event.oldIndex === event.newIndex) return;
        const week = document.getElementById("week");
        const ids = [...event.to.querySelectorAll(".entry")].map((entry) => entry.dataset.id);
        moveEntryToDay(week.dataset.moveUrl.replace("__ID__", event.item.dataset.id), event.to.dataset.day, ids);
      },
    });
  });
}

// Eintrag verschieben und danach die Woche vom Server neu anzeigen (inkl. Rückgängig-Button und Hinweis)
async function moveEntryToDay(url, day, ids) {
  const body = new URLSearchParams([["day", day], ...ids.map((id) => ["ids", id])]);
  try {
    const response = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRF-Token": csrfToken(), "Content-Type": "application/x-www-form-urlencoded", "HX-Request": "true" },
      body,
      signal: AbortSignal.timeout(8000),
    });
    if (!response.ok) throw new Error(String(response.status));
    const html = await response.text();
    if (window.htmx?.swap) htmx.swap("#week", html, { swapStyle: "outerHTML" });
    else location.reload();
  } catch {
    showToast(t("Das hat leider nicht geklappt."));
    location.reload();
  }
}

function initCategorySortable(groups, common) {
  if (Sortable.get(groups)) return;
  Sortable.create(groups, {
    ...common,
    handle: ".cat-handle",
    draggable: ".shop-group:not(.is-empty)",
    onStart: () => setDragActive(true),
    onEnd: (event) => {
      setDragActive(false);
      if (event.oldIndex === event.newIndex) return;
      const moved = event.item;
      const values = { category: moved.dataset.category };
      const next = visibleSibling(moved, "next");
      const previous = visibleSibling(moved, "previous");
      if (next) values.before = next.dataset.category;
      else if (previous) values.after = previous.dataset.category;
      else return;
      values.shop_id = groups.dataset.shop;
      postOrder(groups.dataset.orderUrl, values);
    },
  });
}

/* ------------------------------------------------------------------ Display an (Wake Lock) */

let wakeLock = null;

async function syncWakeLock() {
  const wanted = document.visibilityState === "visible" && document.querySelector("[data-wake-lock]");
  const status = document.querySelector("[data-wake-status]");
  if (wanted && !wakeLock && "wakeLock" in navigator) {
    try {
      wakeLock = await navigator.wakeLock.request("screen");
      wakeLock.addEventListener("release", () => {
        wakeLock = null;
        updateWakeStatus();
      });
    } catch {
      wakeLock = null; // z. B. Energiesparmodus
    }
  } else if (!wanted && wakeLock) {
    await wakeLock.release().catch(() => {});
    wakeLock = null;
  }
  updateWakeStatus();
  if (status && wanted && !("wakeLock" in navigator)) {
    status.hidden = false;
    status.textContent = t("Display-Sperre nicht verfügbar (benötigt HTTPS)");
  }
}

function updateWakeStatus() {
  const status = document.querySelector("[data-wake-status]");
  if (!status || !("wakeLock" in navigator)) return;
  status.hidden = !wakeLock;
  status.textContent = wakeLock ? t("🔆 Display bleibt an, solange diese Seite offen ist") : "";
}

/* ------------------------------------------------------------------ Service Worker & Vorladen */

function registerServiceWorker() {
  if ("serviceWorker" in navigator && document.body.dataset.base) {
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {});
  }
}

// Die Einkaufsliste im Hintergrund frisch halten, damit sie auch ohne Netz aktuell vorliegt.
let prefetchTimer = null;
function prefetchShoppingList(force = false) {
  if (!base() || !navigator.onLine || !navigator.serviceWorker?.controller) return;
  const last = Number(sessionStorage.getItem("mampfplan.prefetch") || 0);
  if (!force && Date.now() - last < 60000) return;
  sessionStorage.setItem("mampfplan.prefetch", String(Date.now()));
  fetch(`${base()}/shopping`, { headers: { "X-Mampf-Prefetch": "1" }, credentials: "same-origin" }).catch(() => {});
}

document.addEventListener("htmx:afterRequest", (event) => {
  const config = event.detail.requestConfig;
  if (event.detail.successful && config?.verb === "post" && (config.path || "").includes("/shopping/")) {
    clearTimeout(prefetchTimer);
    prefetchTimer = setTimeout(() => prefetchShoppingList(true), 1500);
  }
});

/* ------------------------------------------------------------------ Barcode-Scanner (Vorrat) */
// Native BarcodeDetector, wo vorhanden (Chrome/Android); sonst ZXing (nur auf der Vorratsseite geladen).
// Texte stehen als data-Attribute am #scanner-Element (übersetzt vom Server).

const SCAN_FORMATS = ["ean_13", "ean_8", "upc_a", "upc_e"];
let scanSession = null;

function scanText(box, key) {
  return box.dataset[key] || "";
}

function eanValid(code) {
  if (!/^\d{8}$|^\d{12,14}$/.test(code)) return false;
  const digits = code.split("").map(Number);
  const check = digits.pop();
  const sum = digits.reverse().reduce((acc, d, i) => acc + d * (i % 2 === 0 ? 3 : 1), 0);
  return (10 - (sum % 10)) % 10 === check;
}

function stopScan() {
  const session = scanSession;
  scanSession = null;
  if (!session) return;
  session.stopped = true;
  session.stream?.getTracks().forEach((track) => track.stop());
  clearTimeout(session.watchdog);
  session.box.querySelector(".scanner-view").hidden = true;
  const video = session.box.querySelector(".scanner-view video");
  if (video) {
    video.pause();
    video.srcObject = null;
  }
}

// Frisches <video> für jeden Scan, nach dem iOS-Rezept: stumm, inline, autoplay – als Eigenschaft UND Attribut.
function freshVideo(view) {
  const video = document.createElement("video");
  video.muted = true;
  video.defaultMuted = true;
  video.playsInline = true;
  video.autoplay = true;
  for (const name of ["muted", "playsinline", "webkit-playsinline", "autoplay"]) video.setAttribute(name, "");
  view.querySelector("video")?.remove();
  view.prepend(video);
  return video;
}

function waitForMetadata(video, ms) {
  if (video.readyState >= 1) return Promise.resolve();
  return new Promise((resolve) => {
    const done = () => {
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(done, ms);
    video.addEventListener("loadedmetadata", done, { once: true });
  });
}

function scanFound(box, code) {
  stopScan();
  if (navigator.vibrate) navigator.vibrate(80);
  box.querySelector(".scanner-status").textContent = "";
  const input = box.querySelector("input[name=code]");
  if (input) input.value = code;
  htmx.ajax("GET", `${box.dataset.scanUrl}?code=${encodeURIComponent(code)}`, { target: "#scan-result", swap: "innerHTML" });
}

// ZXing wird bei Bedarf nachgeladen: htmx führt in nachgeladenen Seiten keine <script>-Tags aus
// (allowScriptTags: false), beim Wechsel über die Tableiste käme die Bibliothek sonst nie an.
let zxingLoading = null;
function ensureZXing(box) {
  if (window.ZXing) return Promise.resolve(true);
  const src = box?.dataset.zxingSrc || document.getElementById("scanner")?.dataset.zxingSrc;
  if (!src) return Promise.resolve(false);
  if (!zxingLoading) {
    zxingLoading = new Promise((resolve) => {
      const script = document.createElement("script");
      script.src = src;
      script.onload = () => resolve(!!window.ZXing);
      script.onerror = () => {
        zxingLoading = null;
        resolve(false);
      };
      document.head.appendChild(script);
    });
  }
  return zxingLoading;
}

function scanHints() {
  const hints = new Map();
  hints.set(ZXing.DecodeHintType.POSSIBLE_FORMATS, [
    ZXing.BarcodeFormat.EAN_13, ZXing.BarcodeFormat.EAN_8, ZXing.BarcodeFormat.UPC_A, ZXing.BarcodeFormat.UPC_E,
  ]);
  hints.set(ZXing.DecodeHintType.TRY_HARDER, true);
  return hints;
}

async function nativeDetector() {
  if (!("BarcodeDetector" in window)) return null;
  try {
    const supported = (await window.BarcodeDetector.getSupportedFormats?.()) || SCAN_FORMATS;
    const formats = SCAN_FORMATS.filter((f) => supported.includes(f));
    return formats.length ? new window.BarcodeDetector({ formats }) : null;
  } catch {
    return null;
  }
}

// Live-Kamera braucht HTTPS (sonst gibt Safari/Chrome kein navigator.mediaDevices heraus).
function liveScanPossible() {
  return window.isSecureContext && !!navigator.mediaDevices?.getUserMedia;
}

async function startScan(box) {
  stopScan();
  const status = box.querySelector(".scanner-status");
  const view = box.querySelector(".scanner-view");
  if (!liveScanPossible()) {
    // Ohne Live-Kamera direkt die Foto-Aufnahme öffnen (noch innerhalb des Klicks, sonst blockiert iOS).
    status.textContent = scanText(box, window.isSecureContext ? "textNoCamera" : "textInsecure");
    box.querySelector("[data-scan-photo-input]")?.click();
    return;
  }
  const session = { box, stopped: false, seen: {} };
  scanSession = session;
  status.textContent = scanText(box, "textStarting");
  view.hidden = false;
  const video = freshVideo(view);
  video.play().catch(() => {}); // noch innerhalb des Klicks: gibt das Element unter iOS für die Wiedergabe frei
  // Gleicher Code zweimal hintereinander erkannt → angenommen (vermeidet Lesefehler).
  const accept = (raw) => {
    const code = String(raw || "").replace(/\D/g, "");
    if (!eanValid(code) || session.stopped) return;
    session.seen[code] = (session.seen[code] || 0) + 1;
    if (session.seen[code] >= 2) scanFound(box, code);
  };
  try {
    session.stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } },
      audio: false,
    });
    if (session.stopped) {
      session.stream.getTracks().forEach((track) => track.stop());
      return;
    }
    const [detector, hasZXing] = await Promise.all([nativeDetector(), ensureZXing(box)]);
    if (!detector && !hasZXing) throw Object.assign(new Error("ZXing"), { name: "LibraryMissing" });
    video.srcObject = session.stream;
    await waitForMetadata(video, 3000);
    try {
      await video.play();
    } catch { /* autoplay startet, sobald möglich; Tippen aufs Bild startet es sonst */ }
    if (session.stopped) return;
    status.textContent = scanText(box, "textHint");
    // Kein Bild nach 3 s? Dann sagen, was fehlt (hilft bei Gerätefehlern) und den Foto-Weg anbieten.
    session.watchdog = setTimeout(() => {
      if (session.stopped || (video.videoWidth && !video.paused)) return;
      const track = session.stream.getVideoTracks()[0];
      const detail = `video ${video.videoWidth}×${video.videoHeight}, readyState ${video.readyState}, ` +
        `paused ${video.paused}, track ${track?.readyState || "-"}${track?.muted ? " muted" : ""}`;
      status.textContent = scanText(box, "textNoPicture").replace("%(error)s", detail);
      video.play().catch(() => {});
    }, 3000);
    const canvas = document.createElement("canvas");
    const tick = async () => {
      if (session.stopped) return;
      if (video.readyState >= 2 && video.videoWidth) {
        const scale = Math.min(1, 1280 / Math.max(video.videoWidth, video.videoHeight));
        canvas.width = Math.round(video.videoWidth * scale);
        canvas.height = Math.round(video.videoHeight * scale);
        canvas.getContext("2d", { willReadFrequently: true }).drawImage(video, 0, 0, canvas.width, canvas.height);
        accept(await decodeCanvas(canvas, detector));
      }
      if (!session.stopped) setTimeout(tick, 140);
    };
    tick();
  } catch (error) {
    stopScan();
    const name = error?.name || "Error";
    status.textContent = name === "NotAllowedError" || name === "SecurityError"
      ? scanText(box, "textDenied")
      : scanText(box, "textCameraError").replace("%(error)s", name);
  }
}

/* Foto vom Barcode: funktioniert auch ohne HTTPS (Datei-Auswahl mit Kamera), Auswertung im Browser. */

function readAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

function loadImage(src) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = reject;
    img.src = src;
  });
}

// Bild verkleinert (und optional gedreht) auf ein Canvas zeichnen.
function imageCanvas(img, maxSide, rotate) {
  const scale = Math.min(1, maxSide / Math.max(img.naturalWidth, img.naturalHeight));
  const w = Math.round(img.naturalWidth * scale);
  const h = Math.round(img.naturalHeight * scale);
  const canvas = document.createElement("canvas");
  canvas.width = rotate ? h : w;
  canvas.height = rotate ? w : h;
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (rotate) {
    ctx.translate(h, 0);
    ctx.rotate(Math.PI / 2);
  }
  ctx.drawImage(img, 0, 0, w, h);
  return canvas;
}

// Ein Bild auswerten: nativer BarcodeDetector, sonst ZXing. Liefert eine gültige EAN oder null.
async function decodeCanvas(canvas, detector) {
  if (detector) {
    try {
      const hit = (await detector.detect(canvas)).map((h) => String(h.rawValue).replace(/\D/g, "")).find(eanValid);
      if (hit) return hit;
    } catch { /* weiter mit ZXing */ }
  }
  if (window.ZXing) {
    try {
      const source = new ZXing.HTMLCanvasElementLuminanceSource(canvas);
      const bitmap = new ZXing.BinaryBitmap(new ZXing.HybridBinarizer(source));
      const code = new ZXing.MultiFormatReader().decode(bitmap, scanHints()).getText().replace(/\D/g, "");
      if (eanValid(code)) return code;
    } catch { /* nicht gefunden */ }
  }
  return null;
}

async function decodeImage(img) {
  const [detector] = await Promise.all([nativeDetector(), ensureZXing()]);
  for (const maxSide of [1600, 1000, 2400]) {
    for (const rotate of [false, true]) {
      const code = await decodeCanvas(imageCanvas(img, maxSide, rotate), detector);
      if (code) return code;
    }
  }
  return null;
}

async function scanPhoto(box, file) {
  stopScan();
  const status = box.querySelector(".scanner-status");
  status.textContent = scanText(box, "textReading");
  try {
    const img = await loadImage(await readAsDataUrl(file));
    const code = await decodeImage(img);
    if (code) {
      scanFound(box, code);
      return;
    }
    status.textContent = scanText(box, "textPhotoFailed");
  } catch {
    status.textContent = scanText(box, "textPhotoFailed");
  }
}

document.addEventListener("change", (event) => {
  const input = event.target.closest?.("[data-scan-photo-input]");
  if (!input || !input.files?.length) return;
  scanPhoto(input.closest("#scanner"), input.files[0]);
  input.value = "";
});

document.addEventListener("click", (event) => {
  const video = event.target.closest(".scanner-view")?.querySelector("video");
  if (video?.paused && video.srcObject) video.play().catch(() => {});
  const photo = event.target.closest("[data-scan-photo]");
  if (photo) {
    stopScan();
    photo.closest("#scanner")?.querySelector("[data-scan-photo-input]")?.click();
  }
});

document.addEventListener("click", (event) => {
  const start = event.target.closest("[data-scan-start]");
  if (start) {
    startScan(start.closest("#scanner"));
    return;
  }
  if (event.target.closest("[data-scan-stop]")) {
    const box = event.target.closest("#scanner");
    stopScan();
    if (box) box.querySelector(".scanner-status").textContent = "";
  }
});

// Nach dem Einlagern aus dem Scan-Ergebnis: Ergebnis leeren, bereit für den nächsten Scan.
document.addEventListener("htmx:afterRequest", (event) => {
  const form = event.detail.elt?.closest?.("[data-scan-result]");
  if (form && event.detail.successful && event.detail.requestConfig?.verb === "post") {
    const slot = document.getElementById("scan-result");
    if (slot) slot.replaceChildren();
    const input = document.querySelector("#scanner input[name=code]");
    if (input) input.value = "";
  }
});
window.addEventListener("pagehide", stopScan);
document.addEventListener("visibilitychange", () => { if (document.hidden) stopScan(); });

/* ------------------------------------------------------------------ Vorrat durchsuchen */
// Filtert beim Tippen im Browser (Name und EAN, ohne Groß-/Kleinschreibung und Akzente). Das Suchfeld steht
// direkt über der Liste in #pantry und bleibt per hx-preserve beim Austausch erhalten; der Filter wird danach
// neu angewendet.

function searchKey(text) {
  return String(text || "").toLocaleLowerCase("de").normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/ß/g, "ss");
}

function applyPantrySearch() {
  const input = document.querySelector("[data-pantry-search]");
  const root = document.getElementById("pantry");
  if (!input || !root) return;
  const words = searchKey(input.value.trim()).split(/\s+/).filter(Boolean);
  root.classList.toggle("is-searching", words.length > 0);
  let any = false;
  root.querySelectorAll(".pantry-group").forEach((group) => {
    let visible = 0;
    group.querySelectorAll(".pantry-item").forEach((row) => {
      const haystack = searchKey(row.dataset.search);
      const show = words.every((word) => haystack.includes(word));
      row.hidden = !show;
      if (show) visible += 1;
    });
    group.hidden = visible === 0;
    if (visible) any = true;
  });
  const none = root.querySelector(".pantry-no-match");
  if (none) none.hidden = !(words.length && !any);
}

document.addEventListener("input", (event) => {
  if (event.target.matches?.("[data-pantry-search]")) applyPantrySearch();
});

/* ------------------------------------------------------------------ Rezeptsuche → Online-Suche */
// Der Tab „Suche“ übernimmt den Begriff, der gerade in der Suche der eigenen Rezepte steht, und sucht damit
// sofort online (Standardquelle, auf Deutsch Chefkoch).

function syncOnlineSearchLink() {
  const input = document.querySelector("[data-recipe-search]");
  const link = document.querySelector(`nav a[href^="${base()}/search"]`);
  if (!input || !link) return;
  const q = input.value.trim();
  link.href = `${base()}/search` + (q ? `?q=${encodeURIComponent(q)}` : "");
}

document.addEventListener("input", (event) => {
  if (event.target.matches?.("[data-recipe-search]")) syncOnlineSearchLink();
});

/* ------------------------------------------------------------------ Rezeptfoto verkleinern */
// Handyfotos sind oft mehrere MB groß (und enthalten z. B. den Aufnahmeort). Vor dem Hochladen wird das
// Foto im Browser auf höchstens 1600 px verkleinert und als JPEG neu gespeichert – das entfernt auch die
// Metadaten. Klappt das nicht (alter Browser), geht das Original hoch und der Server prüft es.

const PHOTO_MAX_SIDE = 1600;

document.addEventListener("change", async (event) => {
  const input = event.target;
  if (!input.matches?.("input[data-photo-resize]")) return;
  const preview = input.closest(".photo-field")?.querySelector("[data-photo-preview]");
  const file = input.files?.[0];
  if (preview) preview.hidden = true;
  if (!file || typeof createImageBitmap !== "function") return;
  try {
    const bitmap = await createImageBitmap(file);
    const scale = Math.min(1, PHOTO_MAX_SIDE / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close?.();
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.85));
    if (blob && typeof DataTransfer === "function") {
      const transfer = new DataTransfer();
      transfer.items.add(new File([blob], "foto.jpg", { type: "image/jpeg" }));
      input.files = transfer.files;
    }
    if (preview) {
      preview.src = canvas.toDataURL("image/jpeg", 0.5);
      preview.hidden = false;
    }
  } catch {
    /* Bild nicht lesbar (z. B. Format unbekannt): Original hochladen, der Server entscheidet */
  }
});

/* ------------------------------------------------------------------ Einkaufsliste: Artikel bearbeiten */
// Antippen des Namens öffnet unter dem Artikel ein Feld mit Menge, Einheit und Name („2 l Milch“);
// Enter speichert, Escape oder „Abbrechen“ schließt es wieder. Immer nur ein Artikel gleichzeitig.

function closeItemEdit(form) {
  if (!form || form.hidden) return;
  form.hidden = true;
  form.reset();
  form.closest(".shop-item")?.classList.remove("is-editing");
  form.closest(".shop-item")?.querySelector("[data-edit-item]")?.setAttribute("aria-expanded", "false");
}

document.addEventListener("click", (event) => {
  const opener = event.target.closest?.("[data-edit-item]");
  if (opener) {
    const row = opener.closest(".shop-item");
    const form = row?.querySelector("form.item-edit");
    if (!form || row.classList.contains("is-done")) return; // already in the cart (offline tick)
    const wasOpen = !form.hidden;
    document.querySelectorAll("#shopping-list form.item-edit:not([hidden])").forEach(closeItemEdit);
    if (wasOpen) return;
    form.hidden = false;
    row.classList.add("is-editing");
    opener.setAttribute("aria-expanded", "true");
    const input = form.querySelector("input[name=text]");
    input.focus();
    input.select();
    return;
  }
  if (event.target.closest?.("[data-edit-cancel]")) closeItemEdit(event.target.closest("form.item-edit"));
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && event.target.closest?.("form.item-edit")) closeItemEdit(event.target.closest("form.item-edit"));
});

/* ------------------------------------------------------------------ Einkaufsliste: nach unten ziehen = aktualisieren */
// Auf dem Handy (auch als App vom Homebildschirm, wo der Browser das nicht selbst anbietet): ganz oben die Liste
// nach unten ziehen und loslassen. Erst werden offline gemerkte Änderungen übertragen, dann kommt die Liste
// frisch vom Server. Gezogen wird nur, wenn die Seite ganz oben steht und nicht gerade sortiert oder getippt wird.

const PULL_TRIGGER = 70; // px, ab hier wird beim Loslassen aktualisiert
const PULL_MAX = 110;
let pull = null; // { startY, startX, distance }
let pullBusy = false;

function pullIndicator() {
  let el = document.querySelector(".ptr");
  if (!el) {
    el = document.createElement("div");
    el.className = "ptr";
    el.setAttribute("aria-hidden", "true");
    el.innerHTML = '<span class="ptr-icon">↻</span>';
    document.body.append(el);
  }
  el.style.top = `${document.querySelector(".topbar")?.getBoundingClientRect().bottom || 0}px`;
  return el;
}

function showPull(distance, spinning = false) {
  const el = pullIndicator();
  el.classList.toggle("is-ready", distance >= PULL_TRIGGER);
  el.classList.toggle("is-spinning", spinning);
  el.style.setProperty("--pull", `${Math.min(distance, PULL_MAX)}px`);
  el.style.setProperty("--turn", `${Math.round((distance / PULL_TRIGGER) * 270)}deg`);
  el.classList.toggle("is-visible", distance > 8 || spinning);
}

function hidePull() {
  const el = document.querySelector(".ptr");
  if (el) el.className = "ptr";
}

function pullAllowed(target) {
  return (
    listEl() &&
    !pullBusy &&
    !dragActive &&
    window.scrollY <= 0 &&
    !target.closest?.("input, textarea, select, .drag-handle, .menu, .scanner-view")
  );
}

async function pullRefresh() {
  if (!navigator.onLine) {
    hidePull();
    showToast(t("📴 Offline – Abhaken und Ansehen funktioniert weiterhin"));
    return;
  }
  pullBusy = true;
  showPull(PULL_TRIGGER, true);
  const done = () => {
    pullBusy = false;
    hidePull();
  };
  const timer = setTimeout(done, 8000); // falls der Server nicht antwortet
  document.body.addEventListener(
    "htmx:afterSettle",
    () => {
      clearTimeout(timer);
      done();
    },
    { once: true }
  );
  await flushQueue(); // offline Gemerktes zuerst übertragen
  refreshShoppingList();
}

document.addEventListener(
  "touchstart",
  (event) => {
    pull = null;
    if (event.touches.length !== 1 || !pullAllowed(event.target)) return;
    pull = { startY: event.touches[0].clientY, startX: event.touches[0].clientX, distance: 0 };
  },
  { passive: true }
);

document.addEventListener(
  "touchmove",
  (event) => {
    if (!pull) return;
    const dy = event.touches[0].clientY - pull.startY;
    const dx = Math.abs(event.touches[0].clientX - pull.startX);
    if (dy <= 0 || dx > dy || window.scrollY > 0 || dragActive) {
      pull.distance = 0;
      hidePull();
      if (dy < 0 || dx > dy) pull = null; // nach oben oder zur Seite: normales Scrollen
      return;
    }
    pull.distance = dy * 0.55; // etwas Widerstand
    showPull(pull.distance);
  },
  { passive: true }
);

function endPull() {
  if (!pull) return;
  const ready = pull.distance >= PULL_TRIGGER;
  pull = null;
  if (ready) pullRefresh();
  else hidePull();
}
document.addEventListener("touchend", endPull, { passive: true });
document.addEventListener("touchcancel", () => {
  pull = null;
  if (!pullBusy) hidePull();
});

/* ------------------------------------------------------------------ Start */

function refreshUi() {
  if (document.getElementById("scanner")) ensureZXing(); // Scanner sofort einsatzbereit
  applyPantrySearch();
  syncOnlineSearchLink();
  initSortables();
  applyPending();
  updateBanner();
  syncWakeLock();
}

document.addEventListener("htmx:load", refreshUi);
document.addEventListener("htmx:historyRestore", refreshUi);
document.addEventListener("DOMContentLoaded", () => {
  registerServiceWorker();
  refreshUi();
  flushQueue();
  prefetchShoppingList();
});
