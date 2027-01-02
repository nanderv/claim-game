/*
 * HelpdeskInbox fills the helpdesk inbox on a game page (game_view.html): a panel of its own
 * beside the map on wide screens, the first part of the Helpdesk view on phones (views.js). It holds
 * claims and unclaims the team's GPS did not back up (GameLayer.claimFlags,
 * game/claims.py). The team was warned and went ahead anyway; GPS is often
 * wrong, so it stands until the helpdesk looks into it. Per item the helpdesk can:
 *
 * - Review: look back at the moment it happened, on the timeline (timeline.js);
 * - Locate: show the route point, and where the team is now, on the map;
 * - Unclaim (a claim) or Reclaim (an unclaim): reverse it, after checking with
 *   the team out of band;
 * - Fine: let it stand and take it out of the inbox.
 *
 * It also holds the photos teams sent of bounties (GameLayer.bountyClaims,
 * bounties/claims.py), with a thumbnail that opens the photo large. Per photo:
 *
 * - Approve: the team wins the bounty; or Reject, with a reason for the team;
 * - in instant mode the team already won, its coins pending: Fine (they stand), or Undo win
 *   (with a reason: the team gives them back).
 *
 * When several teams sent a photo of the same bounty, each item names the
 * others, and which came first: approving one rejects the rest.
 *
 * And the photos teams handed in for their photo books (GameLayer.photoBookEntries,
 * photobook/play.py): Approve (the team gets the coins of its tier), or for a photo that paid
 * as it came in Fine (its pending coins stand) or Undo (the team gives them back); Reject with a
 * reason, or open the page of the team's book.
 *
 * And the challenges teams reported done (GameLayer.challengeReports,
 * challenges/reports.py): Approve (opens the award dialog for that team) or
 * Reject with a reason. One that got its fixed reward as it came in: Fine, or
 * Undo (with a reason), which takes the award back. When only one team can do
 * a challenge, competing reports carry a badge with their place ("1st", "2nd")
 * and name the other teams waiting on it: approving one rejects the rest.
 *
 * And teams that went below 0 when the helpdesk turned down pending coins they had
 * spent (GameLayer.pendingReviews, game/shortfalls.py). They come first, as they leave
 * a team short until settled. Review opens a dialog that lists what those coins paid
 * for: per payment the helpdesk picks an option that still applies (undo, pay another
 * team, burn, keep) and sees what it does, with where the team ends up, then says
 * what happens with what is left (write it off, leave the team short, or keep the
 * review open). Nothing happens until it applies them, all at once.
 *
 * And the challenges teams started while their GPS did not show them there
 * (GameLayer.challengeStartFlags, challenges/attempts.py): the team was warned and went ahead, as
 * with a claim. Stop the attempt (with a reason), or once the team got the challenge remove the
 * award; or Fine.
 *
 * Only the helpdesk sees the inbox. The badge counts the open items, oldest first
 * after the shortfalls. Locate brings the map in front on phones.
 */
"use strict";

// What the helpdesk did about a payment in a shortfall review (game/models.py PendingEffect.Resolution).
const RESOLUTION_WORDS = {undone: "undone", retargeted: "paid to another team instead", burned: "burned instead",
    kept: "kept"};

class HelpdeskInbox {
    constructor(layer) {
        this.layer = layer;
        this.list = document.getElementById("helpdesk-inbox");
        if (!this.list) return; // only the helpdesk's page has one
        document.addEventListener("game:flags", () => this.render());
        this.render();
    }

    render() {
        if (!this.layer.isHelpdesk) return;
        this.fill();
    }

    fill() {
        const reviews = [...this.layer.pendingReviews.values()].sort((a, b) => a.at.localeCompare(b.at))
            .map((review) => ({at: review.at, render: () => this.reviewItem(review)}));
        const items = [
            ...reviews,
            ...[
                ...[...this.layer.claimFlags.values()].map((flag) => ({at: flag.at, render: () => this.item(flag)})),
                ...[...this.layer.bountyClaims.values()].map((claim) => ({at: claim.at, render: () => this.photoItem(claim)})),
                ...[...this.layer.photoBookEntries.values()].map((entry) => ({at: entry.at, render: () => this.photoBookItem(entry)})),
                ...[...this.layer.challengeReports.values()].map((report) => ({at: report.at, render: () => this.challengeReportItem(report)})),
                ...[...this.layer.challengeStartFlags.values()].map((flag) => ({at: flag.at, render: () => this.challengeStartItem(flag)})),
            ].sort((a, b) => a.at.localeCompare(b.at)),
        ];
        setBadges("inbox", items.length);
        if (items.length === 0) {
            const empty = textElement("li", "Nothing to check.");
            empty.className = "py-2 opacity-60";
            this.list.replaceChildren(empty);
            return;
        }
        this.list.replaceChildren(...items.map((item) => item.render()));
    }

