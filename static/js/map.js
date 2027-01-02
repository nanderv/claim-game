/*
 * MapView draws one map (zones, lines, route points and bounties) with Leaflet.
 *
 * The map page uses it on its own and draws the map's landmarks as bounty pins
 * (only for those allowed to see them, see maps/views.py). The game page uses it as the base layer and
 * adds GameLayer (game.js) on top, which colours route points by team, adds
 * claim and move buttons to popups through setRoutePointActions and
 * setBountyActions, draws dropped challenges that have a location (addChallenge) and
 * where teams are with setTeamMarkers.
 *
 * A route point claimed by several teams is drawn as a pie: one slice per
 * team (L.SemiCircle, static/vendor/leaflet-semicircle). The full circle stays
 * underneath for the outline, the popup and clicks; the slices ignore the mouse.
 *
 * Zones are clickable too and lie under everything, so a click just next to a
 * small route point, bounty or team would open the zone instead. Every
 * clickable therefore reaches HIT_MARGIN pixels past what is drawn: route
 * points and member dots get an invisible bigger circle, bounty and team icons
 * a transparent margin (.hit-margin, map_page.html).
 */
"use strict";

const NEUTRAL_COLOR = "rgb(30,30,30)";
const LINE_PLAIN_COLOR = "#000000"; // lines when their colours are switched off (MapSettings)
// A line's relative width (1-3) is drawn LINE_WIDTH_BASE_PX + width * LINE_WIDTH_STEP_PX wide: 4, 6 or 8 px.
const LINE_WIDTH_BASE_PX = 2;
const LINE_WIDTH_STEP_PX = 2;
const ROUTE_POINT_RADIUS = 80; // metres
const ROUTE_POINT_FILL = 1.0;
const PLACE_ZOOM = 16; // zoom in at least this far to show a place
const HIT_MARGIN = 10; // pixels a click may miss a route point, bounty, team or member dot by
const LABEL_MAX_LENGTH = 2; // route point labels (Map.route_point_labels) only for names this short, e.g. "14"
const LABEL_MIN_RADIUS_PX = 9; // ...and only once the circle is this big (18 px across), so they do not pile up
const CLAIM_NUMBER_MIN_RADIUS_PX = 16; // claim numbers (one per slice) need a bigger circle
const PANEL_BOTTOM_GAP_PX = 24; // a panel stops this far above the map's bottom edge (fitPanel), clear of the attribution
const PANEL_MIN_HEIGHT_PX = 160;
const HIGHLIGHT_MARGIN_PX = 5; // a highlight ring (setHighlight) sits this far outside the circle ...
const HIGHLIGHT_MIN_RADIUS_PX = 7; // ... and is at least this big
// The selected place (setSelected) has a few thin yellow arcs around it, with a dark edge so they
// also show on a light map. They go just outside a highlight ring, so both can show.
const SELECTED_COLOR = "#facc15";
const SELECTED_EDGE_COLOR = "#422006";
const SELECTED_WEIGHT_PX = 3;
const SELECTED_ARCS = 4;
const SELECTED_ARC_SHARE = 0.55; // how much of the circle the arcs cover; the rest is the gaps
const SELECTED_MARGIN_PX = 9; // the arcs sit this far outside the circle
const SELECTED_PIN_RADIUS_PX = 25; // around a bounty's or challenge's pin ...
const SELECTED_PIN_OFFSET_PX = 18; // ... whose middle is this far above its spot
const CLAIM_NUMBER_DISTANCE = 0.55; // how far out from the centre a slice's number sits, as a share of the radius

/**
 * The time in the game, in ms. Game pages replace it (GameLayer.start): a simulated game may have a
 * clock of its own. Whatever compares with a time of the game asks this, not Date.now().
 */
let gameNow = () => Date.now();

class MapView {
    constructor(elementId, {showLandmarks = true, settings = null} = {}) {
        this.showLandmarks = showLandmarks;
        // A game's map display settings (Game.map_display_settings), in place of the map's own.
        this.settings = settings;
        this.routePointRadius = ROUTE_POINT_RADIUS;
        this.routePointFill = ROUTE_POINT_FILL;
        this.lineColorsShown = true;
        // Per-map settings (Map.DISPLAY_SETTINGS), set in render() from the map data or the game's settings.
        this.showLines = true;
        this.showNeighbours = false;
        this.routePointLabels = false; // the map allows them (Map.route_point_labels)
        this.routePointLabelsShown = true; // and the player has not switched them off (MapSettings)
        this.claimNumbersShown = false; // numbers in the pie slices (winner takes all; MapSettings)
        this.showRoutePointZones = false;
        this.zoneNames = new Map();
        this.zoneRawNames = new Map(); // zone id -> its own name, as goals and quests name it
        this.highlights = new Map(); // what lights up (setHighlight) -> [{ids, color}]
        this.selected = null; // {kind, id} of the place ringed as selected (setSelected)
        this.lines = []; // [{data, polyline}]
        this.leaflet = L.map(elementId);
        // The server's tile settings (MAP_TILES in settings.py), from the page.
        const tiles = JSON.parse(document.getElementById("map-tiles")?.textContent ?? "null") ?? {
            url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
            attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
            max_zoom: 19,
        };
        L.tileLayer(tiles.url, {maxZoom: tiles.max_zoom, attribution: tiles.attribution}).addTo(this.leaflet);

        // id -> {data, marker, actions}
        this.routePoints = new Map();
        this.bounties = new Map();
        this.bountyLayer = L.layerGroup().addTo(this.leaflet);
        this.challenges = new Map(); // challenges with a location: id -> {data, marker, actions}
        this.challengeLayer = L.layerGroup().addTo(this.leaflet);
        // Team markers sit above route points and bounties; members' dots just below them.
        // They are only drawn on top: clicks on them go to the place underneath (see placeClick).
        // From the bottom: zones (overlayPane, 400), team trails, lines, route points (their
        // circles and pie slices), then invisible hit areas around the route points. Trails go
        // under the map's own lines and route points so a team walking past does not hide them.
        this.leaflet.createPane("trails").style.zIndex = 401;
        this.leaflet.createPane("lines").style.zIndex = 402;
        this.leaflet.createPane("routePoints").style.zIndex = 403;
        this.leaflet.createPane("hitAreas").style.zIndex = 404;
        this.leaflet.on("zoomend", () => {
            this.updateHitAreas();
            this.drawHighlights();
        });
        // Route point labels: above the circles and their hit areas, and never in the way of clicks.
        const labelPane = this.leaflet.createPane("labels");
        labelPane.style.zIndex = 420;
        labelPane.style.pointerEvents = "none";
        this.labelLayer = L.layerGroup().addTo(this.leaflet);
        // Rings around the route points a goal or quest is about (setHighlight): above the circles, never in the way.
        const highlightPane = this.leaflet.createPane("highlights");
        highlightPane.style.zIndex = 410;
        highlightPane.style.pointerEvents = "none";
        this.highlightLayer = L.layerGroup().addTo(this.leaflet);
        // The arcs around the selected place: above the highlight rings, never in the way.
        const selectedPane = this.leaflet.createPane("selected");
        selectedPane.style.zIndex = 411;
        selectedPane.style.pointerEvents = "none";
        this.selectedLayer = L.layerGroup().addTo(this.leaflet);
        // Without a card (setCard) the selected place is the one whose popup is open.
        this.leaflet.on("popupopen", ({popup}) => {
            const place = this.placeOfPopup(popup);
            if (place) this.setSelected(place);
        });
        this.leaflet.on("popupclose", ({popup}) => {
            if (this.placeOfPopup(popup)) this.setSelected(null);
        });
        this.claimNumberLayer = L.layerGroup().addTo(this.leaflet);
        this.leaflet.createPane("members").style.zIndex = 640;
        this.trailLayer = L.layerGroup().addTo(this.leaflet);
        this.leaflet.createPane("teams").style.zIndex = 650;
        this.memberLayer = L.layerGroup().addTo(this.leaflet);
        this.teamLayer = L.layerGroup().addTo(this.leaflet);
    }

