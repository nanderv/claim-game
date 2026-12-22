/*
 * MapSettings adds a "Map settings" button (its own group, under the My team
 * button) to a game page. The settings only change how this browser
 * draws the map and are kept in localStorage:
 *
 * - Route point fill: how solid the route point circles are, so the map
 *   underneath shows through.
 * - Route point size: the radius of those circles.
 * - Trail length: how many minutes of the trail behind teams are drawn (at most
 *   what the server sends, GameLayer.trailSeconds).
 * - Line colours: draw lines in their own colour from the map files, or all in
 *   black (black and white).
 * - Route point numbers: only on maps that label their route points
 *   (Map.route_point_labels); players can switch the labels off.
 * - Claim numbers: only in winner takes all games; each team's claim in its
 *   slice of the circle.
 * - Member dots: also draw where each team member is, not only the team.
 * - Follow my team: keep the map centred on your team as it moves. Dragging the
 *   map switches it off. The helpdesk has no team, so it does not get this one.
 */
"use strict";

const SETTINGS_STORAGE_KEY = "claim-game.map-settings";
const SETTINGS_DEFAULTS = {
    routePointFill: ROUTE_POINT_FILL,
    routePointRadius: ROUTE_POINT_RADIUS,
    trailMinutes: 15,
    lineColorsShown: true,
    routePointLabelsShown: true,
    claimNumbersShown: true,
    memberPositionsShown: false,
    followTeam: false,
};
const TRAIL_CHOICES = [0, 5, 10, 15, 30, 45, 60]; // minutes; 0 hides trails

const GEAR_ICON = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/></svg>';

class MapSettings {
    constructor(layer) {
        this.layer = layer;
        this.map = layer.map;
        this.values = loadSettings();
        this.panel = null;
        this.open = false;

        const bar = document.createElement("div");
        bar.className = "leaflet-bar";
        this.button = mapButton(GEAR_ICON, "Map settings", () => this.toggle());
        bar.append(this.button);
        this.map.addPanel(bar, "topleft");

        layer.onPosition = (position) => {
            if (this.values.followTeam && position.team === layer.myTeam) this.centerOnTeam();
        };
        // Following fights the user when they move the map themselves.
        this.map.leaflet.on("dragstart", () => {
            if (!this.values.followTeam) return;
            this.set("followTeam", false);
            if (this.open) this.render();
        });
        this.apply();
    }

    canFollow() {
        return this.layer.myTeam !== null;
    }

    set(key, value) {
        this.values[key] = value;
        saveSettings(this.values);
        this.apply();
        if (key === "followTeam" && value) this.centerOnTeam();
    }

    /** Push the current settings to the map. */
    apply() {
        this.map.setRoutePointLook({radius: this.values.routePointRadius, fill: this.values.routePointFill});
        this.map.setLineColorsShown(this.values.lineColorsShown);
        this.map.setRoutePointLabelsShown(this.values.routePointLabelsShown);
        this.map.setClaimNumbersShown(this.layer.winnerTakesAll && this.values.claimNumbersShown);
        this.layer.setTrailShownSeconds(this.values.trailMinutes * 60);
        this.layer.setMemberPositionsShown(this.values.memberPositionsShown);
    }

    centerOnTeam() {
        const position = this.layer.myTeam === null ? null : this.layer.positions.get(this.layer.myTeam);
        if (position) this.map.leaflet.panTo([position.latitude, position.longitude]);
    }

    toggle() {
        this.open = !this.open;
        if (!this.panel) {
            this.panel = document.createElement("div");
            // Not under the map's buttons, where on a small phone most of it would be cut off: over the
            // top of the map, as wide as the map on phones and beside the buttons on wide screens, and
            // scrolling inside when the map is shorter than the settings.
            this.panel.className = "card bg-base-100 shadow-lg p-3 text-sm absolute z-[1001] top-2 inset-x-2"
                + " max-h-[calc(100%-1rem)] overflow-y-auto lg:right-auto lg:left-14 lg:w-64";
            L.DomEvent.disableClickPropagation(this.panel);
            L.DomEvent.disableScrollPropagation(this.panel);
            this.map.leaflet.getContainer().append(this.panel);
        }
        this.button.classList.toggle("bg-base-300", this.open);
        this.panel.classList.toggle("hidden", !this.open);
        if (this.open) this.render();
    }