    /**
     * Look back at the moment of an inbox item (timeline.js): `kind` is the GameLayer map it is in,
     * `place` ({kind, id}) where it was, if anywhere.
     */
    reviewButton(kind, item, place = null) {
        const review = smallButton(`Review at ${new Date(item.at).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"})}`,
            () => document.dispatchEvent(new CustomEvent("game:review", {detail: {kind, item, place}})), "btn-primary");
        review.title = "Look back at the map as it was just before";
        return review;
    }

    /** A button that acts on an inbox item. */
    actionButton(label, action, classes) {
        return smallButton(label, action, classes);
    }

    /** A team that went below 0 when the helpdesk turned down pending coins it had spent (game/shortfalls.py). */
    reviewItem(review) {
        const team = this.layer.teams.get(review.team);
        const item = document.createElement("li");
        item.className = "py-2";
        const title = document.createElement("div");
        title.className = "flex items-center gap-1 flex-wrap font-semibold";
        title.append("⚠ ", team ? teamChip(team) : "A team", ` is ${coinsText(shortBy(review, team))} short`);
        const open = review.effects.filter((payment) => !payment.resolution).length;
        const detail = textElement("p", `${open} ${open === 1 ? "payment" : "payments"} to settle`
            + `${review.gain.name ? ` · ${review.gain.name} turned down` : ""} · ${minutesAgoText(review.at)}`);
        detail.className = "opacity-70";
        const start = smallButton("Review shortfall", () => {
            new ShortfallReview(this.layer, review).open();
        }, "btn-sm btn-primary w-full mt-1");
        start.classList.remove("btn-xs");
        item.append(title, detail, start);
        return item;
    }

    item(flag) {
        const team = this.layer.teams.get(flag.team);
        const point = this.layer.map.routePoints.get(flag.route_point)?.data;
        const item = document.createElement("li");
        item.className = "py-2";

        const title = document.createElement("div");
        title.className = "flex items-center gap-1 flex-wrap";
        const unclaim = flag.action === "unclaim";
        title.append(team ? teamChip(team) : "A team", unclaim ? " unclaimed " : " claimed ",
            textElement("strong", point?.name ?? withArticle(term("route_point"))));
        const detail = textElement("p", `${flag.distance_m === null
            ? "No GPS position for the team"
            : `GPS: ${distanceText(flag.distance_m)} away`} · ${minutesAgoText(flag.at)}`);
        detail.className = "opacity-70";

        const buttons = document.createElement("div");
        buttons.className = "flex gap-1 mt-1 flex-wrap";
        buttons.append(
            this.reviewButton("claimFlags", flag, {kind: "route_point", id: flag.route_point}),
            smallButton("Locate", () => {
                this.layer.locateFlag(flag);
            }, "btn-outline"),
            unclaim
                ? this.actionButton("Reclaim", () => this.reclaim(flag, team, point), "btn-error btn-outline")
                : this.actionButton("Unclaim", () => this.unclaim(flag, team, point), "btn-error btn-outline"),
            this.actionButton("Fine", () => this.layer.approveFlag(flag), "btn-ghost"),
        );
        item.append(title, detail);
        const holder = this.layer.claimingTeams(flag.route_point)[0];
        if (holder && holder.id !== flag.team) {
            // It went on since: undoing it now is not the same as undoing it then.
            const since = document.createElement("p");
            since.append("Now: ", teamChip(holder), " holds it.");
            item.append(since);
        }
        item.append(buttons);
        return item;
    }