    async load(dataUrl) {
        const response = await fetch(dataUrl, {credentials: "same-origin"});
        if (!response.ok) {
            throw new Error(`Loading map data failed: ${response.status}`);
        }
        const data = await response.json();
        this.render(data);
        return data;
    }

    render(data) {
        const settings = {...data.map, ...this.settings};
        const showZones = settings.show_zones ?? true;
        this.showLines = settings.show_lines ?? true;
        this.showNeighbours = settings.show_neighbours ?? false;
        this.routePointLabels = settings.route_point_labels ?? false;
        const showSmallZones = settings.show_small_zones ?? true;
        // Zone id -> its name as shown ("Big: small", or just "Big" without show_small_zones).
        this.zoneNames = new Map(data.zones.map((zone) => [zone.id,
            showSmallZones || !zone.big_zone ? `${zone.big_zone}: ${zone.name}` : zone.big_zone]));
        this.zoneRawNames = new Map(data.zones.map((zone) => [zone.id, zone.name]));
        this.zoneBigNames = new Map(data.zones.filter((zone) => zone.big_zone).map((zone) => [zone.id, zone.big_zone]));
        this.showRoutePointZones = settings.show_route_point_zones ?? false;
        this.shownProperties = settings.shown_properties ?? [];
        // Leaflet needs a view before shapes can be added.
        const positions = data.route_points.map((p) => [p.latitude, p.longitude]);
        if (positions.length > 0) {
            this.leaflet.fitBounds(positions, {padding: [20, 20]});
        } else {
            // A map without route points yet: the whole world, not one country.
            this.leaflet.setView([20, 0], 2);
        }

        // Without showZones the zones are not drawn; route point popups can still name them.
        for (const zone of showZones ? data.zones : []) {
            // A zone without a colour (Zone.color) keeps Leaflet's default blue.
            L.geoJSON({type: "Feature", properties: zone.properties, geometry: zone.geometry},
                zone.color ? {style: {color: zone.color, fillColor: zone.color}} : {})
                .bindPopup(textElement("div", this.zoneNames.get(zone.id)))
                .addTo(this.leaflet);
        }

        this.lines = [];
        for (const line of data.lines) {
            // Coordinates are stored as [longitude, latitude]. A line imported from a
            // MultiLineString has several parts, each a list of those; Leaflet draws them as one line.
            // Without showLines a line is only drawn: clicks go through to the zone underneath.
            const latLngs = (coords) => typeof coords[0] === "number" ? [coords[1], coords[0]] : coords.map(latLngs);
            const polyline = L.polyline(line.coords.map(latLngs), {
                pane: "lines",
                color: this.lineColor(line),
                weight: LINE_WIDTH_BASE_PX + (line.width || 1) * LINE_WIDTH_STEP_PX,
                interactive: this.showLines,
            });
            if (this.showLines) {
                polyline.bindPopup(textElement("div", line.name));
            }
            polyline.addTo(this.leaflet);
            this.lines.push({data: line, polyline});
        }

        for (const point of data.route_points) {
            const marker = L.circle([point.latitude, point.longitude], {
                pane: "routePoints", radius: this.routePointRadius, fill: true, fillOpacity: this.routePointFill,
                color: NEUTRAL_COLOR,
            }).addTo(this.leaflet);
            const slices = L.layerGroup().addTo(this.leaflet);
            const hitArea = L.circleMarker(marker.getLatLng(), {pane: "hitAreas", stroke: false, fillOpacity: 0})
                .on("click", (e) => this.placeClick(e))
                .addTo(this.leaflet);
            const name = (point.name || "").trim();
            const label = this.routePointLabels && name && [...name].length <= LABEL_MAX_LENGTH
                ? L.marker(marker.getLatLng(), {
                    pane: "labels", interactive: false, keyboard: false,
                    icon: L.divIcon({className: "route-point-label", html: textElement("span", name).outerHTML, iconSize: null}),
                })
                : null;
            this.routePoints.set(point.id, {data: point, marker, slices, hitArea, label, numbers: [], actions: null});
        }
        // After all route points are in, so a popup can link to its neighbours.
        for (const id of this.routePoints.keys()) {
            this.updatePopup(id);
        }
        this.updateHitAreas();

        if (this.showLandmarks) {
            this.setBounties(data.landmarks);
        }
    }

    /** Replace the bounty markers shown on the map. */
    setBounties(bounties) {
        this.bountyLayer.clearLayers();
        this.bounties = new Map();
        for (const bounty of bounties) {
            this.addBounty(bounty);
        }
    }

