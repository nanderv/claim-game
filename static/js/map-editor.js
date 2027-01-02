/*
 * The map editor (maps/views.py `editor`): change a map's places in place.
 *
 * Click a route point, landmark, line or zone to edit it in the panel. A
 * selected route point or landmark can be dragged to move it. The panel's
 * buttons add route points and landmarks (then click the map where they go),
 * and switch the map to picking route points for something:
 *
 * - a line's route points: each click puts the line on a route point or takes it off;
 * - a route point's neighbours: each click links or unlinks a route point;
 * - merging: the route point clicked takes the selected one over (maps/editing.py);
 * - tracing a line: it is redrawn straight through the route points clicked, in order.
 *
 * A line's shape can also be edited point by point ("shape" mode): drag a point
 * to move it, click it to remove it, drag or click the dot halfway between two
 * points to add one there, and click the map (or a route point) to extend the
 * line from its nearest end. Long imported lines have thousands of points, so
 * handles are only drawn for the points in view, and only once few enough are.
 * The new shape is saved as a whole with "Save shape".
 *
 * Every change is saved right away, one edit at a time (maps/editing.py), and the
 * server answers what changed, which is redrawn. Zones keep their shapes: only
 * their names and big zones change here.
 *
 * It draws the map itself instead of using MapView (map.js): places come and go
 * and move here, which MapView, made for playing, does not do.
 */
"use strict";

const EDITOR_SELECTED = "#f97316"; // the selected place, line or zone
const EDITOR_NEIGHBOUR = "#22c55e"; // the selected route point's neighbours
const EDITOR_LANDMARK = "#7c3aed";
const EDITOR_POINT = "#1e1e1e";
// A line's relative width (1-3) is drawn 2 + 2 * width pixels wide, as on the map (map.js).
const EDITOR_LINE_BASE_PX = 2;
const EDITOR_LINE_STEP_PX = 2;
const EDITOR_MAX_HANDLES = 400; // shape mode draws point handles once at most this many are in view
const EDITOR_PLACE_ZOOM = 16;

const EDITOR_MODES = {
    "add-route-point": "Click the map where the new route point goes.",
    "add-landmark": "Click the map where the new landmark goes.",
    "line-stops": "Click route points to put this line on them or take it off.",
    "neighbours": "Click route points to link them to this one as neighbours, or to unlink them.",
    "merge": "Click the route point to merge this one into. That one keeps its name and place.",
    "trace": "Click the line's route points in order. The line is redrawn straight through them, "
        + "and route points clicked one after the other become neighbours.",
    "shape": "Drag a point to move it, click it to remove it. Drag or click a small dot to add a point "
        + "there. Click the map or a route point to extend the line from its nearest end.",
};

class MapEditor {
    constructor(elementId, config) {
        this.config = config;
        this.leaflet = L.map(elementId);
        const tiles = JSON.parse(document.getElementById("map-tiles")?.textContent ?? "null") ?? {
            url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
            attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
            max_zoom: 19,
        };
        L.tileLayer(tiles.url, {maxZoom: tiles.max_zoom, attribution: tiles.attribution}).addTo(this.leaflet);

        // id -> data, as the map data and the editor's answers carry it (Model.to_dict).
        this.zones = new Map();
        this.lines = new Map();
        this.routePoints = new Map();
        this.landmarks = new Map();
        // id -> Leaflet layer
        this.zoneLayers = new Map();
        this.lineLayers = new Map();
        this.routePointMarkers = new Map();
        this.landmarkMarkers = new Map();
        this.groups = {
            zones: L.layerGroup().addTo(this.leaflet),
            lines: L.layerGroup().addTo(this.leaflet),
            routePoints: L.layerGroup().addTo(this.leaflet),
            landmarks: L.layerGroup().addTo(this.leaflet),
        };
        this.neighbourLayer = L.layerGroup().addTo(this.leaflet); // dashed links from the selected route point

        this.selected = null; // {kind: "route_point" | "landmark" | "line" | "zone", id}
        this.mode = "select"; // or one of EDITOR_MODES
        this.busy = false; // an edit is on its way: clicks wait for it
        this.trace = []; // "trace" mode: the route point ids clicked so far, in order
        this.traceLayer = L.layerGroup().addTo(this.leaflet);
        this.draft = null; // "shape" mode: the line's parts being edited, each a list of [longitude, latitude]
        this.draftHistory = []; // earlier drafts, for Undo
        this.handleLayer = L.layerGroup().addTo(this.leaflet);
        this.leaflet.on("moveend", () => {
            if (this.mode === "shape") this.drawHandles();
        });

        this.leaflet.on("click", (event) => {
            if (event.originalEvent?.target?.isConnected === false) return; // a re-rendered panel button
            this.mapClicked(event.latlng);
        });
        document.addEventListener("keydown", (event) => {
            // Not in shape or trace mode: Escape would throw away unsaved work there; they have Cancel.
            if (event.key === "Escape" && !["select", "shape", "trace"].includes(this.mode)) this.setMode("select");
        });
        this.panel = document.createElement("div");
        this.panel.className = "card bg-base-100 shadow p-3 text-sm w-80 max-w-[calc(100vw-5rem)] max-h-[80vh]"
            + " overflow-y-auto flex flex-col gap-2";
        const Panel = L.Control.extend({
            onAdd: () => {
                L.DomEvent.disableClickPropagation(this.panel);
                L.DomEvent.disableScrollPropagation(this.panel);
                return this.panel;
            },
        });
        new Panel({position: "topright"}).addTo(this.leaflet);
    }

    async start() {
        this.panel.replaceChildren(textElement("p", "Loading the map…"));
        const response = await fetch(this.config.mapDataUrl, {credentials: "same-origin"});
        if (!response.ok) {
            this.panel.replaceChildren(textElement("p", `Loading the map failed (${response.status}). Reload the page.`));
            return;
        }
        const data = await response.json();
        for (const zone of data.zones) this.zones.set(zone.id, zone);
        for (const line of data.lines) this.lines.set(line.id, line);
        for (const point of data.route_points) this.routePoints.set(point.id, point);
        for (const landmark of data.landmarks) this.landmarks.set(landmark.id, landmark);

        const places = [...data.route_points, ...data.landmarks].map((p) => [p.latitude, p.longitude]);
        if (places.length) {
            this.leaflet.fitBounds(places, {padding: [20, 20]});
        } else {
            this.leaflet.setView([20, 0], 2);
        }
        for (const id of this.zones.keys()) this.drawZone(id);
        for (const id of this.lines.keys()) this.drawLine(id);
        for (const id of this.routePoints.keys()) this.drawRoutePoint(id);
        for (const id of this.landmarks.keys()) this.drawLandmark(id);
        this.refresh();
    }