    /** A team's photo of a bounty. */
    photoItem(claim) {
        const team = this.layer.teams.get(claim.team);
        const item = document.createElement("li");
        item.className = "py-2";

        const title = document.createElement("div");
        title.className = "flex items-center gap-1 flex-wrap";
        title.append(team ? teamChip(team) : "A team", claim.instant ? " won " : " sent a photo of ",
            textElement("strong", claim.name));

        const caption = `${team?.name ?? "A team"} at ${claim.name}`;
        if (claim.photo == null) {
            // Removed some days after the game (purge_photos).
            const gone = textElement("p", "The photo was removed.");
            gone.className = "opacity-70 italic";
            item.append(title, gone);
            return this.photoItemRest(item, claim);
        }
        const thumbnail = document.createElement("button");
        thumbnail.type = "button";
        thumbnail.className = "block mt-1";
        thumbnail.title = "Show the photo large";
        const image = document.createElement("img");
        image.src = photoUrl(this.layer.config, claim.photo, true);
        image.alt = `Photo: ${caption}`;
        image.loading = "lazy";
        image.className = "rounded-box max-h-40 object-contain";
        thumbnail.append(image);
        thumbnail.addEventListener("click", () => {
            showPhoto(this.layer.config, claim.photo, caption);
        });

        item.append(title, thumbnail);
        return this.photoItemRest(item, claim);
    }

    /** What a bounty photo's inbox item shows under the photo: when and where, the note and the buttons. */
    photoItemRest(item, claim) {
        const detail = textElement("p", [
            claim.distance_m === null ? "No GPS position for the team" : `GPS: ${distanceText(claim.distance_m)} away`,
            minutesAgoText(claim.at),
            ...(claim.instant ? [`got ${coinsText(claim.coins)}, pending`] : []),
        ].join(" · "));
        detail.className = "opacity-70";

        const buttons = document.createElement("div");
        buttons.className = "flex gap-1 mt-1 flex-wrap";
        buttons.append(this.reviewButton("bountyClaims", claim, {kind: "bounty", id: claim.bounty}));
        if (this.layer.map.bounties.has(claim.bounty)) {
            buttons.append(smallButton("Locate", () => {
                this.layer.locateBountyClaim(claim);
            }, "btn-outline"));
        }
        buttons.append(
            this.actionButton(claim.instant ? "Fine" : "Approve", () => this.layer.approveBountyClaim(claim), "btn-success"),
            this.actionButton(claim.instant ? "Undo win" : "Reject", () => this.layer.rejectBountyClaim(claim),
                "btn-error btn-outline"),
        );
        item.append(detail);
        const rivals = this.rivals(claim);
        if (rivals) item.append(rivals);
        if (claim.note) {
            const note = textElement("p", `“${claim.note}”`);
            note.className = "italic";
            item.append(note);
        }
        item.append(buttons);
        return item;
    }

    /** A team's photo for a page of its photo book. */
    photoBookItem(entry) {
        const team = this.layer.teams.get(entry.team);
        const item = document.createElement("li");
        item.className = "py-2";

        const title = document.createElement("div");
        title.className = "flex items-center gap-1 flex-wrap";
        title.append("📷 ", team ? teamChip(team) : "A team", " photo book: ", textElement("strong", entry.name));
        item.append(title);

        const caption = `${team?.name ?? "A team"}: ${entry.name}`;
        if (entry.photo == null) {
            const gone = textElement("p", "The photo was removed.");
            gone.className = "opacity-70 italic";
            item.append(gone);
        } else {
            const thumbnail = document.createElement("button");
            thumbnail.type = "button";
            thumbnail.className = "block mt-1";
            thumbnail.title = "Show the photo large";
            const image = document.createElement("img");
            image.src = photoUrl(this.layer.config, entry.photo, true);
            image.alt = `Photo: ${caption}`;
            image.loading = "lazy";
            image.className = "rounded-box max-h-40 object-contain";
            thumbnail.append(image);
            thumbnail.addEventListener("click", () => {
                showPhoto(this.layer.config, entry.photo, caption);
            });
            item.append(thumbnail);
        }
        const detail = textElement("p", [
            minutesAgoText(entry.at),
            ...(entry.instant && entry.coins ? [`got ${coinsText(entry.coins)}, pending`] : []),
        ].join(" · "));
        detail.className = "opacity-70";
        item.append(detail);
        if (entry.note) {
            const note = textElement("p", `“${entry.note}”`);
            note.className = "italic";
            item.append(note);
        }

        const buttons = document.createElement("div");
        buttons.className = "flex gap-1 mt-1 flex-wrap";
        const page = textElement("a", "Open in book");
        page.href = `${this.layer.config.photoBookUrl}${encodeURIComponent(entry.task)}/?team=${encodeURIComponent(entry.team)}`;
        page.className = "btn btn-xs btn-ghost";
        buttons.append(
            this.reviewButton("photoBookEntries", entry),
            this.actionButton(entry.instant ? "Fine" : "Approve", () => this.layer.approvePhotoBookEntry(entry), "btn-success"),
            this.actionButton(entry.instant ? "Undo" : "Reject", () => this.layer.rejectPhotoBookEntry(entry),
                "btn-error btn-outline"),
            page,
        );
        item.append(buttons);
        return item;
    }