    /** Show one more bounty (nothing happens if it is already shown). */
    addBounty(bounty) {
        if (this.bounties.has(bounty.id)) return;
        const marker = L.marker([bounty.latitude, bounty.longitude], {icon: bountyIcon(bounty), title: bounty.name})
            .on("click", () => this.card && this.openPlace("bounty", bounty.id)) // without a card its popup opens
            .addTo(this.bountyLayer);
        this.bounties.set(bounty.id, {data: bounty, marker, actions: null});
        this.updateBountyPopup(bounty.id);
    }

    /** Replace a shown bounty's details (e.g. its coins after doubling). */
    updateBounty(bounty) {
        const entry = this.bounties.get(bounty.id);
        if (!entry) return;
        entry.data = bounty;
        entry.marker.setIcon(bountyIcon(bounty));
        this.updateBountyPopup(bounty.id);
    }

    /** Take a bounty off the map (e.g. when a team won it). */
    removeBounty(id) {
        const entry = this.bounties.get(id);
        if (!entry) return;
        this.bountyLayer.removeLayer(entry.marker);
        this.bounties.delete(id);
    }

    /** Extra popup content (e.g. a move button) shown under a bounty's details. */
    setBountyActions(id, element) {
        const entry = this.bounties.get(id);
        if (!entry) return;
        entry.actions = element;
        this.updateBountyPopup(id);
    }

    updateBountyPopup(id) {
        const {data, marker, actions} = this.bounties.get(id);
        const popup = document.createElement("div");
        popup.append(textElement("h3", data.name));
        if (data.category) {
            const category = textElement("p", data.category);
            category.className = "text-sm opacity-70";
            popup.append(category);
        }
        if (data.description) {
            popup.append(textElement("p", data.description));
        }
        if (actions) {
            popup.append(actions);
        }
        this.present("bounty", id, marker, popup);
    }

    /** Replace the challenges shown on the map (those without a location are left out). */
    setChallenges(challenges) {
        this.challengeLayer.clearLayers();
        this.challenges = new Map();
        for (const challenge of challenges) this.addChallenge(challenge);
    }

    /** Show one more challenge (nothing happens if it is already shown or has no location). */
    addChallenge(challenge) {
        if (this.challenges.has(challenge.id) || challenge.latitude == null || challenge.longitude == null) return;
        const marker = L.marker([challenge.latitude, challenge.longitude], {
            icon: challengeIcon({marker: challenge.marker}), title: challenge.name,
        }).on("click", () => this.card && this.openPlace("challenge", challenge.id))
            .addTo(this.challengeLayer);
        this.challenges.set(challenge.id, {data: challenge, marker, actions: null});
        this.updateChallengePopup(challenge.id);
    }

    /** Take a challenge off the map (e.g. when a team won it). */
    removeChallenge(id) {
        const entry = this.challenges.get(id);
        if (!entry) return;
        this.challengeLayer.removeLayer(entry.marker);
        this.challenges.delete(id);
    }

    /** Extra popup content (e.g. the helpdesk's award buttons) under a challenge's details. */
    setChallengeActions(id, element) {
        const entry = this.challenges.get(id);
        if (!entry) return;
        entry.actions = element;
        this.updateChallengePopup(id);
    }

    updateChallengePopup(id) {
        const {data, marker, actions} = this.challenges.get(id);
        this.present("challenge", id, marker, challengePopup(data, actions));
    }

    /**
     * Show where teams are: a list of {team: {name, color}, latitude, longitude,
     * place, label, stale}. Teams with the same `place` share a spot and are
     * spread around it so none hides another. `label` is the tooltip (the team
     * name by default); stale markers are drawn faded but stay visible.
     */
    setTeamMarkers(markers) {
        this.teamLayer.clearLayers();
        const byPlace = new Map();
        for (const marker of markers) {
            byPlace.set(marker.place, [...(byPlace.get(marker.place) || []), marker]);
        }
        for (const group of byPlace.values()) {
            group.forEach((m, i) => {
                const [dx, dy] = group.length === 1 ? [0, 0] : ringOffset(i, group.length);
                L.marker([m.latitude, m.longitude], {
                    pane: "teams",
                    icon: teamIcon(m.team, dx, dy),
                    title: m.team.name,
                    opacity: m.stale ? STALE_OPACITY : 1,
                }).bindTooltip(textElement("span", m.label || m.team.name), {direction: "top", offset: [dx, dy - 10]})
                    .on("click", (e) => this.placeClick(e, m.place))
                    .addTo(this.teamLayer);
            });
        }
    }

    /** Draw lines in their own colour (true), or all in LINE_PLAIN_COLOR (false). */
    setLineColorsShown(shown) {
        this.lineColorsShown = shown;
        for (const {data, polyline} of this.lines) {
            polyline.setStyle({color: this.lineColor(data)});
        }
    }

    lineColor(line) {
        return this.lineColorsShown && line.color ? line.color : LINE_PLAIN_COLOR;
    }

    /** How big (radius in metres) and how solid (fill opacity, 0-1) route point circles are drawn. */
    setRoutePointLook({radius = this.routePointRadius, fill = this.routePointFill} = {}) {
        this.routePointRadius = radius;
        this.routePointFill = fill;
        for (const [id, entry] of this.routePoints) {
            entry.marker.setRadius(radius);
            this.setRoutePointStyle(id, entry.style);
        }
        this.updateHitAreas();
    }

    /** Show the numbers route point styles carry in their slices (true), or hide them (false). */
    setClaimNumbersShown(shown) {
        this.claimNumbersShown = shown;
        this.updateHitAreas();
    }

    /** Show route point labels (true), or hide them (false); only matters when the map has them. */
    setRoutePointLabelsShown(shown) {
        this.routePointLabelsShown = shown;
        this.updateHitAreas();
    }

    /** A route point's drawn radius in pixels at the current zoom. */
    routePointPixels(marker) {
        const center = marker.getLatLng();
        const edge = L.latLng(center.lat + marker.getRadius() / 111320, center.lng); // ~111 km per degree of latitude
        return this.leaflet.latLngToLayerPoint(center).distanceTo(this.leaflet.latLngToLayerPoint(edge));
    }

    /** Size route points' hit areas to their circle plus HIT_MARGIN (route points are sized in metres, so this changes with zoom). */
    updateHitAreas() {
        for (const entry of this.routePoints.values()) {
            const {marker, hitArea, label} = entry;
            const pixels = this.routePointPixels(marker);
            hitArea.setRadius(pixels + HIT_MARGIN);
            this.showClaimNumbers(entry, pixels);
            // Labels only fit once the circle is big enough; zoomed out they would cover each other.
            if (!label) continue;
            if (this.routePointLabelsShown && pixels >= LABEL_MIN_RADIUS_PX) {
                this.labelLayer.addLayer(label);
            } else {
                this.labelLayer.removeLayer(label);
            }
        }
        this.drawSelected(); // its ring is sized to the circle too
    }

