/*
 * SituationCard: one card along the bottom of a game's map, in place of popups and the old
 * Nearby list. Players on a bike should not have to hunt: the card says what is going on
 * where they are, with the buttons for it, and every tap target is a full-size button.
 *
 * - A place someone tapped (route point, bounty or challenge) shows with all its details and
 *   actions, as its popup did: MapView sends a place's content here whenever it changes
 *   (MapView.setCard), and the map rings it. ✕ goes back to the default.
 * - Otherwise a team sees, in this order: a reward to pick on the map (tap a route point for
 *   it), or the nearest place to its position with its distance and its main button or why
 *   not ("here" in place of the distance when the team is within the claim distance), and the properties
 *   the game shows of a route point. Tapping the name opens it.
 *   A route point more than FAR_FACTOR times the claim distance away is not nearby: then it says so.
 * - The helpdesk has no position: it gets a hint to tap a place, then that place's helpdesk
 *   actions (claim or unclaim for a team, award a bounty or challenge).
 * - While the timeline looks back (timeline.js) there is no default: the card hides until a tap.
 *
 * The default line follows the game (GameLayer.onChange, through MapTools: "game:changed") and,
 * without a team position, the middle of the map.
 */
"use strict";

// A route point further from the team than this many times its radius (the claim distance) is not nearby.
const FAR_FACTOR = 10;
// The default line goes to another place only when that is this much closer (a share of the distance
// to the place it shows), so it does not flip back and forth for a team on the move between two.
const SWITCH_SHARE = 0.75;
// Padding, the place's line and a button: the card keeps this height for a team when there is no button,
// so it does not jump up and down while places come and go.
const TEAM_CARD_MIN_HEIGHT = "4.75rem";

class SituationCard {
    constructor(map) {
        this.map = map;
        this.layer = null;
        this.selected = null; // {kind, id} the card shows, or null for the default
        this.content = null;
        this.nearby = null; // {kind, id} the default line showed last
        this.lookingBack = false; // the timeline shows the past: no default line, as it is about now
        this.element = document.createElement("div");
        this.element.className = "card bg-base-100 shadow-lg p-3 text-sm w-[26rem] max-w-[calc(100vw-1.25rem)]"
            + " max-h-[45dvh] overflow-y-auto max-sm:ml-[max(0.625rem,calc((100vw-26rem)/2))]!";
        this.element.setAttribute("aria-live", "polite");
        this.element.setAttribute("aria-label", "Situation");
        map.setCard(this);
        map.addPanel(this.element, "bottomleft");
        // Above the map's attribution line, which a full-width card would cover on phones.
        this.element.style.marginBottom = "1.5rem";
        document.addEventListener("game:changed", () => this.render());
        map.leaflet.on("moveend", () => {
            if (!this.selected && this.layer && !this.position()) this.render();
        });
    }

    /** Start the default line once the game's state is in (game.js). */
    attach(layer) {
        this.layer = layer;
        this.render();
    }

    /** While the timeline looks back, the card only shows for a place someone tapped. */
    setLookingBack(lookingBack) {
        this.lookingBack = lookingBack;
        this.render();
    }

    /** Show this place ({kind, id}), or the default for null. MapView then sends its content. */
    select(place) {
        this.selected = place;
        this.content = null;
        this.render();
    }

    /** A place's details changed (MapView.present): shown when it is the one selected. */
    show(kind, id, content) {
        if (!this.selected || this.selected.kind !== kind || this.selected.id !== id) return;
        // Positions and coins re-render places all the time: leave the card alone when nothing
        // changed, so a button does not move from under a finger.
        if (this.content && content instanceof Node && this.content.isEqualNode(content)) return;
        this.content = content;
        this.render();
    }

    render() {
        if (this.selected && !this.map.placesOf(this.selected.kind).has(this.selected.id)) {
            this.selected = null; // e.g. a bounty someone just won
        }
        this.map.setSelected(this.selected); // ringed on the map while the card shows it
        this.element.style.minHeight = this.position() ? TEAM_CARD_MIN_HEIGHT : "";
        this.element.style.display = this.lookingBack && !this.selected ? "none" : "";
        if (this.selected) this.renderSelected();
        else this.renderDefault();
    }

    renderSelected() {
        const close = textElement("button", "✕");
        close.type = "button";
        close.className = "btn btn-ghost btn-sm btn-square shrink-0";
        close.setAttribute("aria-label", "Close");
        close.addEventListener("click", () => this.select(null));
        const top = document.createElement("div");
        top.className = "flex items-start gap-2";
        const body = document.createElement("div");
        body.className = "flex-1 min-w-0 situation-place";
        if (this.content) body.append(this.content);
        const distance = this.distanceTo(this.map.placesOf(this.selected.kind).get(this.selected.id).data);
        top.append(body);
        if (distance) top.append(distance);
        top.append(close);
        this.element.replaceChildren(top);
    }