    /** A team started a challenge while its GPS did not show it there. */
    challengeStartItem(flag) {
        const team = this.layer.teams.get(flag.team);
        const item = document.createElement("li");
        item.className = "py-2";
        const title = document.createElement("div");
        title.className = "flex items-center gap-1 flex-wrap";
        title.append(team ? teamChip(team) : "A team", " started ", textElement("strong", challengeLabel(flag)));
        const going = this.layer.challengeAttempt(flag.challenge)?.id === flag.id;
        const detail = textElement("p", [
            flag.distance_m === null ? "No GPS position for the team" : `GPS: ${distanceText(flag.distance_m)} away`,
            minutesAgoText(flag.at),
            ...(going ? [] : ["got the challenge since"]),
        ].join(" · "));
        detail.className = "opacity-70";

        const buttons = document.createElement("div");
        buttons.className = "flex gap-1 mt-1 flex-wrap";
        buttons.append(this.reviewButton("challengeStartFlags", flag, {kind: "challenge", id: flag.challenge}));
        if (this.layer.map.challenges.has(flag.challenge)) {
            buttons.append(smallButton("Locate", () => {
                const position = this.layer.positions.get(flag.team);
                this.layer.map.showPlace("challenge", flag.challenge, position ? [position] : []);
            }, "btn-outline"));
        }
        buttons.append(
            going
                ? this.actionButton("Stop attempt…", () => this.layer.stopAttempt(flag.challenge), "btn-error btn-outline")
                : this.actionButton("Remove award…", () => this.layer.removeChallengeAward(flag.challenge),
                    "btn-error btn-outline"),
            this.actionButton("Fine", () => this.layer.approveChallengeStart(flag), "btn-ghost"),
        );
        item.append(title, detail, buttons);
        return item;
    }

    /** A team says it did a challenge. */
    challengeReportItem(report) {
        const team = this.layer.teams.get(report.team);
        const item = document.createElement("li");
        item.className = "py-2";

        const title = document.createElement("div");
        title.className = "flex items-center gap-1 flex-wrap";
        const competing = this.competingReports(report);
        if (competing) {
            const place = competing.indexOf(report) + 1;
            const badge = textElement("span", ordinal(place));
            badge.className = `badge badge-sm ${place === 1 ? "badge-success" : "badge-ghost"}`;
            badge.title = `Reported ${place === 1 ? "first" : ordinal(place)} of ${competing.length} teams`;
            title.append(badge);
        }
        title.append("⚑ ", team ? teamChip(team) : "A team", report.instant ? " did " : " says it did ",
            textElement("strong", challengeLabel(report)));
        const detail = textElement("p", [
            // Only for a challenge with a location (challenges/reports.py): how near the team's GPS came.
            ...(report.distance_m != null ? [`GPS: ${distanceText(report.distance_m)} away`] : []),
            minutesAgoText(report.at),
            ...(report.instant ? [`got its reward${report.coins ? ` (${coinsText(report.coins)}, pending)` : ""}`] : []),
        ].join(" · "));
        detail.className = "opacity-70";
        item.append(title, detail);
        if (competing) {
            const others = competing.flatMap((other, i) => (other === report ? [] : [[other.team, ` (${ordinal(i + 1)})`]]));
            item.append(this.rivalsLine("⚠ Also reported by ", others, ": approving this one rejects theirs."));
        }
        if (report.note) {
            const note = textElement("p", `“${report.note}”`);
            note.className = "italic";
            item.append(note);
        }

        const buttons = document.createElement("div");
        buttons.className = "flex gap-1 mt-1 flex-wrap";
        buttons.append(this.reviewButton("challengeReports", report, {kind: "challenge", id: report.challenge}));
        if (this.layer.map.challenges.has(report.challenge)) {
            buttons.append(smallButton("Locate", () => {
                const position = this.layer.positions.get(report.team);
                this.layer.map.showPlace("challenge", report.challenge, position ? [position] : []);
            }, "btn-outline"));
        }
        buttons.append(
            this.actionButton(report.instant ? "Fine" : "Approve…", () => this.layer.approveChallengeReport(report),
                "btn-success"),
            this.actionButton(report.instant ? "Undo…" : "Reject…", () => (report.instant
                ? this.layer.undoChallengeReport(report)
                : this.layer.rejectChallengeReport(report)), "btn-error btn-outline"),
        );
        item.append(buttons);
        return item;
    }