    /**
     * Colour a route point. `color` alone fills the whole circle; `slices`
     * ([{color, start, stop}], compass degrees: 0 is north, clockwise) draws a
     * pie instead, with `color` as the outline. A slice's `label` (or the
     * style's, for a full circle) is a number drawn in it while claim numbers
     * are shown (setClaimNumbersShown).
     */
    setRoutePointStyle(id, style = {}) {
        const entry = this.routePoints.get(id);
        if (!entry) return;
        // Route points re-render often (coins, clock ticks); keep unchanged pies.
        const key = JSON.stringify([style, this.routePointRadius, this.routePointFill]);
        if (entry.styleKey === key) return;
        entry.style = style;
        entry.styleKey = key;
        const {color = NEUTRAL_COLOR, slices = []} = style;
        entry.slices.clearLayers();
        entry.marker.setStyle({color, fillOpacity: slices.length ? 0 : this.routePointFill});
        for (const slice of slices) {
            L.semiCircle(entry.marker.getLatLng(), {
                pane: "routePoints", radius: this.routePointRadius, startAngle: slice.start, stopAngle: slice.stop,
                stroke: false, fillColor: slice.color, fillOpacity: this.routePointFill, interactive: false,
            }).addTo(entry.slices);
        }
        this.setClaimNumbers(entry, style, slices);
    }

    /** The numbers in a route point's slices: in the middle of each, or the centre of a full circle. */
    setClaimNumbers(entry, style, slices) {
        for (const number of entry.numbers) this.claimNumberLayer.removeLayer(number);
        const center = entry.marker.getLatLng();
        const at = (degrees, share) => {
            const metres = this.routePointRadius * share;
            const radians = degrees * Math.PI / 180; // compass: 0 is north, clockwise
            return L.latLng(
                center.lat + metres * Math.cos(radians) / 111320,
                center.lng + metres * Math.sin(radians) / (111320 * Math.cos(center.lat * Math.PI / 180)),
            );
        };
        const placed = slices.length
            ? slices.filter((s) => s.label != null).map((s) => [s.label, at((s.start + s.stop) / 2, CLAIM_NUMBER_DISTANCE)])
            // A full circle: in the centre, or under the route point's own label.
            : style.label != null ? [[style.label, entry.label ? at(180, CLAIM_NUMBER_DISTANCE) : center]] : [];
        entry.numbers = placed.map(([text, latLng]) => L.marker(latLng, {
            pane: "labels", interactive: false, keyboard: false,
            icon: L.divIcon({className: "route-point-label claim-number", html: textElement("span", String(text)).outerHTML,
                iconSize: null}),
        }));
        this.showClaimNumbers(entry, this.routePointPixels(entry.marker));
    }

    /** Put a route point's claim numbers on the map while they are on and fit (`pixels`: its radius). */
    showClaimNumbers(entry, pixels) {
        const shown = this.claimNumbersShown && pixels >= CLAIM_NUMBER_MIN_RADIUS_PX;
        for (const number of entry.numbers) {
            if (shown) this.claimNumberLayer.addLayer(number);
            else this.claimNumberLayer.removeLayer(number);
        }
    }

    /** Extra popup content (e.g. a claim button) shown under a route point's details. */
    setRoutePointActions(id, element) {
        const entry = this.routePoints.get(id);
        if (!entry) return;
        entry.actions = element;
        this.updatePopup(id);
    }

    /** A zone's own name (not as shown): what goals and quests name it by. */
    zoneName(id) {
        return this.zoneRawNames.get(id);
    }

    /** The big zone a zone lies in, or undefined: what big zone goals and quests name it by. */
    bigZoneName(id) {
        return this.zoneBigNames.get(id);
    }

    /**
     * Ring route points to show what a goal or quest is about: `groups` is
     * [{ids, color}]; [] takes the rings away. `key` says what they show, so rings of
     * one kind (the claims of rewards to pick) stay while those of another come and go.
     */
    setHighlight(groups, key = "hover") {
        if (groups.length) this.highlights.set(key, groups);
        else this.highlights.delete(key);
        this.drawHighlights();
    }

    /** Pan and zoom to show these route points (ids). */
    showRoutePoints(ids) {
        const points = ids.map((id) => this.routePoints.get(id)?.data).filter(Boolean)
            .map((data) => [data.latitude, data.longitude]);
        if (points.length) this.leaflet.fitBounds(points, {padding: [60, 60], maxZoom: PLACE_ZOOM});
    }

    drawHighlights() {
        this.highlightLayer.clearLayers();
        for (const {ids, color} of [...this.highlights.values()].flat()) {
            for (const id of ids) {
                const entry = this.routePoints.get(id);
                if (!entry) continue;
                // Sized in pixels, so the ring shows also zoomed out where the circles are tiny.
                const radius = Math.max(this.routePointPixels(entry.marker) + HIGHLIGHT_MARGIN_PX, HIGHLIGHT_MIN_RADIUS_PX);
                L.circleMarker(entry.marker.getLatLng(), {
                    pane: "highlights", radius, color, weight: 5, opacity: 1, fill: false, interactive: false,
                }).addTo(this.highlightLayer);
            }
        }
    }

    /** Put arcs around the selected place ({kind, id}), or none for null. */
    setSelected(place) {
        this.selected = place;
        this.drawSelected();
    }

    drawSelected() {
        this.selectedLayer.clearLayers();
        const {kind, id} = this.selected ?? {};
        const entry = this.placesOf(kind).get(id);
        if (!entry) return;
        let center = entry.marker.getLatLng();
        let radius = SELECTED_PIN_RADIUS_PX;
        if (kind === "route_point") {
            radius = this.routePointPixels(entry.marker) + SELECTED_MARGIN_PX;
        } else {
            // A pin's tip is on its spot: ring the whole pin.
            const point = this.leaflet.latLngToLayerPoint(center).subtract([0, SELECTED_PIN_OFFSET_PX]);
            center = this.leaflet.layerPointToLatLng(point);
        }
        radius = Math.round(radius); // as Leaflet draws it, so the arcs come out even
        const step = 2 * Math.PI * radius / SELECTED_ARCS;
        const arc = step * SELECTED_ARC_SHARE;
        for (const [color, weight] of [[SELECTED_EDGE_COLOR, SELECTED_WEIGHT_PX + 1.5], [SELECTED_COLOR, SELECTED_WEIGHT_PX]]) {
            L.circleMarker(center, {
                pane: "selected", radius, color, weight, opacity: 1, fill: false, interactive: false, lineCap: "round",
                // The circle starts at its left: half a gap first puts the gaps left, right, above and below.
                dashArray: `${arc} ${step - arc}`, dashOffset: `${(arc - step) / 2}`,
            }).addTo(this.selectedLayer);
        }
    }