    renderDefault() {
        if (!this.layer) {
            this.element.replaceChildren(note("Loading the game…"));
            return;
        }
        if (this.layer.isHelpdesk) {
            this.element.replaceChildren(note(`Tap a ${term("route_point")}, bounty or challenge to act on it.`));
            return;
        }
        const onMap = [...this.layer.rewardChoices.values()].find((choice) => choice.on_map);
        if (onMap) {
            const line = textElement("p", `${onMap.title}: tap the ${term("route_point")} you want on the map.`);
            line.className = "font-semibold";
            this.element.replaceChildren(line);
            return;
        }
        const nearest = this.nearbyPlace();
        if (!nearest) {
            this.element.replaceChildren(note("Nothing nearby."));
            return;
        }
        const {kind, id, data, distance} = nearest;
        const here = this.position() && this.isHere(nearest);
        const top = document.createElement("div");
        top.className = "flex items-center gap-2";
        const name = textElement("button", `${{bounty: "★ ", challenge: "⚑ "}[kind] ?? ""}${data.name}`);
        name.type = "button";
        name.className = "link link-hover text-left font-semibold truncate min-w-0";
        name.addEventListener("click", () => this.map.openPlace(kind, id));
        // The name says what the place is; where it is goes small on the right, "here" when the team is at it.
        const meters = textElement("span", here ? "here" : distanceText(distance));
        meters.className = "opacity-60 tabular-nums shrink-0 ml-auto";
        top.append(name, meters);

        // What the map or game shows of a route point, also without tapping it.
        const properties = kind === "route_point" ? this.map.propertyTexts(data) : [];
        const about = properties.length ? note(properties.join(" · ")) : null;

        let detail;
        if (kind === "bounty") {
            detail = this.layer.bountyPhotoActions(id) ?? note(placeNote(kind, data));
        } else if (kind === "challenge") {
            detail = this.layer.challengeReportActions(id) ?? note(placeNote(kind, data));
        } else if (this.layer.pending.has(id)) {
            detail = button("Waiting…", null);
        } else {
            detail = this.layer.playerActionsFor(id, true);
        }
        this.element.replaceChildren(...[top, about, detail].filter(Boolean));
    }

    /** Your team's position, or null (no team, or not known yet). */
    position() {
        const team = this.layer?.myTeam;
        return team == null ? null : this.layer.positions.get(team) ?? null;
    }

    /** "120 m" from your team to a place, when your team's position is known. */
    distanceTo(data) {
        const from = this.position();
        if (!from || data.latitude == null) return null;
        const meters = textElement("span", distanceText(distanceMeters(from, data)));
        meters.className = "opacity-60 tabular-nums shrink-0 pt-1";
        return meters;
    }

    /** A route point's radius in metres: how close counts as being at it. */
    routePointRadius() {
        return Math.max(this.layer.claimRules.max_distance_m, 50);
    }

    isHere({kind, distance}) {
        return kind === "route_point" && distance <= this.routePointRadius();
    }

    isFar({kind, distance}) {
        return kind === "route_point" && distance > FAR_FACTOR * this.routePointRadius();
    }

    /**
     * The place the default line is about, or null when nothing is nearby. Your team's stays the same
     * until another is clearly closer or the team arrives at one. Without a position it is simply the
     * place closest to the middle of the map, as far as it may be.
     */
    nearbyPlace() {
        const places = this.nearest();
        let place = places[0] ?? null;
        if (!this.position()) {
            this.nearby = null;
            return place;
        }
        const last = this.nearby && places.find(({kind, id}) => kind === this.nearby.kind && id === this.nearby.id);
        if (last && !this.isFar(last) && place.distance > last.distance * SWITCH_SHARE && (this.isHere(last) || !this.isHere(place))) {
            place = last;
        }
        if (place && this.isFar(place)) place = null;
        this.nearby = place && {kind: place.kind, id: place.id};
        return place;
    }

    /** All places, closest first to your team, or to the middle of the map without a position. */
    nearest() {
        let from = this.position();
        if (!from) {
            const center = this.map.leaflet.getCenter();
            from = {latitude: center.lat, longitude: center.lng};
        }
        const items = [];
        for (const kind of ["route_point", "bounty", "challenge"]) {
            for (const [id, {data}] of this.map.placesOf(kind)) {
                items.push({kind, id, data, distance: distanceMeters(from, data)});
            }
        }
        return items.sort((a, b) => a.distance - b.distance);
    }
}

/** "Bounty · 5 coins" or "Challenge · 5 coins + a free hint": what a bounty or challenge pays. */
function placeNote(kind, data) {
    const reward = rewardText(data);
    const label = kind === "challenge" ? "Challenge" : "Bounty";
    return reward ? `${label} · ${reward}${data.doubled ? " (doubled)" : ""}` : label;
}

function distanceText(meters) {
    return meters < 1000 ? `${Math.round(meters / 10) * 10} m` : `${(meters / 1000).toFixed(1)} km`;
}