    /**
     * Every report waiting on the same challenge as `report`, first one first; null when it is the
     * only one, or when several teams can do the challenge (then reports do not compete).
     */
    competingReports(report) {
        if (this.layer.challengeMultiTeam) return null;
        const all = [...this.layer.challengeReports.values()]
            .filter((other) => other.challenge === report.challenge)
            .sort((a, b) => a.at.localeCompare(b.at) || a.id - b.id);
        return all.length > 1 ? all : null;
    }

    /** "⚠ Also sent by Red (earlier), Blue (later): …": `teams` is [team id, " (earlier)"] pairs. */
    rivalsLine(start, teams, end) {
        const line = document.createElement("div");
        line.className = "flex items-center gap-1 flex-wrap text-warning-content bg-warning/30 rounded px-1 mt-1";
        line.append(start);
        teams.forEach(([id, label], i) => {
            const team = this.layer.teams.get(id);
            if (i > 0) line.append(", ");
            line.append(team ? teamChip(team) : "a team", label);
        });
        line.append(end);
        return line;
    }

    /**
     * The other teams waiting with a photo of the same bounty, each marked
     * earlier or later than this one; null when there are none.
     */
    rivals(claim) {
        const others = [...this.layer.bountyClaims.values()]
            .filter((other) => other.bounty === claim.bounty && other.id !== claim.id)
            .sort((a, b) => a.at.localeCompare(b.at));
        if (others.length === 0) return null;
        return this.rivalsLine("⚠ Also sent by ",
            others.map((other) => [other.team, other.at < claim.at ? " (earlier)" : " (later)"]),
            ": approving this one rejects theirs.");
    }

    async unclaim(flag, team, point) {
        const yes = await askConfirm(
            `${team?.name ?? "The team"} loses its claim on ${point?.name ?? `this ${term("route_point")}`}. `
            + "Did you check with the team?",
            {title: "Unclaim?", confirmLabel: "Unclaim"},
        );
        if (yes) await this.layer.send(flag.route_point, "unclaim", flag.team);
    }

    /** Undo a doubtful unclaim: claim the route point back for the team (at the current price). */
    async reclaim(flag, team, point) {
        const name = point?.name ?? `this ${term("route_point")}`;
        if (this.layer.claims.get(flag.route_point)?.has(flag.team)) return;
        if (this.layer.isFull(flag.route_point)) {
            showMessage(`${name} is full now, so it can't be claimed back. Unclaim another team first, or mark this fine.`,
                `${term("route_point", true)} full`);
            return;
        }
        const cost = this.layer.claimCost(flag.route_point, flag.team);
        const yes = await askConfirm(
            `${team?.name ?? "The team"} gets its claim on ${name} back`
            + `${cost > 0 ? `, paying ${coinsText(cost)} (adjust its ${term("coins")} if it shouldn't)` : ""}. `
            + "Did you check with the team?",
            {title: "Claim it back?", confirmLabel: "Reclaim"},
        );
        if (yes) await this.layer.send(flag.route_point, "claim", flag.team);
    }
}

/** "just now" or "12 min ago". */
function minutesAgoText(timestamp) {
    const seconds = ageSeconds(timestamp);
    return seconds < 60 ? "just now" : `${minutesText(seconds)} ago`;
}

/** "1st", "2nd", "3rd", "4th", ... */
function ordinal(n) {
    const tens = n % 100;
    const suffix = tens >= 11 && tens <= 13 ? "th" : {1: "st", 2: "nd", 3: "rd"}[n % 10] ?? "th";
    return `${n}${suffix}`;
}


/** How many coins the team of `review` is short now (its deficit when the review opened, if unknown). */
function shortBy(review, team) {
    return team?.coins != null ? Math.max(0, -team.coins) : review.deficit;
}

/**
 * The dialog that settles a shortfall review (game/shortfalls.py `settle`): an option per
 * payment, picked first and applied together. It shows what each pick does and where the
 * team ends up, from the options' "coins" (what they give the team back).
 */
class ShortfallReview {
    constructor(layer, review) {
        this.layer = layer;
        this.review = review;
        this.team = layer.teams.get(review.team);
        this.picks = new Map(); // payment id -> {option, team (retarget)}
        this.payments = review.effects.filter((payment) => !payment.resolution);
    }

