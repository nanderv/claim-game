/*
 * ViewShell switches between the map and the game's other views (game/templates/game_view.html):
 * the standings, the event log and, for the helpdesk, its inbox and game controls.
 *
 * Phones show one thing at a time: a dock at the bottom switches between the map and a view,
 * which then covers the map. Wider screens (lg) keep the map in sight: the views share a panel
 * beside it, with tabs on top, and the helpdesk's inbox gets a panel of its own on the other
 * side. Either panel can be hidden, from the navbar; that is remembered on this device.
 *
 * Other scripts tell it what to show through document events, so none needs a reference to it:
 * - "map:show" (MapView.showPlace, and anything else that moves the map to show something):
 *   on a phone the map comes back in front;
 * - "game:show-view" with detail {view, section}: open a view, e.g. the standings from the
 *   navbar, and in it the part named `section` (data-section), e.g. a challenge's report.
 * It dispatches "game:view" with detail {view, shown} whenever what shows changes, so the
 * event log can tell when it is read. "#view=log" in the address opens a view too.
 */
"use strict";

const WIDE_QUERY = "(min-width: 64rem)"; // Tailwind's lg
const PANEL_HIDDEN_KEY = "gameViews.panelHidden";
const INBOX_HIDDEN_KEY = "gameViews.inboxHidden";

class ViewShell {
    constructor(map) {
        this.map = map;
        this.wide = window.matchMedia(WIDE_QUERY);
        this.panel = document.getElementById("game-panel");
        this.inboxPanel = document.getElementById("inbox-panel");
        this.inbox = document.getElementById("helpdesk-inbox");
        this.views = new Map([...document.querySelectorAll("[data-view]")].map((view) => [view.dataset.view, view]));
        this.view = this.views.keys().next().value; // what the panel shows
        this.mapShown = true; // phones: the map is in front, not a view
        this.panelHidden = loadFlag(PANEL_HIDDEN_KEY);
        this.inboxHidden = loadFlag(INBOX_HIDDEN_KEY);

        for (const tab of document.querySelectorAll("[data-show]")) {
            tab.addEventListener("click", () => this.show(tab.dataset.show));
        }
        document.getElementById("toggle-panel")?.addEventListener("click", () => {
            this.panelHidden = !this.panelHidden;
            saveFlag(PANEL_HIDDEN_KEY, this.panelHidden);
            this.render();
        });
        document.getElementById("toggle-inbox")?.addEventListener("click", () => {
            this.inboxHidden = !this.inboxHidden;
            saveFlag(INBOX_HIDDEN_KEY, this.inboxHidden);
            this.render();
        });
        document.addEventListener("map:show", () => {
            if (!this.wide.matches && !this.mapShown) this.show("map");
        });
        document.addEventListener("game:show-view", (event) => this.show(event.detail.view, event.detail.section));
        this.wide.addEventListener("change", () => this.render());
        window.addEventListener("hashchange", () => this.showFromAddress());
        if (!this.showFromAddress()) this.render();

        // The dock's height is 4rem plus the browser's bottom safe area, which some phones report and
        // others do not (Firefox on Android does, with button navigation). The navbar may wrap too. So
        // the shell's height is measured instead of assumed, or the views and the card end up under the dock.
        this.shell = document.getElementById("game-shell");
        this.dock = document.getElementById("game-dock");
        const fit = () => this.fitShell();
        window.addEventListener("resize", fit);
        window.visualViewport?.addEventListener("resize", fit);
        new ResizeObserver(fit).observe(this.dock ?? this.shell);
        fit();
    }

    /** Size the shell to the room between the navbar (or whatever is above it) and the dock. */
    fitShell() {
        const top = this.shell.getBoundingClientRect().top + window.scrollY;
        this.shell.style.setProperty("--shell-top", `${top}px`);
        this.shell.style.setProperty("--dock-height", `${this.dock?.offsetHeight ?? 0}px`);
        // Leaflet keeps its own idea of the map's size.
        this.map.leaflet.invalidateSize();
    }

    /** Open the view "#view=…" names; whether it named one. */
    showFromAddress() {
        const params = new URLSearchParams(location.hash.slice(1));
        const view = params.get("view");
        if (!view || !this.views.has(view)) return false;
        this.show(view, params.get("section"));
        return true;
    }