    /** The place ({kind, id}) a popup belongs to, or null (a zone's or line's). */
    placeOfPopup(popup) {
        for (const kind of ["route_point", "bounty", "challenge"]) {
            for (const [id, {marker}] of this.placesOf(kind)) {
                if (marker.getPopup() === popup) return {kind, id};
            }
        }
        return null;
    }

    /** Ids of a route point's neighbours ({id, name}) that are on the map. */
    neighbourIds(data) {
        const ids = new Set();
        for (const {id} of data.neighbours || []) {
            if (this.routePoints.has(id) && this.routePoints.get(id).data !== data) ids.add(id);
        }
        return [...ids];
    }

    /** The properties of a route point that this map or game shows, each as its text (propertyText). */
    propertyTexts(data) {
        return this.shownProperties.map((name) => propertyText(name, data.properties?.[name])).filter(Boolean);
    }

    updatePopup(id) {
        const {data, marker, actions} = this.routePoints.get(id);
        const popup = document.createElement("div");
        popup.append(textElement("h3", data.name));
        const lineNames = (data.lines || []).map((l) => l.name).join(", ");
        const zoneName = this.showRoutePointZones ? this.zoneNames.get(data.zone) : null;
        if (zoneName) {
            popup.append(textElement("p", `Zone: ${zoneName}`));
        }
        if (this.showLines && lineNames) {
            popup.append(textElement("p", `Lines: ${lineNames}`));
        }
        for (const text of this.propertyTexts(data)) popup.append(textElement("p", text));
        const neighbours = this.showNeighbours ? this.neighbourIds(data) : [];
        if (neighbours.length > 0) {
            const list = textElement("p", "Neighbours: ");
            neighbours.forEach((neighbourId, i) => {
                if (i > 0) list.append(", ");
                const link = textElement("a", this.routePoints.get(neighbourId).data.name);
                link.href = "#";
                link.className = "link";
                link.addEventListener("click", (e) => {
                    e.preventDefault();
                    this.showPlace("route_point", neighbourId);
                });
                list.append(link);
            });
            popup.append(list);
        }
        if (actions) {
            popup.append(actions);
        }
        this.present("route_point", id, marker, popup);
    }

    /**
     * Lines behind teams: [{key, color, points: [{latitude, longitude, at, fade}]}],
     * oldest point first. `fade` runs from 0 (now) to 1 (end of the trail); each
     * piece of the line is drawn fainter the older it is.
     *
     * A trail is drawn again only when it changed (its colour, or its first or
     * last point), so one team moving does not redraw every team's trail; with
     * `redrawAll`, every trail is, so their fading moves on.
     */
    setTrails(trails, {redrawAll = false} = {}) {
        const drawn = this.trailGroups ?? new Map(); // key -> {signature, group}
        this.trailGroups = new Map();
        for (const {key, color, points} of trails) {
            const first = points[0], last = points[points.length - 1];
            const signature = `${color}|${points.length}|${first.at}|${last.at}`;
            const old = drawn.get(key);
            drawn.delete(key);
            if (old && old.signature === signature && !redrawAll) {
                this.trailGroups.set(key, old);
                continue;
            }
            if (old) this.trailLayer.removeLayer(old.group);
            const group = L.layerGroup();
            for (let i = 1; i < points.length; i++) {
                const [from, to] = [points[i - 1], points[i]];
                L.polyline([[from.latitude, from.longitude], [to.latitude, to.longitude]], {
                    // A dotted line: positions arrive every so often, so this is a rough history, not the exact route.
                    pane: "trails", color, weight: 5, lineCap: "round", dashArray: "1 9", interactive: false,
                    opacity: 0.8 * (1 - to.fade) + 0.1,
                }).addTo(group);
            }
            group.addTo(this.trailLayer);
            this.trailGroups.set(key, {signature, group});
        }
        // Trails no longer shown.
        for (const {group} of drawn.values()) this.trailLayer.removeLayer(group);
    }

    /** Small dots for team members' own locations: {color, latitude, longitude, label, stale}. */
    setMemberMarkers(members) {
        this.memberLayer.clearLayers();
        for (const m of members) {
            L.circleMarker([m.latitude, m.longitude], {pane: "members", radius: 5 + HIT_MARGIN, stroke: false, fillOpacity: 0})
                .on("click", (e) => this.placeClick(e))
                .addTo(this.memberLayer);
            L.circleMarker([m.latitude, m.longitude], {
                pane: "members", radius: 5, weight: 1.5, color: "white",
                fillColor: m.color, fillOpacity: m.stale ? STALE_OPACITY : 0.9, opacity: m.stale ? STALE_OPACITY : 1,
            }).bindTooltip(textElement("span", m.label), {direction: "top"})
                .on("click", (e) => this.placeClick(e))
                .addTo(this.memberLayer);
        }
    }

    /**
     * A click on a team marker, member dot or route point (or near one, within
     * HIT_MARGIN) opens the bounty or route point under it, if any: players
     * mostly want the place they (or others) are at, not the marker on top of it. Bounties win over route points. `place`
     * ("route_point:<id>" or "bounty:<id>") is where the team is, opened when
     * nothing is under the click (zoomed out, teams spread past a place's circle).
     */
    placeClick(event, place = null) {
        const {clientX, clientY} = event.originalEvent;
        const markers = [...[...this.bounties].map(([id, {marker}]) => ({kind: "bounty", id, marker})),
            ...[...this.challenges].map(([id, {marker}]) => ({kind: "challenge", id, marker}))];
        for (const {kind, id, marker} of markers) {
            const box = marker.getElement()?.getBoundingClientRect();
            if (box && clientX >= box.left - HIT_MARGIN && clientX <= box.right + HIT_MARGIN
                && clientY >= box.top - HIT_MARGIN && clientY <= box.bottom + HIT_MARGIN) {
                this.openPlace(kind, id);
                return;
            }
        }
        let nearest = null;
        let nearestDistance = Infinity;
        for (const [id, {marker}] of this.routePoints) {
            // In pixels, so a tiny circle (zoomed out) still catches clicks HIT_MARGIN around it.
            const distance = this.leaflet.latLngToLayerPoint(event.latlng)
                .distanceTo(this.leaflet.latLngToLayerPoint(marker.getLatLng()));
            if (distance <= this.routePointPixels(marker) + HIT_MARGIN && distance < nearestDistance) {
                nearest = id;
                nearestDistance = distance;
            }
        }
        if (nearest !== null) {
            this.openPlace("route_point", nearest); // at its centre, not where the click landed
            return;
        }
        const [kind, id] = (place || "").split(":");
        if (this.placesOf(kind).has(Number(id))) this.openPlace(kind, Number(id));
        else this.card?.select(null);
    }

