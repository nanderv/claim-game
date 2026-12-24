/*
 * How far it is between two places along the map's lines, for the travel times of simulated games
 * (GameLayer.travelEstimate).
 *
 * The network is made of the lines as they are drawn. A route point is on the lines that stop at it
 * (RoutePoint.lines), where they pass within LINE_REACH_M of it, as in maps/geometry.py. One changes
 * lines only at a route point: lines that merely cross do not meet. Neighbours that no line connects
 * are linked straight. A place that is not on a route point is reached straight from the nearest one.
 */
"use strict";

const LINE_REACH_M = 50; // maps/geometry.py LINE_REACH

class TravelNetwork {
    /** `routePoints` and `lines` as the map's data has them (maps/models.py to_dict). */
    constructor(routePoints, lines) {
        this.routePoints = routePoints;
        this.edges = new Map(); // node -> Map of the nodes next to it -> metres
        this.parents = new Map(); // node -> another node of the same piece of line (pieceOf)
        const attached = new Map(routePoints.map(({id}) => [id, []])); // route point id -> its nodes on lines
        for (const line of lines) this.addLine(line, attached);
        const byId = new Map(routePoints.map((point) => [point.id, point]));
        for (const {id, neighbours, ...spot} of routePoints) {
            for (const {id: other} of neighbours || []) {
                const there = byId.get(other);
                if (!there || other === id) continue;
                // The straight way would cut the corners of a line that goes there.
                const pieces = new Set(attached.get(id).map((node) => this.pieceOf(node)));
                if (attached.get(other).some((node) => pieces.has(this.pieceOf(node)))) continue;
                this.connect(stopNode(id), stopNode(other), distanceMeters(spot, there));
            }
        }
    }

    addLine(line, attached) {
        const coords = line.coords ?? [];
        if (coords.length === 0) return;
        const parts = typeof coords[0][0] === "number" ? [coords] : coords;
        const stopsHere = (point) => (point.lines || []).some((ref) => ref.id === undefined ? ref.name === line.name : ref.id === line.id);
        const listed = this.routePoints.filter(stopsHere);
        // A line without any route point may just not have been filled in: go by where it passes.
        const stops = listed.length > 0 ? listed : this.routePoints;
        for (const part of parts) {
            const corners = part.map(([longitude, latitude]) => ({longitude, latitude}));
            // Parts of one line that share a corner meet there; other lines have corners of their own.
            const nodes = corners.map((corner) => `${line.id}:${corner.longitude.toFixed(5)},${corner.latitude.toFixed(5)}`);
            const onSegment = corners.slice(1).map(() => []); // [{node, t}] per segment
            for (const stop of stops) {
                for (const {segment, t, distance} of passes(stop, corners)) {
                    const node = `${line.id}:${stop.id}:${nodes[segment]}:${t}`;
                    onSegment[segment].push({node, t});
                    this.connect(stopNode(stop.id), node, distance);
                    attached.get(stop.id).push(node);
                }
            }
            onSegment.forEach((spots, i) => {
                const length = distanceMeters(corners[i], corners[i + 1]);
                const along = [{node: nodes[i], t: 0}, ...spots.sort((a, b) => a.t - b.t), {node: nodes[i + 1], t: 1}];
                for (let j = 1; j < along.length; j++) {
                    const [a, b] = [along[j - 1], along[j]];
                    this.connect(a.node, b.node, (b.t - a.t) * length);
                    this.parents.set(this.pieceOf(a.node), this.pieceOf(b.node));
                }
            });
        }
    }

    connect(a, b, meters) {
        if (a === b) return;
        for (const [from, to] of [[a, b], [b, a]]) {
            if (!this.edges.has(from)) this.edges.set(from, new Map());
            const next = this.edges.get(from);
            next.set(to, Math.min(meters, next.get(to) ?? Infinity));
        }
    }