    // Drawing.

    drawZone(id) {
        this.zoneLayers.get(id)?.remove();
        const zone = this.zones.get(id);
        const layer = L.geoJSON({type: "Feature", properties: {}, geometry: zone.geometry}, {
            bubblingMouseEvents: false,
            // Zones may hold points too (a broken import); they should not hide the places.
            pointToLayer: (feature, latlng) => L.circleMarker(latlng, {radius: 2}),
        });
        layer.on("click", (event) => this.shapeClicked("zone", id, event.latlng));
        layer.bindTooltip(() => this.zoneLabel(this.zones.get(id)), {sticky: true});
        layer.addTo(this.groups.zones);
        this.zoneLayers.set(id, layer);
    }

    drawLine(id) {
        this.lineLayers.get(id)?.remove();
        const line = this.lines.get(id);
        // Stored as [longitude, latitude]; a line from a MultiLineString has several parts.
        const latLngs = (coords) => typeof coords[0] === "number" ? [coords[1], coords[0]] : coords.map(latLngs);
        const polyline = L.polyline((line.coords || []).map(latLngs), {
            color: line.color || "#000000", weight: lineWeight(line), bubblingMouseEvents: false,
        });
        polyline.on("click", (event) => this.shapeClicked("line", id, event.latlng));
        polyline.bindTooltip(() => this.lines.get(id)?.name ?? "", {sticky: true});
        polyline.addTo(this.groups.lines);
        this.lineLayers.set(id, polyline);
    }

    drawRoutePoint(id) {
        const point = this.routePoints.get(id);
        let marker = this.routePointMarkers.get(id);
        if (!marker) {
            marker = L.marker([point.latitude, point.longitude], {draggable: false, keyboard: false});
            marker.on("click", () => this.routePointClicked(id));
            marker.on("dragend", () => this.moved("route_point", id, marker));
            marker.addTo(this.groups.routePoints);
            this.routePointMarkers.set(id, marker);
        }
        marker.setLatLng([point.latitude, point.longitude]);
        setEditorTooltip(marker, point.name);
        marker.styleKey = null;
    }

    drawLandmark(id) {
        const landmark = this.landmarks.get(id);
        let marker = this.landmarkMarkers.get(id);
        if (!marker) {
            marker = L.marker([landmark.latitude, landmark.longitude], {draggable: false, keyboard: false});
            marker.on("click", () => this.landmarkClicked(id));
            marker.on("dragend", () => this.moved("landmark", id, marker));
            marker.addTo(this.groups.landmarks);
            this.landmarkMarkers.set(id, marker);
        }
        marker.setLatLng([landmark.latitude, landmark.longitude]);
        setEditorTooltip(marker, landmark.category ? `${landmark.name} (${landmark.category})` : landmark.name);
        marker.styleKey = null;
    }

    /** Restyle everything after the selection, the mode or the data changed, and redraw the panel. */
    refresh() {
        const sel = this.selected;
        const point = sel?.kind === "route_point" ? this.routePoints.get(sel.id) : null;
        const line = sel?.kind === "line" ? this.lines.get(sel.id) : null;
        const zone = sel?.kind === "zone" ? this.zones.get(sel.id) : null;
        const neighbours = new Set(point ? neighbourIdsOf(point) : []);
        // The selected line, or the lines the selected route point is on, stand out and the rest fade.
        const chosenLines = new Set(line ? [line.id] : lineIdsOf(point));

        for (const [id, layer] of this.zoneLayers) {
            const data = this.zones.get(id);
            const chosen = zone?.id === id;
            const sameBig = zone && data.big_zone && data.big_zone === zone.big_zone;
            // Zones show their own colour (Zone.color); the selected zone and its big zone get an orange edge.
            layer.setStyle({
                color: chosen || sameBig ? EDITOR_SELECTED : data.color || "#555555",
                weight: chosen ? 4 : sameBig ? 2 : 1,
                fillOpacity: data.color ? (chosen ? 0.4 : 0.25) : chosen ? 0.25 : sameBig ? 0.15 : 0.05,
                fillColor: data.color || (chosen || sameBig ? EDITOR_SELECTED : "#555555"),
            });
        }
        for (const [id, layer] of this.lineLayers) {
            const chosen = chosenLines.has(id);
            const data = this.lines.get(id);
            layer.setStyle({
                color: data.color || "#000000",
                weight: chosen ? lineWeight(data) + 4 : lineWeight(data),
                opacity: chosenLines.size && !chosen ? 0.35 : 0.9,
            });
            if (chosen) layer.bringToFront();
        }
        for (const [id, marker] of this.routePointMarkers) {
            const data = this.routePoints.get(id);
            const onLine = line && lineIdsOf(data).includes(line.id);
            this.style(marker, {
                fill: onLine ? (line.color || EDITOR_POINT) : EDITOR_POINT,
                ring: point?.id === id ? EDITOR_SELECTED : neighbours.has(id) ? EDITOR_NEIGHBOUR : "#ffffff",
                selected: point?.id === id,
                dimmed: Boolean(line && !onLine),
            });
            // Only the selected place moves, so a click elsewhere never drags a place by accident.
            this.setDraggable(marker, point?.id === id && this.mode === "select");
        }
        for (const [id, marker] of this.landmarkMarkers) {
            const chosen = sel?.kind === "landmark" && sel.id === id;
            this.style(marker, {
                fill: EDITOR_LANDMARK, ring: chosen ? EDITOR_SELECTED : "#ffffff", selected: chosen, landmark: true,
                dimmed: Boolean(line),
            });
            this.setDraggable(marker, chosen && this.mode === "select");
        }

        this.neighbourLayer.clearLayers();
        if (point) {
            for (const id of neighbours) {
                const other = this.routePoints.get(id);
                if (!other) continue;
                L.polyline([[point.latitude, point.longitude], [other.latitude, other.longitude]], {
                    color: EDITOR_NEIGHBOUR, weight: 3, dashArray: "6 6", interactive: false,
                }).addTo(this.neighbourLayer);
            }
        }
        this.leaflet.getContainer().style.cursor = this.mode.startsWith("add-") ? "crosshair" : "";
        this.renderPanel();
    }

    style(marker, {fill, ring, selected = false, dimmed = false, landmark = false}) {
        const key = JSON.stringify([fill, ring, selected, dimmed, landmark]);
        if (marker.styleKey === key) return;
        marker.styleKey = key;
        const size = selected ? 24 : 18;
        const span = document.createElement("span");
        span.style.setProperty("--editor-fill", fill);
        span.style.setProperty("--editor-ring", ring);
        const classes = ["editor-place", landmark && "landmark", selected && "selected", dimmed && "dimmed"];
        marker.setIcon(L.divIcon({
            html: span, className: classes.filter(Boolean).join(" "), iconSize: [size, size],
        }));
        marker.setZIndexOffset(selected ? 1000 : landmark ? 100 : 0);
    }