    /**
     * Show the details of a place, with what can be done there: in its popup, or in the card
     * the page put on the map instead (setCard).
     */
    openPlace(kind, id) {
        const entry = this.placesOf(kind).get(id);
        if (!entry) return;
        if (!this.card) {
            entry.marker.openPopup();
            return;
        }
        this.card.select({kind, id});
        this.refreshPlace(kind, id);
    }

    /** Build a place's details again, e.g. when the card shows it. */
    refreshPlace(kind, id) {
        if (kind === "route_point") this.updatePopup(id);
        else if (kind === "bounty") this.updateBountyPopup(id);
        else if (kind === "challenge") this.updateChallengePopup(id);
    }

    /**
     * Places show their details in `card` instead of popups: an object with select({kind, id})
     * (or null) and show(kind, id, content), which the map calls whenever a place's details
     * change (game pages: static/js/situation.js). Set it before the map loads.
     */
    setCard(card) {
        this.card = card;
    }

    /** A place's details changed: into its popup, or to the card. */
    present(kind, id, marker, content) {
        if (this.card) this.card.show(kind, id, content);
        else setPopup(marker, content);
    }

    /** The markers of one kind of place: "route_point", "bounty" or "challenge". */
    placesOf(kind) {
        return {route_point: this.routePoints, bounty: this.bounties, challenge: this.challenges}[kind] ?? new Map();
    }

    /**
     * Pan to a route point, bounty or challenge (`kind` is "route_point", "bounty" or "challenge") and open its popup.
     * `alsoShow` are more {latitude, longitude} to keep in view, e.g. where a team is.
     */
    showPlace(kind, id, alsoShow = []) {
        const entry = this.placesOf(kind).get(id);
        if (!entry) return;
        // Pages that cover the map with other views bring it in front (static/js/views.js).
        document.dispatchEvent(new CustomEvent("map:show"));
        if (alsoShow.length > 0) {
            const points = [entry.data, ...alsoShow].map((p) => [p.latitude, p.longitude]);
            this.leaflet.fitBounds(points, {padding: [60, 60], maxZoom: PLACE_ZOOM});
        } else {
            const zoom = Math.max(this.leaflet.getZoom(), PLACE_ZOOM);
            this.leaflet.setView([entry.data.latitude, entry.data.longitude], zoom);
        }
        this.openPlace(kind, id);
    }

    /** Put an element in a corner of the map (e.g. the live tracking panel). */
    addPanel(element, position = "topright") {
        const Panel = L.Control.extend({
            onAdd: () => {
                L.DomEvent.disableClickPropagation(element);
                L.DomEvent.disableScrollPropagation(element);
                return element;
            },
        });
        new Panel({position}).addTo(this.leaflet);
    }

    /**
     * Keep a panel in the top corner within the map: on a phone it starts low,
     * under the buttons, and a fixed share of the screen would run off the bottom.
     * It scrolls inside instead.
     */
    fitPanel(element) {
        // A panel fixed to the screen (a bottom sheet on a phone) has its own size.
        if (getComputedStyle(element).position === "fixed") {
            element.style.maxHeight = "";
            return;
        }
        const map = this.leaflet.getContainer().getBoundingClientRect();
        const room = map.bottom - element.getBoundingClientRect().top - PANEL_BOTTOM_GAP_PX;
        // No taller than its class allows (e.g. max-h-[60vh]), as on a large screen.
        element.style.maxHeight = "";
        const allowed = parseFloat(getComputedStyle(element).maxHeight) || Infinity;
        element.style.maxHeight = `${Math.max(Math.min(room, allowed), PANEL_MIN_HEIGHT_PX)}px`;
    }
}

const STALE_OPACITY = 0.4;

/**
 * Give a marker its popup content. Coin and position events re-render popups
 * all the time, also the one the player has open; replacing it under their
 * finger ate taps, and Leaflet panned the map back to it each time. So an
 * open popup that would look the same is left alone, and a changed one is
 * updated without panning (it pans when it opens).
 *
 * A click inside the popup stops there. Leaflet tells a click in a popup from
 * a click on the map by walking up from the element clicked, and a button that
 * re-renders its popup (Claim shows "Waiting…") has left the page by then: the
 * map took it for a click on the map and closed the popup under the helpdesk.
 */
function setPopup(marker, content) {
    if (content instanceof Node) L.DomEvent.on(content, "click", L.DomEvent.stopPropagation);
    const popup = marker.getPopup();
    if (!popup) {
        marker.bindPopup(content);
        return;
    }
    if (!popup.isOpen()) {
        marker.setPopupContent(content);
        return;
    }
    const current = popup.getContent();
    if (current instanceof Node && content instanceof Node && current.isEqualNode(content)) return;
    const autoPan = popup.options.autoPan;
    popup.options.autoPan = false;
    try {
        marker.setPopupContent(content);
    } finally {
        popup.options.autoPan = autoPan;
    }
}

const TEAM_ICON_SIZE = 20;
const TEAM_RING_RADIUS = 14;

/** Pixel offset of the i-th of n teams sharing a spot. */
function ringOffset(i, n) {
    const angle = (2 * Math.PI * i) / n - Math.PI / 2;
    return [Math.round(TEAM_RING_RADIUS * Math.cos(angle)), Math.round(TEAM_RING_RADIUS * Math.sin(angle))];
}

/**
 * The first character of a name as the user sees it, e.g. "🚋" or "🇳🇱", not
 * half of one: emoji are several UTF-16 code units, so charAt(0) breaks them.
 */
