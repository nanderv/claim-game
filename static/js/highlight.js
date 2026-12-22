/*
 * Lighting up what a goal or quest is about on the map, while a player points at
 * it in a list (quests.js, map-tools.js), or until closed after "Show on the map".
 *
 * This follows game/measures.py on the map data the page already has, so it needs
 * no request. Not every measure points at route points of its own:
 *
 * - On some lines, in some zones, with some properties or from a list (or from
 *   several lists): the route points that count, whoever holds them.
 * - A connection: where it starts and, in another colour, where it ends.
 * - Route points with more than one line: all of them.
 * - Zones (or big zones) with a claim: the route points in zones the team holds
 *   nothing in yet, where a claim would count.
 * - Different lines: the route points on a line the team holds nothing on yet.
 * - A cluster: the team's largest cluster. Route points and a snake:
 *   what the team holds (the longest snake takes a search game/measures.py does
 *   on the server; here it would cost too much on every hover). These depend on a team, so without one (a goal every team plays
 *   for) nothing lights up.
 */
"use strict";

const HIGHLIGHT_COLOR = "#f59e0b";      // amber: what counts
const HIGHLIGHT_END_COLOR = "#8b5cf6";  // violet: where a connection ends
let highlightOwner = null; // the element whose highlight shows
const highlightShows = new WeakMap(); // element -> what lights up its highlight

/**
 * The route points to light up for a goal or quest, as [{ids, color}], or [] when
 * there are none. `teamId` is the team whose hand or standing it is, or null.
 */
function measureHighlight(layer, {measure, targets = [], destinations = [], lists = []}, teamId = null) {
    const points = layer.map.routePoints;
    const where = (test) => new Set([...points].filter(([, {data}]) => test(data)).map(([id]) => id));
    const lineNames = (data) => new Set((data.lines || []).map((line) => line.name).filter(Boolean));
    const named = (names) => where((data) => names.includes(data.name));
    switch (measure) {
        case "line": return [{ids: where((data) => [...lineNames(data)].some((n) => targets.includes(n))), color: HIGHLIGHT_COLOR}];
        case "zone": return [{ids: where((data) => targets.includes(layer.map.zoneName(data.zone))), color: HIGHLIGHT_COLOR}];
        case "big_zone": return [{ids: where((data) => targets.includes(layer.map.bigZoneName(data.zone))), color: HIGHLIGHT_COLOR}];
        case "property": return [{ids: where((data) => propertyLabels(data.properties).some((l) => targets.includes(l))), color: HIGHLIGHT_COLOR}];
        case "stops": return [{ids: named(targets), color: HIGHLIGHT_COLOR}];
        case "lists": return [{ids: named(lists.flatMap((list) => list.stops || [])), color: HIGHLIGHT_COLOR}];
        case "connect": return [{ids: named(targets), color: HIGHLIGHT_COLOR}, {ids: named(destinations), color: HIGHLIGHT_END_COLOR}];
        case "interchanges": {
            // Distinct lines, as MapIndex counts them: by id and name.
            const distinct = (data) => new Set((data.lines || []).map((l) => `${l.id}|${l.name}`)).size;
            return [{ids: where((data) => distinct(data) > 1), color: HIGHLIGHT_COLOR}];
        }
    }
    if (teamId === null) return [];
    const held = layer.heldBy(teamId);
    if (measure === "cluster" || measure === "largest_cluster") {
        return [{ids: largestCluster(held, (id) => layer.map.neighbourIds(points.get(id).data)), color: HIGHLIGHT_COLOR}];
    }
    if (measure === "zones") {
        // Zones by id, as game/measures.py zones counts them; route points outside any zone count for none.
        const claimedZones = new Set([...held].map((id) => points.get(id)?.data.zone).filter((zone) => zone != null));
        return [{ids: where((data) => data.zone != null && !claimedZones.has(data.zone)), color: HIGHLIGHT_COLOR}];
    }
    if (measure === "big_zones") {
        // Big zones by name, as game/measures.py big_zones counts them; zones without one count for none.
        const bigZone = (data) => layer.map.bigZoneName(data?.zone);
        const claimed = new Set([...held].map((id) => bigZone(points.get(id)?.data)).filter(Boolean));
        return [{ids: where((data) => bigZone(data) && !claimed.has(bigZone(data))), color: HIGHLIGHT_COLOR}];
    }
    if (measure === "lines") {
        // Lines by name, as game/measures.py lines counts them.
        const claimedLines = new Set([...held].flatMap((id) => [...lineNames(points.get(id)?.data ?? {})]));
        return [{ids: where((data) => [...lineNames(data)].some((name) => !claimedLines.has(name))), color: HIGHLIGHT_COLOR}];
    }
    if (["route_points", "snake"].includes(measure)) return [{ids: held, color: HIGHLIGHT_COLOR}];
    return [];
}

/** A route point's properties as goals and quests name them (game/measures.py property_labels). */
function propertyLabels(properties) {
    if (!properties || typeof properties !== "object" || Array.isArray(properties)) return [];
    const labels = [];
    for (const [key, value] of Object.entries(properties)) {
        if (value === true) labels.push(key);
        else if ((typeof value === "string" && value !== "") || typeof value === "number") labels.push(`${key}: ${value}`);
    }
    return labels;
}