    setDraggable(marker, draggable) {
        if (!marker.dragging) return;
        if (draggable) marker.dragging.enable(); else marker.dragging.disable();
    }

    // Clicks.

    select(kind, id, {pan = false} = {}) {
        this.selected = kind ? {kind, id} : null;
        if (this.mode !== "add-route-point" && this.mode !== "add-landmark") this.leaveMode("select");
        this.refresh();
        if (pan) this.show(kind, id);
    }

    show(kind, id) {
        if (kind === "route_point" || kind === "landmark") {
            const data = (kind === "route_point" ? this.routePoints : this.landmarks).get(id);
            this.leaflet.setView([data.latitude, data.longitude], Math.max(this.leaflet.getZoom(), EDITOR_PLACE_ZOOM));
        } else {
            const layer = (kind === "line" ? this.lineLayers : this.zoneLayers).get(id);
            const bounds = layer?.getBounds();
            if (bounds?.isValid()) this.leaflet.fitBounds(bounds, {padding: [40, 40]});
        }
    }

    setMode(mode) {
        this.leaveMode(mode);
        this.refresh();
    }

    /** Switch to `mode`, dropping what tracing or shape editing had not saved. */
    leaveMode(mode) {
        const line = this.selected?.kind === "line" ? this.selected.id : null;
        if (this.mode === "shape" && mode !== "shape" && line !== null && this.lines.has(line)) {
            this.drawLine(line); // back to the saved shape
        }
        this.mode = mode;
        this.trace = [];
        this.traceLayer.clearLayers();
        this.handleLayer.clearLayers();
        if (mode === "shape") {
            this.draft = lineParts(this.lines.get(line));
            this.draftHistory = [];
            this.drawHandles();
        } else {
            this.draft = null;
        }
    }

    mapClicked(latlng) {
        if (this.busy) return;
        if (this.mode === "add-route-point") {
            this.addRoutePoint(latlng);
        } else if (this.mode === "add-landmark") {
            this.addLandmark(latlng);
        } else if (this.mode === "shape") {
            this.extendDraft(latlng);
        } else if (this.mode === "select") {
            this.select(null);
        }
    }

    /** A line or zone was clicked: select it, or in an add mode add the place there. */
    shapeClicked(kind, id, latlng) {
        if (this.busy) return;
        if (this.mode.startsWith("add-") || this.mode === "shape") {
            this.mapClicked(latlng);
        } else if (this.mode === "select") {
            this.select(kind, id);
        }
    }

    async routePointClicked(id) {
        if (this.busy) return;
        const sel = this.selected;
        if (this.mode === "line-stops" && sel?.kind === "line") {
            const lines = lineIdsOf(this.routePoints.get(id));
            const wanted = lines.includes(sel.id) ? lines.filter((l) => l !== sel.id) : [...lines, sel.id];
            await this.edit({op: "route_point.save", id, lines: wanted});
        } else if (this.mode === "neighbours" && sel?.kind === "route_point") {
            if (id === sel.id) return;
            const current = neighbourIdsOf(this.routePoints.get(sel.id));
            const wanted = current.includes(id) ? current.filter((n) => n !== id) : [...current, id];
            await this.edit({op: "route_point.save", id: sel.id, neighbours: wanted});
        } else if (this.mode === "merge" && sel?.kind === "route_point") {
            if (id === sel.id) return;
            const removed = this.routePoints.get(sel.id);
            const kept = this.routePoints.get(id);
            const yes = await askConfirm(
                `“${removed.name}” goes, and “${kept.name}” takes over its lines, neighbours and any claims games `
                + "have on it. Where a team holds both in one game, only its claim on the kept one stays.",
                {title: `Merge “${removed.name}” into “${kept.name}”?`, confirmLabel: "Merge"});
            if (!yes) return;
            if (await this.edit({op: "route_point.merge", keep: id, remove: sel.id})) {
                this.select("route_point", id);
            }
        } else if (this.mode === "trace" && sel?.kind === "line") {
            this.trace.push(id);
            this.drawTrace();
            this.renderPanel();
        } else if (this.mode.startsWith("add-") || this.mode === "shape") {
            this.mapClicked(L.latLng(this.routePoints.get(id).latitude, this.routePoints.get(id).longitude));
        } else {
            this.select("route_point", id);
        }
    }

    landmarkClicked(id) {
        if (this.busy) return;
        if (this.mode === "select") this.select("landmark", id);
    }

    async moved(kind, id, marker) {
        const {lat, lng} = marker.getLatLng();
        const op = kind === "route_point" ? "route_point.save" : "landmark.save";
        if (!await this.edit({op, id, latitude: lat, longitude: lng})) {
            const data = (kind === "route_point" ? this.routePoints : this.landmarks).get(id);
            marker.setLatLng([data.latitude, data.longitude]); // not saved: back where it was
        }
    }

    async addRoutePoint(latlng) {
        const name = editorInput("text", "");
        name.maxLength = 200;
        const error = textElement("p", "");
        error.className = "text-error text-sm hidden";
        const value = await openDialog({
            title: "Add a route point",
            body: [dialogField("Name", name), error],
            actions: [{label: "Cancel", value: () => null},
                {label: "Add", primary: true, value: () => name.value.trim() || fail(error, "Give it a name.")}],
        });
        if (!value) return;
        const result = await this.edit({
            op: "route_point.save", name: value, latitude: latlng.lat, longitude: latlng.lng,
            // A new stop on the selected line goes on that line.
            ...(this.selected?.kind === "line" ? {lines: [this.selected.id]} : {}),
        });
        if (result?.created) {
            this.mode = "select";
            this.select("route_point", result.created.id);
        }
    }

    async addLandmark(latlng) {
        const name = editorInput("text", "");
        name.maxLength = 200;
        const category = editorInput("text", "");
        category.maxLength = 100;
        category.setAttribute("list", this.categoryList().id);
        const error = textElement("p", "");
        error.className = "text-error text-sm hidden";
        const value = await openDialog({
            title: "Add a landmark",
            body: [dialogField("Name", name), dialogField("Category (optional)", category), error],
            actions: [{label: "Cancel", value: () => null}, {
                label: "Add", primary: true,
                value: () => name.value.trim() ? {name: name.value, category: category.value}
                    : fail(error, "Give it a name."),
            }],
        });
        if (!value) return;
        const result = await this.edit({op: "landmark.save", ...value, latitude: latlng.lat, longitude: latlng.lng});
        if (result?.created) {
            this.mode = "select";
            this.select("landmark", result.created.id);
        }
    }