    /**
     * Show the map ("map") or a view; on wide screens that also opens the panel.
     * With `section`, that part of the view opens (its others close: they share a name).
     */
    show(view, section = null) {
        if (view === "map") {
            this.mapShown = true;
        } else if (this.views.has(view)) {
            this.view = view;
            this.mapShown = false;
            if (this.wide.matches && this.panelHidden) {
                this.panelHidden = false;
                saveFlag(PANEL_HIDDEN_KEY, false);
            }
            const part = section && this.views.get(view).querySelector(`[data-section="${section}"]`);
            if (part) part.open = true;
        }
        this.render();
        if (section) this.views.get(view)?.querySelector(`[data-section="${section}"]`)?.scrollIntoView({block: "nearest"});
    }

    /** Whether `view` is on screen now. */
    isShown(view) {
        if (this.wide.matches) return !this.panelHidden && this.view === view;
        return !this.mapShown && this.view === view;
    }

    render() {
        const wide = this.wide.matches;
        const panelShown = !(wide ? this.panelHidden : this.mapShown);
        this.panel.classList.toggle("hidden", !panelShown);
        this.panel.classList.toggle("flex", panelShown);
        for (const [name, view] of this.views) view.classList.toggle("hidden", name !== this.view);
        // Tabs and dock buttons: the one for what shows is marked.
        for (const tab of document.querySelectorAll("[data-show]")) {
            const current = tab.dataset.show === "map" ? !wide && this.mapShown
                : tab.dataset.show === this.view && (wide || !this.mapShown);
            tab.classList.toggle(tab.closest("nav.dock") ? "dock-active" : "tab-active", current);
            if (current) tab.setAttribute("aria-current", "page");
            else tab.removeAttribute("aria-current");
        }
        this.renderToggle("toggle-panel", !this.panelHidden);
        if (this.inbox) this.placeInbox(wide);
        // A panel beside the map came or went: Leaflet measures its box again.
        this.map.leaflet.invalidateSize();
        for (const name of this.views.keys()) {
            document.dispatchEvent(new CustomEvent("game:view", {detail: {view: name, shown: this.isShown(name)}}));
        }
    }

    /** The helpdesk's inbox: its own panel on wide screens, the first part of the Helpdesk view on phones. */
    placeInbox(wide) {
        this.inboxPanel.classList.toggle("hidden", !wide || this.inboxHidden);
        this.inboxPanel.classList.toggle("flex", wide && !this.inboxHidden);
        const home = wide ? this.inboxPanel.querySelector("[data-inbox-home]")
            : document.querySelector("[data-view=helpdesk] [data-inbox-home]");
        if (this.inbox.parentElement !== home) home.append(this.inbox);
        document.getElementById("inbox-section")?.classList.toggle("hidden", wide);
        // Without the inbox beside it, the game part is all the Helpdesk view holds: open it.
        const game = document.getElementById("helpdesk-game")?.closest("details");
        if (wide && game) game.open = true;
        this.renderToggle("toggle-inbox", !this.inboxHidden);
    }

    renderToggle(id, on) {
        const toggle = document.getElementById(id);
        if (!toggle) return;
        toggle.setAttribute("aria-pressed", on);
        toggle.classList.toggle("btn-active", on);
    }
}

/** Bring the map in front (phones), before moving it to show something. */
function showMap() {
    document.dispatchEvent(new CustomEvent("map:show"));
}

/** Set every badge marked `data-badge=name` (dock and tabs) to `count`; hidden at 0. */
function setBadges(name, count) {
    for (const badge of document.querySelectorAll(`[data-badge="${name}"]`)) {
        badge.textContent = count > 99 ? "99+" : String(count);
        badge.classList.toggle("hidden", count === 0);
    }
}

function loadFlag(key) {
    try {
        return localStorage.getItem(key) === "1";
    } catch (error) {
        return false; // storage may be unavailable (private mode)
    }
}

function saveFlag(key, on) {
    try {
        localStorage.setItem(key, on ? "1" : "0");
    } catch (error) {
        // Storage may be unavailable (private mode); the choice then lasts for this page.
    }
}