/** The largest set of route points in `held` that connect through neighbours also in it. */
function largestCluster(held, neighbours) {
    const seen = new Set();
    let largest = new Set();
    for (const start of held) {
        if (seen.has(start)) continue;
        seen.add(start);
        const cluster = new Set([start]);
        const todo = [start];
        while (todo.length) {
            for (const other of neighbours(todo.pop())) {
                if (held.has(other) && !seen.has(other)) {
                    seen.add(other);
                    cluster.add(other);
                    todo.push(other);
                }
            }
        }
        if (cluster.size > largest.size) largest = cluster;
    }
    return largest;
}

/**
 * Light up a goal or quest on the map while the pointer is on `element` or it has
 * the keyboard focus. `spec` is {measure, targets, destinations}; `teamId` as in
 * measureHighlight.
 */
function highlightOnHover(element, layer, spec, teamId = null) {
    // Which goal or quest, for whom: a redrawn panel finds the element that took this one's place by it.
    element.dataset.highlight = JSON.stringify([spec.measure, spec.targets, spec.destinations, teamId]);
    const show = () => {
        highlightOwner = element;
        layer.map.setHighlight(measureHighlight(layer, spec, teamId));
    };
    const hide = () => {
        if (highlightOwner !== element) return;
        highlightOwner = null;
        layer.map.setHighlight([]);
    };
    highlightShows.set(element, show);
    element.addEventListener("mouseenter", show);
    element.addEventListener("mouseleave", hide);
    element.addEventListener("focusin", show);
    element.addEventListener("focusout", hide);
}

const PIN_ICON = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 21s-6-5.6-6-11a6 6 0 0 1 12 0c0 5.4-6 11-6 11z"/><circle cx="12" cy="10" r="2.2"/></svg>';
let pinned = null; // {layer, spec, teamId, label}: what "Show on the map" lights up, until closed
let pinnedPanel = null; // the label on the map that says what is lit up, with its close button

/**
 * A button that lights up a goal or quest on the map and keeps it lit: hovering does not work
 * on a phone, and there the lists cover the map. It shows the map (static/js/views.js), zooms to
 * what lights up and says on the map what it is, with ✕ to take it away. `label` names it.
 */
function showOnMapButton(layer, spec, teamId, label) {
    const element = document.createElement("button");
    element.type = "button";
    element.className = "btn btn-ghost btn-xs btn-square shrink-0";
    element.innerHTML = PIN_ICON; // a constant icon, never user data
    element.title = `Show on the map: ${label}`;
    element.setAttribute("aria-label", element.title);
    element.addEventListener("click", (event) => {
        event.stopPropagation(); // e.g. not also picking the quest card it is on
        pinHighlight(layer, spec, teamId, label);
    });
    return element;
}

function pinHighlight(layer, spec, teamId, label) {
    pinned = {layer, spec, teamId, label};
    if (!pinnedPanel) {
        pinnedPanel = document.createElement("div");
        pinnedPanel.className = "card bg-base-100 shadow px-3 py-1 text-sm flex-row items-center gap-2 max-w-[calc(100vw-5rem)]";
        layer.map.addPanel(pinnedPanel, "topright");
        // The game moves on (a cluster grows): light up what counts now.
        document.addEventListener("game:changed", drawPinned);
    }
    document.dispatchEvent(new CustomEvent("map:show"));
    drawPinned();
    const ids = [...new Set((layer.map.highlights.get("pinned") ?? []).flatMap((group) => group.ids))];
    if (ids.length > 0) layer.map.showRoutePoints(ids);
}

function unpinHighlight() {
    if (!pinned) return;
    pinned.layer.map.setHighlight([], "pinned");
    pinned = null;
    drawPinned();
}

function drawPinned() {
    if (!pinnedPanel) return;
    pinnedPanel.classList.toggle("hidden", !pinned);
    if (!pinned) return;
    const {layer, spec, teamId, label} = pinned;
    const groups = measureHighlight(layer, spec, teamId);
    layer.map.setHighlight(groups, "pinned");
    const text = textElement("span", groups.length ? label : `${label}: nothing to show yet`);
    text.className = "truncate";
    const close = textElement("button", "✕");
    close.type = "button";
    close.className = "btn btn-ghost btn-xs btn-square shrink-0";
    close.setAttribute("aria-label", "Stop showing it");
    close.addEventListener("click", unpinHighlight);
    pinnedPanel.replaceChildren(text, close);
}

/**
 * Panels redraw their lists as the game goes on (some every clock tick), and an
 * element taken away under the pointer never says the pointer left it. Then the
 * highlight moves to the element drawn in its place, which will say so; with none,
 * it goes. Panels call this after they redraw.
 */
function dropStaleHighlight(layer) {
    if (!highlightOwner || highlightOwner.isConnected) return;
    const key = highlightOwner.dataset.highlight;
    const next = [...document.querySelectorAll("[data-highlight]")].find((element) => element.dataset.highlight === key);
    if (next) {
        // Drawn again, as the map stands now: a cluster may have grown.
        highlightShows.get(next)();
    } else {
        highlightOwner = null;
        layer.map.setHighlight([]);
    }
}