    // Saving.

    /** Send one edit (maps/editing.py) and redraw what changed; the answer, or null after saying what went wrong. */
    async edit(edit) {
        this.busy = true;
        try {
            const response = await fetch(this.config.editUrl, {
                method: "POST", credentials: "same-origin", body: JSON.stringify(edit),
                headers: {"X-CSRFToken": this.config.csrfToken, "Content-Type": "application/json"},
            });
            const result = await response.json().catch(() => ({}));
            if (!response.ok) {
                await showMessage(result.error || `Saving failed (${response.status}).`, "Not saved");
                return null;
            }
            this.applyChanges(result);
            return result;
        } catch (error) {
            await showMessage("Could not reach the server. Try again.", "Not saved");
            return null;
        } finally {
            this.busy = false;
        }
    }

    applyChanges(result) {
        for (const zone of result.zones) {
            this.zones.set(zone.id, zone);
        }
        for (const line of result.lines) {
            this.lines.set(line.id, line);
            this.drawLine(line.id);
        }
        for (const id of result.removed.lines) {
            this.lines.delete(id);
            this.lineLayers.get(id)?.remove();
            this.lineLayers.delete(id);
        }
        for (const point of result.route_points) {
            this.routePoints.set(point.id, point);
            this.drawRoutePoint(point.id);
        }
        for (const landmark of result.landmarks) {
            this.landmarks.set(landmark.id, landmark);
            this.drawLandmark(landmark.id);
        }
        for (const id of result.removed.route_points) {
            this.routePoints.delete(id);
            this.routePointMarkers.get(id)?.remove();
            this.routePointMarkers.delete(id);
        }
        for (const id of result.removed.landmarks) {
            this.landmarks.delete(id);
            this.landmarkMarkers.get(id)?.remove();
            this.landmarkMarkers.delete(id);
        }
        const sel = this.selected;
        if (sel && !this.dataOf(sel.kind).has(sel.id)) {
            this.selected = null;
            if (!this.mode.startsWith("add-")) this.mode = "select";
        }
        this.refresh();
    }

    dataOf(kind) {
        return {route_point: this.routePoints, landmark: this.landmarks, line: this.lines, zone: this.zones}[kind];
    }

    // The panel.

    renderPanel() {
        // Keep what is being typed when the panel redraws for something else (e.g. a drag).
        const focused = document.activeElement;
        const typing = this.panel.contains(focused) && focused.dataset.key
            ? {key: focused.dataset.key, value: focused.value} : null;

        const back = textElement("a", "← Maps");
        back.href = this.config.backUrl;
        back.className = "link";
        const title = textElement("strong", `Edit ${this.config.mapName}`);
        title.className = "text-base";
        this.panel.replaceChildren(back, title);

        const tools = document.createElement("div");
        tools.className = "flex flex-wrap gap-1";
        for (const [mode, label] of [["add-route-point", "Add route point"], ["add-landmark", "Add landmark"]]) {
            const button = editorButton(label, () => this.setMode(this.mode === mode ? "select" : mode),
                this.mode === mode ? "btn-primary" : "");
            tools.append(button);
        }
        tools.append(editorButton("Add line", () => this.addLine()));
        this.panel.append(tools, this.searchBox(), this.layerToggles());

        if (this.mode !== "select") {
            const banner = document.createElement("div");
            banner.className = "alert alert-info py-2 flex items-center gap-2";
            const text = textElement("span", EDITOR_MODES[this.mode]);
            text.className = "flex-1";
            if (this.mode === "trace" || this.mode === "shape") {
                text.textContent += this.mode === "trace" ? ` (${this.trace.length} so far)` : this.shapeNote();
                banner.classList.add("flex-wrap");
                const undo = editorButton("Undo", () => this.undo());
                undo.disabled = this.mode === "trace" ? !this.trace.length : !this.draftHistory.length;
                const save = editorButton(this.mode === "trace" ? "Save line" : "Save shape",
                    () => this.mode === "trace" ? this.saveTrace() : this.saveShape(), "btn-primary");
                banner.append(text, undo, editorButton("Cancel", () => this.setMode("select")), save);
            } else {
                banner.append(text, editorButton(this.mode.startsWith("add-") ? "Cancel" : "Done",
                    () => this.setMode("select")));
            }
            this.panel.append(banner);
        }

        const sel = this.selected;
        const section = document.createElement("div");
        section.className = "flex flex-col gap-2 border-t border-base-300 pt-2";
        if (!sel) {
            const help = textElement("p", "Click a route point, landmark, line or zone to edit it. "
                + "Drag a selected route point or landmark to move it. Every change is saved right away.");
            help.className = "opacity-70";
            section.append(help, textElement("p", `${this.routePoints.size} route points, ${this.landmarks.size}`
                + ` landmarks, ${this.lines.size} lines, ${this.zones.size} zones.`));
        } else if (sel.kind === "route_point") {
            this.routePointSection(section, this.routePoints.get(sel.id));
        } else if (sel.kind === "landmark") {
            this.landmarkSection(section, this.landmarks.get(sel.id));
        } else if (sel.kind === "line") {
            this.lineSection(section, this.lines.get(sel.id));
        } else {
            this.zoneSection(section, this.zones.get(sel.id));
        }
        this.panel.append(section);

        if (typing) {
            const input = this.panel.querySelector(`[data-key="${CSS.escape(typing.key)}"]`);
            if (input) {
                input.value = typing.value;
                input.focus();
            }
        }
    }

    searchBox() {
        const list = document.createElement("datalist");
        list.id = "map-editor-search";
        this.searchTargets = new Map();
        const add = (kind, label, data) => {
            let text = `${data.name} (${label})`;
            if (this.searchTargets.has(text)) text = `${data.name} (${label} ${data.id})`;
            this.searchTargets.set(text, {kind, id: data.id});
            list.append(new Option(text));
        };
        for (const point of sortByName(this.routePoints.values())) add("route_point", "route point", point);
        for (const landmark of sortByName(this.landmarks.values())) add("landmark", "landmark", landmark);
        for (const line of sortByName(this.lines.values())) add("line", "line", line);
        for (const zone of sortByName(this.zones.values())) add("zone", "zone", zone);
        const input = editorInput("search", "");
        input.className = "input input-sm w-full";
        input.placeholder = "Find a place, line or zone…";
        input.setAttribute("aria-label", "Find a place, line or zone");
        input.setAttribute("list", list.id);
        input.addEventListener("change", () => {
            const target = this.searchTargets.get(input.value);
            if (target) this.select(target.kind, target.id, {pan: true});
        });
        const box = document.createElement("div");
        box.append(input, list);
        return box;
    }

