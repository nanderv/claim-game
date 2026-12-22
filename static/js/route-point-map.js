/**
 * Pick the route points of a goal or quest on the map (game/spec_forms.py): every multiple select of route
 * points (data-route-point-map, the map's data URL) gets a "Pick on the map" button. It opens the game's map
 * in a modal, where clicking a route point picks it or drops it again. The select keeps the value, as in
 * tag-select.js: the map only flips its options, and the tags follow.
 *
 * An option's value holds the keys of the route points it stands for (game/places.py): one option for all
 * route points of a name, so those are picked and dropped together. The modal closes with its ✕, Escape or
 * a click next to it.
 */
"use strict";

(() => {
    const PICKED_COLOR = "#16a34a";
    const MAP_ICON = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 4 3 6v14l6-2 6 2 6-2V4l-6 2-6-2zM9 4v14M15 6v14"/></svg>';
    const readJson = (id) => JSON.parse(document.getElementById(id)?.textContent ?? "null");
    setVocabulary(readJson("route-point-map-vocabulary"));
    const settings = readJson("route-point-map-settings");
    // The map data, fetched once per page however often a modal opens.
    const mapData = new Map();

    function enhanceAll() {
        for (const select of document.querySelectorAll("select[data-route-point-map]:not([data-map-enhanced])")) {
            select.dataset.mapEnhanced = "";
            const button = document.createElement("button");
            button.type = "button";
            button.className = "btn btn-xs btn-ghost self-start mt-1 gap-1";
            button.innerHTML = MAP_ICON;
            button.append("Pick on the map");
            button.addEventListener("click", () => open(select));
            (select.closest("[data-tag-select]") ?? select).after(button);
        }
    }
    window.enhanceRoutePointMaps = enhanceAll;
    enhanceAll();

    /** What the select is for: the name of its list, or its field's label. */
    function title(select) {
        const list = select.closest("[data-route-point-list]");
        if (list) return list.querySelector("input[type=text]")?.value.trim() || "List";
        const label = document.getElementById(`${select.id}_search`)?.labels?.[0] ?? select.labels?.[0];
        return label?.textContent.trim() || term("route_points", true);
    }

    function load(url) {
        if (!mapData.has(url)) {
            mapData.set(url, fetch(url, {credentials: "same-origin"}).then((response) => {
                if (!response.ok) throw new Error(`Loading map data failed: ${response.status}`);
                return response.json();
            }));
        }
        return mapData.get(url);
    }

    function open(select) {
        const dialog = element("dialog", "modal");
        const box = element("div", "modal-box w-11/12 max-w-5xl p-0 flex flex-col overflow-hidden");
        const header = element("div", "flex items-center gap-2 px-4 py-3 border-b border-base-300");
        const heading = element("h3", "font-bold text-lg flex-1 truncate", title(select));
        heading.id = `route-point-map-title-${select.id}`;
        dialog.setAttribute("aria-labelledby", heading.id);
        const count = element("span", "text-sm opacity-70 whitespace-nowrap");
        const close = element("button", "btn btn-sm btn-circle btn-ghost", "✕");
        close.type = "button";
        close.setAttribute("aria-label", "Close");
        close.addEventListener("click", () => dialog.close());
        header.append(heading, count, close);
        const mapElement = element("div", "h-[70vh] w-full");
        const hint = element("p", "text-sm opacity-70 px-4 py-2",
            `Click a ${term("route_point")} to pick it; click it again to drop it.`);
        box.append(header, mapElement, hint);
        // A click next to the box lands on the backdrop and closes the modal.
        const backdrop = element("form", "modal-backdrop");
        backdrop.method = "dialog";
        backdrop.append(element("button", "", "Close"));
        dialog.append(box, backdrop);
        // In the body, not in the setup form: a form may not hold another (the backdrop's).
        document.body.append(dialog);

        let view = null;
        dialog.addEventListener("close", () => {
            view?.leaflet.remove();
            dialog.remove();
        });
        dialog.showModal();

        const options = () => Array.from(select.options);
        const optionOf = (key) => options().find((o) => o.value.split(" ").includes(key));
        const picked = (key) => !!optionOf(key)?.selected;
        const showCount = () => {
            const n = options().filter((o) => o.selected).length;
            count.textContent = `${n} picked`;
        };
        showCount();

        load(select.dataset.routePointMap).then((data) => {
            if (!dialog.open) return;
            view = new MapView(mapElement, {showLandmarks: false, settings});
            view.render(data);
            // Only picking here: zones, lines and route points open no popups.
            view.leaflet.eachLayer((layer) => {
                layer.unbindPopup?.();
                layer.off?.("click");
            });
            const style = (entry) => view.setRoutePointStyle(entry.data.id,
                picked(entry.data.key) ? {color: PICKED_COLOR} : {});
            const restyle = () => {
                for (const entry of view.routePoints.values()) style(entry);
                // A ring as well, which shows also zoomed out where the circles are tiny.
                const ids = [...view.routePoints.values()].filter((e) => picked(e.data.key)).map((e) => e.data.id);
                view.setHighlight([{ids, color: PICKED_COLOR}]);
                showCount();
            };
            for (const entry of view.routePoints.values()) {
                const option = optionOf(entry.data.key);
                if (!option) continue; // not one this select offers
                entry.hitArea.bindTooltip(textElement("span", entry.data.name), {direction: "top"});
                entry.hitArea.on("click", () => {
                    option.selected = !option.selected;
                    select.dispatchEvent(new Event("change", {bubbles: true}));
                    restyle();
                });
            }
            restyle();
        }).catch((error) => {
            mapElement.replaceChildren(element("p", "p-4 text-error", error.message));
        });
    }

    function element(name, className = "", text = "") {
        const node = document.createElement(name);
        if (className) node.className = className;
        if (text) node.textContent = text;
        return node;
    }
})();