function initialOf(name) {
    const text = (name || "").trim() || "?";
    if (typeof Intl !== "undefined" && Intl.Segmenter) {
        const [first] = new Intl.Segmenter(undefined, {granularity: "grapheme"}).segment(text);
        return first.segment.toUpperCase();
    }
    return Array.from(text)[0].toUpperCase(); // whole code point, at least
}

const EMOJI = /\p{Extended_Pictographic}|\p{Regional_Indicator}/u;

/** A round marker in the team's colour with its initial, shifted by (dx, dy) pixels. */
function teamIcon(team, dx, dy) {
    const half = TEAM_ICON_SIZE / 2;
    return L.divIcon({
        html: teamIconElement(team), className: "hit-margin", iconSize: [TEAM_ICON_SIZE, TEAM_ICON_SIZE],
        iconAnchor: [half - dx, half - dy],
    });
}

/**
 * The team's marker as an element: a round dot in its colour with its icon, or
 * the initial of its name if it has none (also used off the map).
 */
function teamIconElement(team) {
    const initial = (team.icon || "").trim() || initialOf(team.name);
    const dot = textElement("div", initial);
    // Emoji bring their own colours: a bit bigger, and without the black outline letters need.
    const emoji = EMOJI.test(initial);
    Object.assign(dot.style, {
        width: `${TEAM_ICON_SIZE}px`, height: `${TEAM_ICON_SIZE}px`, borderRadius: "50%",
        background: team.color, border: "2px solid white", boxShadow: "0 0 3px rgba(0,0,0,0.6)",
        color: "white", font: emoji ? "12px sans-serif" : "bold 11px sans-serif",
        textShadow: emoji ? "none" : "0 0 2px black", lineHeight: "1",
        display: "flex", alignItems: "center", justifyContent: "center", boxSizing: "border-box",
    });
    dot.title = team.name;
    return dot;
}

const BOUNTY_PIN = "M14 1C7 1 2 6.2 2 12.6 2 21 14 35 14 35S26 21 26 12.6C26 6.2 21 1 14 1Z";
const BOUNTY_STAR = "M14 6.5l1.9 3.9 4.3.6-3.1 3 .7 4.3-3.8-2-3.8 2 .7-4.3-3.1-3 4.3-.6Z";

/**
 * A gold pin with a star for a bounty, its tip on the bounty's spot. A doubled
 * bounty (`bounty.doubled`) is an orange pin with a red "×2" badge, so it
 * stands out as paying double.
 */
function bountyIcon(bounty) {
    const doubled = Boolean(bounty.doubled);
    const [fill, edge] = doubled ? ["#ff7a00", "#8a3200"] : ["#f5b800", "#7a5600"];
    const badge = doubled
        ? `<g transform="translate(25 4)"><circle r="7.5" fill="#d0021b" stroke="white" stroke-width="1.5"/>`
            + `<text y="3.5" text-anchor="middle" fill="white"`
            + ` font-family="sans-serif" font-weight="bold" font-size="10">&#215;2</text></g>`
        : "";
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="28" height="36" viewBox="0 0 28 36"`
        + ` style="overflow:visible;filter:drop-shadow(0 1px 2px rgba(0,0,0,0.5))">`
        + `<path d="${BOUNTY_PIN}" fill="${fill}" stroke="${edge}" stroke-width="1.5"/>`
        + `<circle cx="14" cy="12.5" r="8" fill="white" fill-opacity="0.9"/>`
        + `<path d="${BOUNTY_STAR}" fill="${edge}"/>${badge}</svg>`;
    return L.divIcon({
        html: svg, className: "bounty-icon hit-margin", iconSize: [28, 36], iconAnchor: [14, 35], popupAnchor: [0, -32],
    });
}

// A challenge's clock turns red for the last minutes.
const CLOCK_WARNING_SECONDS = 5 * 60;

const CHALLENGE_FLAG = "M10 7v12M10 7.5h8.5l-2 3 2 3H10";

// The badge on a challenge's pin by its `marker` (challenges/models.py): a red "%" for one whose
// reward steals (a percentage of other teams' coins), a teal "?" for a variable one, whose reward
// the helpdesk sets.
const CHALLENGE_BADGES = {steal: ["#d0021b", "%"], variable: ["#0f8b8d", "?"]};

/**
 * A purple pin with a white flag for a challenge, its tip on the
 * challenge's spot, with a badge for a steal or a variable reward
 * (`marker`). `faded` (the setup map: won) draws it grey.
 */
function challengeIcon({faded = false, marker = "standard"} = {}) {
    const [fill, edge] = faded ? ["#9ca3af", "#4b5563"] : ["#8b3fd9", "#3f1470"];
    const [badgeFill, glyph] = CHALLENGE_BADGES[marker] ?? [];
    const badge = glyph
        ? `<g transform="translate(25 4)"><circle r="7.5" fill="${faded ? "#6b7280" : badgeFill}" stroke="white"`
            + ` stroke-width="1.5"/><text y="3.5" text-anchor="middle" fill="white" font-family="sans-serif"`
            + ` font-weight="bold" font-size="10">${glyph}</text></g>`
        : "";
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="28" height="36" viewBox="0 0 28 36"`
        + ` style="overflow:visible;filter:drop-shadow(0 1px 2px rgba(0,0,0,0.5))">`
        + `<path d="${BOUNTY_PIN}" fill="${fill}" stroke="${edge}" stroke-width="1.5"/>`
        + `<circle cx="14" cy="12.5" r="8" fill="white" fill-opacity="0.9"/>`
        + `<path d="${CHALLENGE_FLAG}" fill="${edge}" stroke="${edge}" stroke-width="1.6" stroke-linejoin="round"/>`
        + `${badge}</svg>`;
    return L.divIcon({
        html: svg, className: "challenge-icon hit-margin", iconSize: [28, 36], iconAnchor: [14, 35], popupAnchor: [0, -32],
    });
}

/*
 * The game's words for its concepts (game/vocabulary.py). These are the defaults;
 * the game page replaces them with the game's own through setVocabulary(config.vocabulary).
 */
const VOCABULARY = {
    route_point: "route point",
    route_points: "route points",
    coin: "coin",
    coins: "coins",
    point: "point",
    points: "points",
};

/** Use a game's words (key -> word); keys it leaves out keep the default. */
function setVocabulary(words) {
    for (const [key, word] of Object.entries(words || {})) {
        if (key in VOCABULARY && word) VOCABULARY[key] = word;
    }
}

/** The game's word for `key` ("route_point", "coins", ...); `capitalize` for the start of a sentence. */
function term(key, capitalize = false) {
    const word = VOCABULARY[key] ?? key;
    return capitalize ? word.charAt(0).toUpperCase() + word.slice(1) : word;
}

/** "a station", "an outpost": the word with its article (a guess from its first letter, so "hour" gets "a"). */
function withArticle(word) {
    return `${/^[aeiou]/i.test(word) ? "an" : "a"} ${word}`;
}

/** "5 coins", "1 coin", in the game's words. */
function coinsText(coins) {
    return `${coins} ${term(Math.abs(coins) === 1 ? "coin" : "coins")}`;
}

/**
 * "paid Red 2 coins and burned 4 coins" for a burn or a claim made anyway that paid the
 * team holding the highest claim (`to`): it gets only `paid`, what took the team below 0
 * (game.coins.forced_payment), and the bank the rest (`rest`: "burned", "paid the bank").
 * Older events, without `paid`, gave it all of `cost`.
 */
function holderPaidText(content, to, rest) {
    const paid = content.paid ?? content.cost;
    const left = content.cost - paid;
    return `paid ${to} ${coinsText(paid)}` + (left > 0 ? ` and ${rest} ${coinsText(left)}` : "");
}

/** "5 points", "1 point", in the game's words. */
function pointsText(points) {
    return `${points} ${term(Math.abs(points) === 1 ? "point" : "points")}`;
}

/**
 * "5 coins & random quest OR claim Central" for a challenge's or bounty's reward: its options
 * (game/rewards.py, in words); for a variable challenge (challenges/models.py) "set by the helpdesk:
 * 1 coin per photo", with what it depends on; "" without a reward. A challenge teams failed says so.
 */
function rewardText({type, reward_options: options, reward_text: text, failures}) {
    if (type === "variable") return `set by the helpdesk${text ? `: ${text}` : ""}`;
    // A challenge teams failed pays more (challenges/models.py `current_reward`).
    const raised = failures ? ` (raised: failed ${failures}×)` : "";
    return [(options ?? []).join(" OR ") + (options?.length ? raised : ""), text].filter(Boolean).join("; ");
}

/** "#3: Eat your shoes": a challenge with its ID in the game (just the name when it has none). */
function challengeLabel({code, name}) {
    return code ? `#${code}: ${name}` : name;
}