    get teamName() {
        return this.team?.name ?? "The team";
    }

    get coinsNow() {
        return this.team?.coins ?? -this.review.deficit;
    }

    get coinsAfter() {
        let coins = this.coinsNow;
        for (const pick of this.picks.values()) coins += pick.option.coins ?? 0;
        return coins;
    }

    async open() {
        const review = this.review;
        const intro = textElement("p", `${review.gain.name ? `“${review.gain.name}” was` : "A win was"}`
            + ` turned down after ${this.teamName} had spent its pending ${term("coins")}. Pick what to do with`
            + " each payment they went into. Nothing happens until you apply.");
        intro.className = "text-sm";
        this.status = document.createElement("div");
        const list = document.createElement("ul");
        list.className = "flex flex-col divide-y divide-base-300 border-y border-base-300";
        list.append(...this.payments.map((payment) => this.paymentRow(payment)));
        for (const settled of review.effects.filter((payment) => payment.resolution)) {
            const row = textElement("li", `${capitalized(settled.what)}: ${RESOLUTION_WORDS[settled.resolution] ?? settled.resolution}`);
            row.className = "py-2 text-sm opacity-60";
            list.append(row);
        }
        this.then = document.createElement("div");
        this.then.className = "flex flex-col gap-1";
        this.error = textElement("p", "");
        this.error.className = "text-error text-sm hidden";
        this.refresh();

        const body = await openDialog({
            title: `${this.teamName} is ${coinsText(shortBy(review, this.team))} short`,
            body: [intro, this.status, list, this.then, this.error],
            actions: [
                {label: "Cancel", value: () => null},
                {label: "Apply", primary: true, value: () => this.body()},
            ],
        });
        if (!body) return;
        const result = await this.layer.post(`${this.layer.config.coinReviewBaseUrl}${review.id}/settle`, body);
        for (const event of result?.events ?? []) this.layer.apply(event);
    }

    paymentRow(payment) {
        const row = document.createElement("li");
        row.className = "py-2 flex flex-col gap-1";
        const what = document.createElement("p");
        what.append(capitalized(payment.what));
        const pending = textElement("span", ` · ${coinsText(payment.coins)} of it pending`);
        pending.className = "opacity-60";
        what.append(pending);

        const group = document.createElement("div");
        group.className = "join flex-wrap";
        group.setAttribute("role", "radiogroup");
        const effect = textElement("p", "Not picked: stays as it is for now");
        effect.className = "text-sm opacity-60";
        const others = [...this.layer.teams.values()].filter((t) => t.id !== this.review.team);
        const teamSelect = document.createElement("select");
        teamSelect.className = "select select-sm w-full hidden";
        teamSelect.setAttribute("aria-label", "Team to pay instead");
        for (const t of others) {
            const option = textElement("option", t.name);
            option.value = String(t.id);
            teamSelect.append(option);
        }
        const unavailable = [];
        for (const option of payment.options) {
            if (!option.available) {
                unavailable.push(`${option.label}: ${option.why}`);
                continue;
            }
            const radio = document.createElement("input");
            radio.type = "radio";
            radio.name = `payment-${payment.id}`;
            radio.value = option.choice;
            radio.className = "join-item btn btn-sm";
            radio.setAttribute("aria-label", option.label);
            radio.addEventListener("change", () => {
                this.picks.set(payment.id, {option, team: () => teamSelect.value});
                teamSelect.classList.toggle("hidden", option.choice !== "retarget");
                effect.replaceChildren(...this.effectText(option, teamSelect));
                effect.className = "text-sm";
                this.refresh();
            });
            teamSelect.addEventListener("change", () => {
                if (this.picks.get(payment.id)?.option === option) effect.replaceChildren(...this.effectText(option, teamSelect));
            });
            group.append(radio);
        }
        row.append(what, group, teamSelect, effect);
        if (unavailable.length) {
            const why = textElement("p", unavailable.join(" · "));
            why.className = "text-xs opacity-60";
            row.append(why);
        }
        return row;
    }