    layerToggles() {
        const box = document.createElement("div");
        box.className = "flex flex-wrap gap-x-3 gap-y-1";
        for (const [key, label] of [["zones", "Zones"], ["lines", "Lines"], ["routePoints", "Route points"],
            ["landmarks", "Landmarks"]]) {
            const option = document.createElement("label");
            option.className = "flex items-center gap-1 cursor-pointer";
            const box_ = document.createElement("input");
            box_.type = "checkbox";
            box_.className = "checkbox checkbox-xs";
            box_.checked = this.leaflet.hasLayer(this.groups[key]);
            box_.addEventListener("change", () => {
                if (box_.checked) this.groups[key].addTo(this.leaflet); else this.groups[key].remove();
            });
            option.append(box_, textElement("span", label));
            box.append(option);
        }
        return box;
    }

    heading(kind, name) {
        const box = document.createElement("div");
        const label = textElement("div", kind);
        label.className = "text-xs uppercase opacity-60";
        const title = textElement("strong", name);
        title.className = "text-base [overflow-wrap:anywhere]";
        box.append(label, title);
        return box;
    }

    /** A text field with a button that saves it (also on Enter). */
    nameField(label, key, value, save, {maxLength = 200, list = null, button = "Rename"} = {}) {
        const form = document.createElement("form");
        form.className = "flex flex-col gap-1";
        const text = textElement("span", label);
        text.className = "text-xs opacity-70";
        const row = document.createElement("div");
        row.className = "flex gap-1";
        const input = editorInput("text", value);
        input.className = "input input-sm flex-1 min-w-0";
        input.maxLength = maxLength;
        input.required = true;
        input.dataset.key = key;
        input.setAttribute("aria-label", label);
        if (list) input.setAttribute("list", list.id);
        const submit = textElement("button", button);
        submit.type = "submit";
        submit.className = "btn btn-sm";
        row.append(input, submit);
        form.append(text, row);
        form.addEventListener("submit", (event) => {
            event.preventDefault();
            if (input.value.trim() && input.value.trim() !== value) save(input.value.trim());
        });
        return form;
    }

    routePointSection(section, point) {
        section.append(this.heading("Route point", point.name));
        section.append(this.nameField("Name", `rp-name-${point.id}`, point.name,
            (name) => this.edit({op: "route_point.save", id: point.id, name})));
        section.append(this.zoneNote(point.zone));

        const lines = sortByName(this.lines.values());
        const onLines = lineIdsOf(point);
        const linesBox = document.createElement("fieldset");
        linesBox.className = "flex flex-col gap-1";
        linesBox.append(legend(`Lines (${onLines.length})`));
        if (!lines.length) linesBox.append(textElement("p", "The map has no lines."));
        for (const line of lines) {
            const option = document.createElement("label");
            option.className = "flex items-center gap-2 cursor-pointer";
            const check = document.createElement("input");
            check.type = "checkbox";
            check.className = "checkbox checkbox-xs";
            check.checked = onLines.includes(line.id);
            check.addEventListener("change", () => this.edit({
                op: "route_point.save", id: point.id,
                lines: check.checked ? [...onLines, line.id] : onLines.filter((id) => id !== line.id),
            }));
            option.append(check, swatch(line.color), textElement("span", line.name));
            linesBox.append(option);
        }
        section.append(linesBox);

        const neighbours = neighbourIdsOf(point).map((id) => this.routePoints.get(id)).filter(Boolean);
        const nbBox = document.createElement("div");
        nbBox.className = "flex flex-col gap-1";
        nbBox.append(legend(`Neighbours (${neighbours.length})`));
        const list = document.createElement("ul");
        list.className = "flex flex-col gap-0.5";
        for (const other of sortByName(neighbours)) {
            const item = document.createElement("li");
            item.className = "flex items-center gap-1";
            const link = editorButton(other.name, () => this.select("route_point", other.id, {pan: true}), "btn-ghost");
            link.classList.add("flex-1", "justify-start", "font-normal");
            const unlink = editorButton("Unlink", () => this.edit({
                op: "route_point.save", id: point.id,
                neighbours: neighbourIdsOf(point).filter((id) => id !== other.id),
            }), "btn-ghost");
            unlink.title = `Unlink ${other.name}`;
            item.append(link, unlink);
            list.append(item);
        }
        nbBox.append(list, editorButton(this.mode === "neighbours" ? "Done linking" : "Link neighbours on the map",
            () => this.setMode(this.mode === "neighbours" ? "select" : "neighbours")));
        section.append(nbBox, this.propertiesForm(point));

        const actions = document.createElement("div");
        actions.className = "flex flex-wrap gap-1 border-t border-base-300 pt-2";
        const merge = editorButton("Merge into another…", () => this.setMode("merge"));
        merge.title = "Remove this route point and give its lines, neighbours and claims to another";
        actions.append(merge, editorButton("Delete", async () => {
            const yes = await askConfirm(`“${point.name}” is removed from the map, with its links to its neighbours.`,
                {title: "Delete this route point?", confirmLabel: "Delete"});
            if (yes) await this.edit({op: "route_point.delete", id: point.id});
        }, "btn-error btn-outline"));
        section.append(actions, this.positionNote(point));
    }

    /** A route point's properties as JSON text. What is wrong with it shows below, and the text stays to be fixed. */
    propertiesForm(point) {
        const form = document.createElement("form");
        form.className = "flex flex-col gap-1";
        const properties = textElement("textarea", JSON.stringify(point.properties || {}, null, 2));
        properties.className = "textarea textarea-sm w-full font-mono";
        properties.rows = 5;
        properties.spellcheck = false;
        properties.dataset.key = `rp-properties-${point.id}`;
        properties.setAttribute("aria-label", "Properties (JSON)");
        const note = textElement("p", "For example {\"museum\": true, \"platforms\": 4}. Goals and quests can count "
            + "route points by their properties.");
        note.className = "text-xs opacity-70";
        const error = textElement("p", "");
        error.className = "hidden text-sm text-error";
        error.setAttribute("role", "alert");
        const save = textElement("button", "Save properties");
        save.type = "submit";
        save.className = "btn btn-sm self-end";
        form.append(legend("Properties (JSON)"), properties, note, error, save);
        form.addEventListener("submit", (event) => {
            event.preventDefault();
            let value;
            try {
                value = JSON.parse(properties.value.trim() || "{}");
            } catch (problem) {
                fail(error, `This is not valid JSON: ${problem.message}`);
                return;
            }
            if (value === null || typeof value !== "object" || Array.isArray(value)) {
                fail(error, "The properties should be a JSON object, like {\"museum\": true}.");
                return;
            }
            error.classList.add("hidden");
            this.edit({op: "route_point.save", id: point.id, properties: value});
        });
        return form;
    }