    /** One node that stands for every node connected to `node` along the same line. */
    pieceOf(node) {
        let root = node;
        while (this.parents.has(root) && this.parents.get(root) !== root) root = this.parents.get(root);
        while (node !== root) {
            const next = this.parents.get(node);
            this.parents.set(node, root);
            node = next;
        }
        return root;
    }

    /**
     * The way between two {latitude, longitude}: {meters, straight}. It follows the lines between the
     * route points nearest to both, and goes straight for what is left at either end. When nothing
     * connects those two, the lines are followed as far as they help, from either end. `straight`: no
     * line helps, so it is the distance as the crow flies.
     */
    between(from, to) {
        const direct = distanceMeters(from, to);
        const [start, end] = [this.nearest(from), this.nearest(to)];
        // Around the same route point there is no line to follow.
        if (start === end) return {meters: direct, straight: start === null};
        const ways = [[from, start, to], [to, end, from]].map(([here, first, there]) => {
            const along = this.distancesFrom(stopNode(first.id));
            const last = this.nearest(there, ({id}) => along.has(stopNode(id)));
            const meters = along.get(stopNode(last.id));
            return {meters: distanceMeters(here, first) + meters + distanceMeters(last, there), straight: meters === 0};
        }).filter(({straight}) => !straight).sort((a, b) => a.meters - b.meters);
        return ways[0] ?? {meters: direct, straight: true};
    }

    /** The route point nearest to `spot`, of those that `allowed` lets through; null without any. */
    nearest(spot, allowed = () => true) {
        let best = null;
        let bestDistance = Infinity;
        for (const point of this.routePoints) {
            const distance = distanceMeters(spot, point);
            if (distance < bestDistance && allowed(point)) [best, bestDistance] = [point, distance];
        }
        return best;
    }

    /** Metres along the shortest way from a node to each it can reach (Dijkstra): node -> metres. */
    distancesFrom(start) {
        const best = new Map([[start, 0]]);
        const heap = [[0, start]]; // a binary heap, nearest first
        while (heap.length > 0) {
            const [meters, node] = popNearest(heap);
            if (meters > best.get(node)) continue; // a shorter way was found since
            for (const [next, length] of this.edges.get(node) ?? []) {
                const total = meters + length;
                if (total < (best.get(next) ?? Infinity)) {
                    best.set(next, total);
                    pushNearest(heap, [total, next]);
                }
            }
        }
        return best;
    }
}

function stopNode(id) {
    return `stop:${id}`;
}

/**
 * Where a line passes within reach of `spot`: [{segment, t, distance}], the closest spot of each time it
 * comes by, as a line can pass the same place twice (out and back, or a loop).
 */
function passes(spot, corners) {
    const found = [];
    let current = null;
    for (let segment = 0; segment < corners.length - 1; segment++) {
        const near = nearestOnSegment(spot, corners[segment], corners[segment + 1]);
        if (near.distance > LINE_REACH_M) {
            current = null;
        } else if (current === null) {
            current = {segment, ...near};
            found.push(current);
        } else if (near.distance < current.distance) {
            Object.assign(current, {segment, ...near});
        }
    }
    return found;
}

function pushNearest(heap, item) {
    let i = heap.push(item) - 1;
    while (i > 0) {
        const parent = (i - 1) >> 1;
        if (heap[parent][0] <= item[0]) break;
        heap[i] = heap[parent];
        i = parent;
    }
    heap[i] = item;
}

function popNearest(heap) {
    const top = heap[0];
    const last = heap.pop();
    if (heap.length === 0) return top;
    let i = 0;
    for (;;) {
        let child = 2 * i + 1;
        if (child >= heap.length) break;
        if (child + 1 < heap.length && heap[child + 1][0] < heap[child][0]) child += 1;
        if (heap[child][0] >= last[0]) break;
        heap[i] = heap[child];
        i = child;
    }
    heap[i] = last;
    return top;
}