/** Sorts challenges by their ID in the game, numbers as numbers (#2 before #10). */
function byChallengeId(a, b) {
    return String(a.code ?? "").localeCompare(String(b.code ?? ""), undefined, {numeric: true}) || a.id - b.id;
}

/** A challenge's popup: its name, description and reward, then `actions` if any. */
function challengePopup(data, actions = null) {
    const popup = document.createElement("div");
    const kind = textElement("p", "Challenge");
    kind.className = "text-xs uppercase opacity-60";
    popup.append(kind, textElement("h3", data.name), ...challengeDetails(data));
    const clock = challengeClock(data);
    if (clock) popup.append(clock);
    if (actions) popup.append(actions);
    return popup;
}

/** A challenge's description and reward, as lines: what its popup and its dialog (map-tools.js) both show. */
function challengeDetails(data) {
    const lines = [];
    if (data.description) {
        const description = textElement("p", data.description);
        description.style.whiteSpace = "pre-line";
        lines.push(description);
    }
    const reward = rewardText(data);
    if (reward) {
        const line = textElement("p", `Reward: ${reward}`);
        line.className = "font-semibold";
        lines.push(line);
    }
    return lines;
}

/** "1 h 30 min", "20 min": a challenge's time limit, in minutes. */
function timeLimitText(minutes) {
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    return [hours ? `${hours} h` : "", rest ? `${rest} min` : ""].filter(Boolean).join(" ");
}

/** "1:05:09", "4:30": seconds as a clock shows them. */
function countdownText(seconds) {
    const two = (n) => String(n).padStart(2, "0");
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor(seconds / 60) % 60;
    return `${hours ? `${hours}:${two(minutes)}` : minutes}:${two(seconds % 60)}`;
}

/**
 * A route point's property as its popup and the situation card show it: "museum" when it is true, else
 * "platforms: 4" or "Bus lines: 15, 7". Null when there is nothing to show: no value, false, or nested data.
 */
function propertyText(name, value) {
    if (value === true) return name;
    const shown = (Array.isArray(value) ? value : [value])
        .filter((item) => (typeof item === "string" && item.trim() !== "") || typeof item === "number");
    return shown.length ? `${name}: ${shown.join(", ")}` : null;
}

/** Whether a challenge's deadline passed; the server closes it within seconds (challenges/time_limits.py). */
function challengeTimeIsUp({expires_at: expiresAt}) {
    return expiresAt != null && new Date(expiresAt).getTime() <= gameNow();
}

/** What is left of a challenge's time limit, as a line `tickChallengeClocks` keeps up to date; null without one. */
function challengeClock({time_limit: limit, expires_at: expiresAt, time_left_seconds: left, past = false}) {
    if (!limit) return null;
    // Looking back (timeline.js): what was left at that moment, standing still.
    if (past && left != null) return textElement("p", `⏱ ${countdownText(left)} left`);
    if (expiresAt == null) {
        // The clock only runs while players can play.
        return textElement("p", left == null ? `⏱ Time limit: ${timeLimitText(limit)}`
            : `⏱ ${countdownText(left)} left (paused)`);
    }
    const line = textElement("p", "");
    line.className = "tabular-nums";
    line.dataset.expiresAt = expiresAt;
    tickChallengeClock(line);
    return line;
}

function tickChallengeClock(line) {
    const seconds = Math.ceil((new Date(line.dataset.expiresAt).getTime() - gameNow()) / 1000);
    line.textContent = seconds > 0 ? `⏱ ${countdownText(seconds)} left` : "⏱ Time is up";
    line.classList.toggle("text-error", seconds <= CLOCK_WARNING_SECONDS);
}

/** Move every challenge's clock on the page on. */
function tickChallengeClocks() {
    for (const line of document.querySelectorAll("[data-expires-at]")) tickChallengeClock(line);
}

/** Create an element with text content; never interprets the text as HTML. */
function textElement(tag, text) {
    const element = document.createElement(tag);
    element.textContent = text;
    return element;
}