    landmarkSection(section, landmark) {
        section.append(this.heading("Landmark", landmark.name));
        const form = document.createElement("form");
        form.className = "flex flex-col gap-2";
        const field = (label, input) => {
            const wrapper = document.createElement("label");
            wrapper.className = "flex flex-col gap-1";
            const text = textElement("span", label);
            text.className = "text-xs opacity-70";
            wrapper.append(text, input);
            return wrapper;
        };
        const name = editorInput("text", landmark.name);
        name.className = "input input-sm w-full";
        name.maxLength = 200;
        name.required = true;
        name.dataset.key = `lm-name-${landmark.id}`;
        const category = editorInput("text", landmark.category);
        category.dataset.key = `lm-category-${landmark.id}`;
        category.className = "input input-sm w-full";
        category.maxLength = 100;
        category.setAttribute("list", this.categoryList().id);
        const description = textElement("textarea", landmark.description);
        description.className = "textarea textarea-sm w-full";
        description.rows = 3;
        description.dataset.key = `lm-description-${landmark.id}`;
        const save = textElement("button", "Save");
        save.type = "submit";
        save.className = "btn btn-sm btn-primary self-end";
        form.append(field("Name", name), field("Category", category), field("Description", description), save);
        form.addEventListener("submit", (event) => {
            event.preventDefault();
            this.edit({op: "landmark.save", id: landmark.id, name: name.value, category: category.value,
                description: description.value});
        });
        section.append(form, this.zoneNote(landmark.zone));
        const actions = document.createElement("div");
        actions.className = "flex flex-wrap gap-1 border-t border-base-300 pt-2";
        actions.append(editorButton("Delete", async () => {
            const yes = await askConfirm(`“${landmark.name}” is removed from the map. Bounties already made of it `
                + "in games stay.", {title: "Delete this landmark?", confirmLabel: "Delete"});
            if (yes) await this.edit({op: "landmark.delete", id: landmark.id});
        }, "btn-error btn-outline"));
        section.append(actions, this.positionNote(landmark));
    }

    lineSection(section, line) {
        section.append(this.heading("Line", line.name));
        section.append(this.nameField("Name", `line-name-${line.id}`, line.name,
            (name) => this.edit({op: "line.save", id: line.id, name})));

        const look = document.createElement("div");
        look.className = "flex items-end gap-2";
        const color = editorInput("color", line.color || "#000000");
        color.className = "w-10 h-8 cursor-pointer";
        color.setAttribute("aria-label", "Colour");
        color.addEventListener("change", () => this.edit({op: "line.save", id: line.id, color: color.value}));
        const width = document.createElement("select");
        width.className = "select select-sm flex-1";
        width.setAttribute("aria-label", "Width");
        for (const [value, label] of [[1, "Thin"], [2, "Medium"], [3, "Thick"]]) {
            const option = new Option(label, value);
            option.selected = (line.width || 1) === value;
            width.append(option);
        }
        width.addEventListener("change", () => this.edit({op: "line.save", id: line.id, width: Number(width.value)}));
        const colorLabel = document.createElement("label");
        colorLabel.className = "flex flex-col gap-1 text-xs opacity-70";
        colorLabel.append("Colour", color);
        const widthLabel = document.createElement("label");
        widthLabel.className = "flex flex-col gap-1 text-xs opacity-70 flex-1";
        widthLabel.append("Width", width);
        look.append(colorLabel, widthLabel);
        section.append(look);

        const shape = document.createElement("div");
        shape.className = "flex flex-col gap-1";
        const points = lineParts(line)?.reduce((sum, part) => sum + part.length, 0);
        shape.append(legend(points === undefined ? "Shape: too deeply nested to edit here"
            : `Shape: ${points} points`));
        const shapeButtons = document.createElement("div");
        shapeButtons.className = "flex flex-wrap gap-1";
        const trace = editorButton("Draw through route points", () => this.setMode("trace"),
            this.mode === "trace" ? "btn-primary" : "");
        trace.title = "Replace the shape with straight segments through the route points you click, in order";
        const edit = editorButton("Edit shape", () => this.setMode("shape"), this.mode === "shape" ? "btn-primary" : "");
        edit.title = "Move, add and remove the line's points";
        edit.disabled = points === undefined;
        shapeButtons.append(trace, edit);
        shape.append(shapeButtons);
        section.append(shape);

        const stops = sortByName([...this.routePoints.values()].filter((p) => lineIdsOf(p).includes(line.id)));
        const box = document.createElement("div");
        box.className = "flex flex-col gap-1";
        box.append(legend(`Route points on this line (${stops.length})`));
        const picking = this.mode === "line-stops";
        const pick = editorButton(picking ? "Done picking" : "Pick route points on the map",
            () => this.setMode(picking ? "select" : "line-stops"), picking ? "btn-primary" : "");
        pick.title = "Each route point you click gets this line, or loses it";
        box.append(pick);
        const list = document.createElement("ul");
        list.className = "flex flex-col gap-0.5";
        for (const stop of stops) {
            const item = document.createElement("li");
            item.className = "flex items-center gap-1";
            const link = editorButton(stop.name, () => this.select("route_point", stop.id, {pan: true}), "btn-ghost");
            link.classList.add("flex-1", "justify-start", "font-normal");
            const off = editorButton("Take off", () => this.edit({
                op: "route_point.save", id: stop.id, lines: lineIdsOf(stop).filter((id) => id !== line.id),
            }), "btn-ghost");
            off.title = `Take ${line.name} off ${stop.name}`;
            item.append(link, off);
            list.append(item);
        }
        box.append(list);
        const note = textElement("p", "A route point added while this line is selected goes on it. Games count "
            + "the route points a line stops at. A new shape links those next to each other along it as "
            + "neighbours, and unlinks those it no longer has next to each other (unless another line does).");
        note.className = "text-xs opacity-60";
        const actions = document.createElement("div");
        actions.className = "flex flex-wrap gap-1 border-t border-base-300 pt-2";
        actions.append(editorButton("Delete", async () => {
            const yes = await askConfirm(`“${line.name}” is removed from the map and from the ${stops.length} route `
                + "points it stops at. Goals and quests that name it find no route points on it any more. Route points "
                + "it has next to each other stop being neighbours, unless another line has them next to each other.",
            {title: "Delete this line?", confirmLabel: "Delete"});
            if (yes) await this.edit({op: "line.delete", id: line.id});
        }, "btn-error btn-outline"));
        section.append(box, note, actions);
    }

    // Lines: adding, tracing through route points and editing their shape.