    render() {
        const header = document.createElement("div");
        header.className = "flex items-center justify-between gap-2";
        const close = textElement("button", "✕");
        close.type = "button";
        close.className = "btn btn-ghost btn-xs";
        close.setAttribute("aria-label", "Close");
        close.addEventListener("click", () => this.toggle());
        header.append(textElement("strong", "Map settings"), close);

        const v = this.values;
        const trailMax = Math.floor(this.layer.trailSeconds / 60);
        const trailChoices = TRAIL_CHOICES.filter((m) => m <= trailMax);
        const trailIndex = Math.max(0, trailChoices.findLastIndex((m) => m <= v.trailMinutes));

        const rows = [
            slider(`${term("route_point", true)} fill`, (n) => `${n}%`,
                {min: 0, max: 100, step: 10, value: Math.round(v.routePointFill * 100)},
                (n) => this.set("routePointFill", n / 100)),
            slider(`${term("route_point", true)} size`, (n) => `${n} m`,
                {min: 20, max: 200, step: 10, value: v.routePointRadius},
                (n) => this.set("routePointRadius", n)),
            slider("Trail length", (i) => trailText(trailChoices[i]),
                {min: 0, max: trailChoices.length - 1, step: 1, value: trailIndex},
                (i) => this.set("trailMinutes", trailChoices[i])),
            toggleRow("Line colours", v.lineColorsShown, (on) => this.set("lineColorsShown", on)),
            ...(this.map.routePointLabels
                ? [toggleRow(`${term("route_point", true)} numbers`, v.routePointLabelsShown, (on) => this.set("routePointLabelsShown", on))]
                : []),
            ...(this.layer.winnerTakesAll
                ? [toggleRow("Claim numbers", v.claimNumbersShown, (on) => this.set("claimNumbersShown", on))]
                : []),
            toggleRow("Member dots", v.memberPositionsShown, (on) => this.set("memberPositionsShown", on)),
        ];
        if (this.canFollow()) {
            rows.push(toggleRow("Follow my team", v.followTeam, (on) => this.set("followTeam", on)));
        }

        const reset = textElement("button", "Reset to defaults");
        reset.type = "button";
        reset.className = "btn btn-ghost btn-xs mt-2";
        reset.addEventListener("click", () => {
            this.values = {...SETTINGS_DEFAULTS};
            saveSettings(this.values);
            this.apply();
            this.render();
        });

        const body = document.createElement("div");
        body.className = "flex flex-col gap-3 mt-2";
        body.append(...rows);
        this.panel.replaceChildren(header, body, reset);
    }
}

/** A labelled range input; `onChange` gets the number as the slider moves, `format` shows it. */
function slider(label, format, {min, max, step, value}, onChange) {
    const row = document.createElement("label");
    row.className = "flex flex-col gap-1";
    const top = document.createElement("div");
    top.className = "flex justify-between gap-2";
    const shown = textElement("span", format(value));
    shown.className = "opacity-60 tabular-nums";
    top.append(textElement("span", label), shown);
    const input = document.createElement("input");
    input.type = "range";
    input.className = "range range-xs range-primary";
    Object.assign(input, {min, max, step, value});
    input.addEventListener("input", () => {
        shown.textContent = format(Number(input.value));
        onChange(Number(input.value));
    });
    row.append(top, input);
    return row;
}

function toggleRow(label, checked, onChange) {
    const row = document.createElement("label");
    row.className = "flex items-center justify-between gap-2 cursor-pointer";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.className = "toggle toggle-sm toggle-primary";
    input.checked = checked;
    input.addEventListener("change", () => onChange(input.checked));
    row.append(textElement("span", label), input);
    return row;
}

function trailText(minutes) {
    return minutes === 0 ? "Off" : `${minutes} min`;
}

function loadSettings() {
    try {
        const stored = JSON.parse(localStorage.getItem(SETTINGS_STORAGE_KEY) || "{}");
        const values = {...SETTINGS_DEFAULTS};
        for (const key of Object.keys(SETTINGS_DEFAULTS)) {
            if (typeof stored[key] === typeof SETTINGS_DEFAULTS[key]) values[key] = stored[key];
        }
        return values;
    } catch {
        return {...SETTINGS_DEFAULTS};
    }
}

function saveSettings(values) {
    try {
        localStorage.setItem(SETTINGS_STORAGE_KEY, JSON.stringify(values));
    } catch {
        // Private mode or storage full: the settings last until the page is reloaded.
    }
}