    /** What an option does, in words: to this team's coins, and to other teams'. */
    effectText(option, teamSelect) {
        const parts = [];
        const picked = teamSelect.selectedOptions[0]?.textContent ?? "the team you pick";
        if (option.coins > 0) parts.push(`${this.teamName} gets ${coinsText(option.coins)} back`);
        else if (option.coins < 0) parts.push(`${this.teamName} pays ${coinsText(-option.coins)}`);
        if (option.choice === "retarget") parts.push(`those ${term("coins")} go to ${picked} instead of where they went`);
        if (option.choice === "keep") parts.push("the payment stands");
        if (option.note) parts.push(option.note);
        return [capitalized(parts.join("; ")) || "No change to coins"];
    }

    /** Redraw where the team ends up and the choices for what is left. */
    refresh() {
        const now = this.coinsNow;
        const after = this.coinsAfter;
        const line = document.createElement("p");
        line.className = "text-sm flex justify-between gap-2";
        line.append(textElement("span", `${this.teamName} has ${now} now`),
            textElement("strong", this.picks.size ? `after these picks: ${after}` : ""));
        const progress = document.createElement("progress");
        progress.className = `progress w-full ${after >= 0 ? "progress-success" : "progress-warning"}`;
        progress.max = Math.max(1, -now);
        progress.value = Math.min(progress.max, Math.max(0, after - now));
        this.status.replaceChildren(line, progress);

        const unpicked = this.payments.length - this.picks.size;
        const choices = [];
        if (after >= 0) {
            this.then.replaceChildren(textElement("p", `${this.teamName} is back at ${after}: the review closes.`));
            this.thenValue = () => "close";
            return;
        }
        if (unpicked) choices.push(["open", `Keep the review open for the ${unpicked} not picked`]);
        // Leaving the team short comes before writing it off, which hands out coins.
        choices.push(["close", `Close the review: ${this.teamName} stays at ${after}`]);
        choices.push(["write-off", `Write off the rest: ${after} → 0`]);
        const previous = this.then.querySelector("input:checked")?.value;
        const keep = choices.some(([value]) => value === previous) ? previous : choices[0][0];
        const heading = textElement("p", "Then");
        heading.className = "text-sm font-semibold";
        this.then.replaceChildren(heading, ...choices.map(([value, label]) => {
            const choice = document.createElement("label");
            choice.className = "label text-sm gap-2 cursor-pointer";
            const radio = document.createElement("input");
            radio.type = "radio";
            radio.name = "then";
            radio.value = value;
            radio.className = "radio radio-sm";
            radio.checked = value === keep;
            choice.append(radio, textElement("span", label));
            return choice;
        }));
        this.thenValue = () => this.then.querySelector("input:checked")?.value ?? keep;
    }

    /** The call's body, or undefined (the dialog stays open) when there is nothing to do. */
    body() {
        const then = this.thenValue();
        if (then === "open" && !this.picks.size) {
            this.error.textContent = "Pick what to do with a payment first.";
            this.error.classList.remove("hidden");
            return undefined;
        }
        const body = new URLSearchParams({then});
        for (const [paymentId, pick] of this.picks) {
            body.set(`choice-${paymentId}`, pick.option.choice);
            if (pick.option.choice === "retarget") body.set(`team-${paymentId}`, pick.team());
        }
        return body;
    }
}

function capitalized(text) {
    return text.charAt(0).toUpperCase() + text.slice(1);
}