    async addLine() {
        const name = editorInput("text", "");
        name.maxLength = 200;
        const color = editorInput("color", "#e11d48");
        const error = textElement("p", "");
        error.className = "text-error text-sm hidden";
        const value = await openDialog({
            title: "Add a line",
            body: [dialogField("Name", name), dialogField("Colour", color), error],
            actions: [{label: "Cancel", value: () => null}, {
                label: "Add", primary: true,
                value: () => name.value.trim() ? {name: name.value, color: color.value} : fail(error, "Give it a name."),
            }],
        });
        if (!value) return;
        const result = await this.edit({op: "line.save", ...value});
        if (result?.created) {
            this.select("line", result.created.id);
            this.setMode("trace"); // a new line has no shape yet
        }
    }

    drawTrace() {
        this.traceLayer.clearLayers();
        const line = this.lines.get(this.selected?.id);
        const latLngs = this.trace.map((id) => this.routePoints.get(id)).filter(Boolean)
            .map((p) => [p.latitude, p.longitude]);
        if (!latLngs.length) return;
        L.polyline(latLngs, {color: line?.color || "#000000", weight: 4, dashArray: "8 6", interactive: false})
            .addTo(this.traceLayer);
        latLngs.forEach((latLng, index) => L.marker(latLng, {
            interactive: false, keyboard: false,
            icon: L.divIcon({className: "route-point-label", html: textElement("span", String(index + 1)).outerHTML,
                iconSize: null}),
        }).addTo(this.traceLayer));
    }

    async saveTrace() {
        if (this.trace.length < 2) {
            await showMessage("Click at least two route points to draw the line through.");
            return;
        }
        const id = this.selected.id;
        if (await this.edit({op: "line.trace", id, route_points: this.trace})) this.setMode("select");
    }

    undo() {
        if (this.mode === "trace") {
            this.trace.pop();
            this.drawTrace();
            this.renderPanel();
        } else if (this.mode === "shape" && this.draftHistory.length) {
            this.draft = this.draftHistory.pop();
            this.drawHandles();
        }
    }

    shapeNote() {
        const total = this.draft.reduce((sum, part) => sum + part.length, 0);
        return this.tooManyHandles ? ` Zoom in to see its points (${total} in all).` : ` ${total} points.`;
    }

    /** Remember the draft for Undo before changing it. */
    keepDraft() {
        this.draftHistory.push(this.draft.map((part) => part.map((point) => [...point])));
        if (this.draftHistory.length > 100) this.draftHistory.shift();
    }

    /** Redraw the draft line and the handles for its points in view. */
    drawHandles() {
        const line = this.lineLayers.get(this.selected?.id);
        if (!line || !this.draft) return;
        line.setLatLngs(this.draft.map((part) => part.map(([lng, lat]) => [lat, lng])));
        this.handleLayer.clearLayers();
        const view = this.leaflet.getBounds().pad(0.1);
        const inView = (point) => view.contains([point[1], point[0]]);
        let count = 0;
        for (const part of this.draft) count += part.filter(inView).length;
        this.tooManyHandles = count > EDITOR_MAX_HANDLES;
        if (!this.tooManyHandles) {
            this.draft.forEach((part, p) => part.forEach((point, i) => {
                if (inView(point)) this.vertexHandle(p, i);
                const next = part[i + 1];
                if (next && (inView(point) || inView(next))) this.midpointHandle(p, i);
            }));
        }
        this.renderPanel();
    }

    vertexHandle(p, i) {
        const [lng, lat] = this.draft[p][i];
        const marker = L.marker([lat, lng], {
            draggable: true, keyboard: false, zIndexOffset: 2000, title: "Drag to move, click to remove",
            icon: L.divIcon({className: "editor-vertex", iconSize: [12, 12]}),
        });
        marker.on("dragstart", () => this.keepDraft());
        marker.on("drag", () => {
            const {lat: newLat, lng: newLng} = marker.getLatLng();
            this.draft[p][i] = [newLng, newLat];
            this.lineLayers.get(this.selected.id)
                ?.setLatLngs(this.draft.map((part) => part.map(([x, y]) => [y, x])));
        });
        marker.on("dragend", () => this.drawHandles());
        marker.on("click", () => this.removeVertex(p, i));
        marker.addTo(this.handleLayer);
    }

    midpointHandle(p, i) {
        const [lng1, lat1] = this.draft[p][i];
        const [lng2, lat2] = this.draft[p][i + 1];
        const marker = L.marker([(lat1 + lat2) / 2, (lng1 + lng2) / 2], {
            draggable: true, keyboard: false, zIndexOffset: 1900, title: "Drag or click to add a point here",
            icon: L.divIcon({className: "editor-vertex editor-midpoint", iconSize: [10, 10]}),
        });
        let inserted = false; // a drag may end in a click too: add the point once
        const insert = () => {
            if (inserted) return;
            inserted = true;
            const {lat, lng} = marker.getLatLng();
            this.keepDraft();
            this.draft[p].splice(i + 1, 0, [lng, lat]);
            this.drawHandles();
        };
        marker.on("dragend", insert);
        marker.on("click", insert);
        marker.addTo(this.handleLayer);
    }

    removeVertex(p, i) {
        const part = this.draft[p];
        if (part.length <= 2 && this.draft.length === 1) {
            showToast("A line needs at least two points.", {kind: "alert-warning"});
            return;
        }
        this.keepDraft();
        part.splice(i, 1);
        if (part.length < 2) this.draft.splice(p, 1); // a part of one point is no line: it goes
        this.drawHandles();
    }

    /** Add a point at the nearest end of the line (or start the line when it has no shape yet). */
    extendDraft(latlng) {
        this.keepDraft();
        const point = [latlng.lng, latlng.lat];
        if (!this.draft.length) {
            this.draft.push([point]);
        } else {
            const here = this.leaflet.latLngToLayerPoint(latlng);
            const distance = ([lng, lat]) => here.distanceTo(this.leaflet.latLngToLayerPoint([lat, lng]));
            let best = null;
            this.draft.forEach((part, p) => {
                for (const atStart of [true, false]) {
                    const d = distance(atStart ? part[0] : part[part.length - 1]);
                    if (!best || d < best.d) best = {d, p, atStart};
                }
            });
            const part = this.draft[best.p];
            if (best.atStart) part.unshift(point); else part.push(point);
        }
        this.drawHandles();
    }

    async saveShape() {
        const parts = this.draft.filter((part) => part.length);
        if (!parts.length || parts.some((part) => part.length < 2)) {
            await showMessage("Every part of a line needs at least two points: click the map to add another.");
            return;
        }
        const coords = parts.length === 1 ? parts[0] : parts;
        if (await this.edit({op: "line.save", id: this.selected.id, coords})) this.setMode("select");
    }

    zoneSection(section, zone) {
        section.append(this.heading("Zone", this.zoneLabel(zone)));
        section.append(this.nameField("Name", `zone-name-${zone.id}`, zone.name,
            (name) => this.edit({op: "zone.save", id: zone.id, name})));
        const bigZones = [...new Set([...this.zones.values()].map((z) => z.big_zone).filter(Boolean))].sort();
        const list = document.createElement("datalist");
        list.id = "map-editor-big-zones";
        for (const name of bigZones) list.append(new Option(name));
        section.append(list, this.nameField("Big zone", `zone-big-${zone.id}`, zone.big_zone,
            (big) => this.edit({op: "zone.save", id: zone.id, big_zone: big}), {list, button: "Move"}));
        const note = textElement("p", "Type another big zone's name to move this zone to it, or a new name.");
        note.className = "text-xs opacity-60";
        section.append(note, this.zoneColorField("Colour", zone.color,
            (color) => this.edit({op: "zone.save", id: zone.id, color})));
        if (zone.big_zone) {
            const colors = new Set([...this.zones.values()].filter((z) => z.big_zone === zone.big_zone)
                .map((z) => z.color || ""));
            section.append(this.zoneColorField(`Colour of all of big zone “${zone.big_zone}”`,
                colors.size === 1 ? zone.color : "",
                (color) => this.edit({op: "big_zone.color", big_zone: zone.big_zone, color}),
                colors.size > 1 ? "Its zones differ" : null));
        }
        if (zone.big_zone) {
            const count = [...this.zones.values()].filter((z) => z.big_zone === zone.big_zone).length;
            section.append(this.nameField(`Rename big zone “${zone.big_zone}” (all ${count} of its zones)`,
                `big-rename-${zone.big_zone}`, zone.big_zone,
                (name) => this.edit({op: "big_zone.rename", old: zone.big_zone, new: name})));
        }
        const counts = textElement("p", `${[...this.routePoints.values()].filter((p) => p.zone === zone.id).length}`
            + ` route points and ${[...this.landmarks.values()].filter((l) => l.zone === zone.id).length} landmarks`
            + " in this zone. Its shape stays as imported.");
        counts.className = "text-xs opacity-60";
        section.append(counts);
    }

    /** A colour picker that saves on change, and a button back to the default look (no colour). */
    zoneColorField(label, value, save, stateText = null) {
        const box = document.createElement("div");
        box.className = "flex flex-col gap-1";
        const text = textElement("span", label);
        text.className = "text-xs opacity-70";
        const row = document.createElement("div");
        row.className = "flex items-center gap-2";
        const color = editorInput("color", value || "#3388ff"); // Leaflet's blue: what zones without one look like
        color.className = "w-10 h-8 cursor-pointer";
        color.setAttribute("aria-label", label);
        color.addEventListener("change", () => save(color.value));
        const state = textElement("span", stateText ?? (value || "Default (blue on the map)"));
        state.className = "text-xs opacity-60 flex-1";
        row.append(color, state);
        if (value || stateText) row.append(editorButton("No colour", () => save("")));
        box.append(text, row);
        return box;
    }

    zoneLabel(zone) {
        if (!zone) return "";
        return zone.big_zone && zone.big_zone !== zone.name ? `${zone.big_zone}: ${zone.name}` : zone.name;
    }

    zoneNote(zoneId) {
        const note = document.createElement("p");
        note.className = "text-xs opacity-70";
        const zone = this.zones.get(zoneId);
        if (!zone) {
            note.textContent = "Zone: unknown";
            return note;
        }
        const link = editorButton(this.zoneLabel(zone), () => this.select("zone", zone.id), "btn-link");
        link.classList.add("p-0", "h-auto", "min-h-0");
        note.append("Zone: ", link);
        return note;
    }

    positionNote(place) {
        const note = textElement("p", `${place.latitude.toFixed(6)}, ${place.longitude.toFixed(6)}. `
            + "Drag it on the map to move it; it then joins the zone it lands in.");
        note.className = "text-xs opacity-60";
        return note;
    }

    /** A <datalist> of the landmark categories on the map, in the page once. */
    categoryList() {
        let list = document.getElementById("map-editor-categories");
        if (!list) {
            list = document.createElement("datalist");
            list.id = "map-editor-categories";
            document.body.append(list);
        }
        const categories = [...new Set([...this.landmarks.values()].map((l) => l.category).filter(Boolean))].sort();
        list.replaceChildren(...categories.map((name) => new Option(name)));
        return list;
    }
}

/** Drawn width of a line in pixels, from its relative width 1-3. */
function lineWeight(line) {
    return EDITOR_LINE_BASE_PX + (line?.width || 1) * EDITOR_LINE_STEP_PX;
}

/**
 * A copy of the line's shape as a list of parts, each a list of [longitude, latitude]: one part for a
 * plain line, several for one imported from a MultiLineString. Undefined for anything nested deeper.
 */
function lineParts(line) {
    const coords = line?.coords || [];
    if (!coords.length) return [];
    const isPoint = (value) => Array.isArray(value) && typeof value[0] === "number";
    if (isPoint(coords[0])) return [coords.map(([lng, lat]) => [lng, lat])];
    if (coords.every((part) => Array.isArray(part) && part.every(isPoint))) {
        return coords.map((part) => part.map(([lng, lat]) => [lng, lat]));
    }
    return undefined;
}

function lineIdsOf(point) {
    return (point?.lines || []).map((line) => line?.id).filter((id) => typeof id === "number");
}

function neighbourIdsOf(point) {
    return (point?.neighbours || []).map((nb) => nb?.id).filter((id) => typeof id === "number");
}

function sortByName(items) {
    return [...items].sort((a, b) => (a.name || "").localeCompare(b.name || "", undefined, {numeric: true}));
}

function setEditorTooltip(marker, text) {
    if (marker.getTooltip()) {
        marker.setTooltipContent(textElement("span", text));
    } else {
        marker.bindTooltip(textElement("span", text), {direction: "top", offset: [0, -8]});
    }
}

function legend(text) {
    const element = textElement("span", text);
    element.className = "text-xs font-semibold opacity-70";
    return element;
}

function swatch(color) {
    const element = document.createElement("span");
    element.className = "inline-block w-3 h-3 rounded-sm shrink-0";
    element.style.background = color || "#000000";
    return element;
}

function editorInput(type, value) {
    const input = document.createElement("input");
    input.type = type;
    input.value = value ?? "";
    return input;
}

function editorButton(label, onClick, kind = "") {
    const element = textElement("button", label);
    element.type = "button";
    element.className = `btn btn-xs ${kind}`;
    element.addEventListener("click", onClick);
    return element;
}

/** Show `message` under a dialog's fields and keep it open. */
function fail(element, message) {
    element.textContent = message;
    element.classList.remove("hidden");
    return undefined;
}
