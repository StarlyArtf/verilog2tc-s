"""Structure-aware, transactional routing on a decoded fixed-placement board."""

from collections import Counter, defaultdict, deque
from statistics import median

from .tc_binary import build_nets
from .tc_geometry import cleanup_wires, transform
from .tc_route import MazeRouter
from .tc_routing_readback import inspect_routes, line_points, routing_roles
from .tc_routing_skeleton import RoutingChannel, SchematicTrack, TrackRequest, assign_ordered_tracks
from .tc_topology import analyze_nets, bus_groups
from .tc_validation import layout_components


class StructuredRouter(MazeRouter):
    def __init__(self, graph, board, context, config=None):
        self.board = board
        self.context = context
        self.original = inspect_routes(graph, board, context)
        components = layout_components(graph, board["components"])
        nets = analyze_nets(graph)
        super().__init__(graph, {n:c["pos"] for n,c in enumerate(components)}, pad=1,
                         config=config, nets=nets, rotations={n:c["rot"] for n,c in enumerate(components)})
        points = [p for wires in self.original.wires.values() for w in wires for p in w["points"]]
        xs, ys = zip(*(points + list(self.body | self.pin_net.keys())))
        self.xmin, self.ymin, self.xmax, self.ymax = min(xs),min(ys),max(xs),max(ys)
        self.records = dict(self.original.wires)
        self.local_box = None
        self.local_avoid = ()
        self.escapes = defaultdict(dict)
        self.in_transaction = False
        self.grammar = False
        self.events = []
        self.channels = []
        self.requests = []
        self.failed_assignments = set()
        self.local_searches = 0
        self.protected_pairs = set()
        self.attempts = Counter()
        self.roles = {n: routing_roles(graph,net,context.get("region_of",{}),context.get("datapath",()))
                      for n,net in nets.items()}
        for n, net in nets.items():
            entries = [(net.driver, self.footprints[n].output), *(
                (p, self.footprints[p.node].inputs[p.index]) for p in net.sinks)]
            for pin, point in entries:
                kind = graph.nodes[pin.node]["kind"]
                heading = ((0,1) if kind.startswith("switch_") and pin.index == 0 else
                           (0,-1) if kind == "decoder_3" and pin.index == 1 else pin.heading)
                heading = transform(heading,(0,0),self.rotations[pin.node])
                p = point[0]+heading[0], point[1]+heading[1]
                if p not in self.body and p not in self.pin_net:
                    self.escapes[p].setdefault(int(heading[0] == 0), set()).add(n)
        for net, wires in self.records.items():
            for wire in wires:
                self._commit_vertices(net, wire["points"])

    def _can_use_cell(self, x, y, orient, net_id, is_via=False):
        if self.local_box:
            x0,y0,x1,y1 = self.local_box
            if not (x0 <= x <= x1 and y0 <= y <= y1):
                return False
            if any(a <= x <= c and b <= y <= d for a,b,c,d in self.local_avoid):
                return False
        if self.in_transaction:
            escape = self.escapes.get((x,y), {})
            if (any(net_id not in owners for owners in escape.values()) if is_via
                else orient in escape and net_id not in escape[orient]):
                return False
        return super()._can_use_cell(x,y,orient,net_id,is_via)

    def paths(self):
        return {n: tuple(tuple(v) for v in paths) for n,paths in self.net_paths.items()}

    def wires(self):
        return [w for _,records in sorted(self.records.items()) for w in records]

    def _points(self, net):
        info = self.nets[net]
        src = self.footprints[net].output
        sinks = [self.footprints[pin.node].inputs[pin.index] for pin in info.sinks]
        return src, sinks

    def _pairs(self):
        return Counter(tuple(sorted((n,self.v_occ[p]))) for p,n in self.h_occ.items()
                       if p in self.v_occ and self.v_occ[p] != n)

    def _objective(self, records):
        pairs = self._pairs()
        score = sum(pairs.values()), sum(n-1 for n in pairs.values())
        dirs = defaultdict(set)
        length = 0
        for net,wires in records.items():
            for w in wires:
                for a,b in zip(w["points"], w["points"][1:]):
                    axis = a[0] == b[0]
                    dirs[net,a].add(axis)
                    dirs[net,b].add(axis)
                    length += abs(a[0]-b[0])+abs(a[1]-b[1])
        bends = sum(len(axes) == 2 for axes in dirs.values())
        return score + ((bends,length) if self.grammar else (length,bends))

    def _set_track(self, net, track, *, check=True):
        for p in list(self.reserved):
            axes = self.reserved[p]
            for axis in [axis for axis, owner in axes.items() if owner == net]:
                del axes[axis]
            if not axes:
                del self.reserved[p]
        self.tracks.pop(net, None)
        if track is None:
            return True
        span = [track.point(track.start), track.point(track.end)]
        if check and not self._can_commit(net, span):
            return False
        for p in line_points(*span):
            self.reserved.setdefault(p,{})[int(track.vertical)] = net
        self.tracks[net] = track
        return True

    def try_routes(self, affected, build, tracks=None, phase="reroute"):
        """Commit only connected, geometrically legal and improving transactions."""
        affected = tuple(affected)
        tracks = tracks or {}
        old_tracks = {n: self.tracks.get(n) for n in affected}
        old = {n: self.records[n] for n in affected}
        self.attempts[phase] += 1
        tracked = [pair for pair in self.protected_pairs if set(pair).intersection(affected)]
        pair_limits = {pair: self._pairs()[pair] for pair in tracked}
        previous = self._objective(old)
        new = {}
        accepted = False
        for n in affected:
            self._uncommit_net(n)
        self.in_transaction = True
        try:
            for n in affected:
                if n in tracks and not self._set_track(n, tracks[n]):
                    return False
            for n in affected:
                if not build(n):
                    return False
                wires = cleanup_wires(self.export_wires((n,)), set(self.pin_net))
                groups = build_nets(wires)
                src, sinks = self._points(n)
                if len(groups) != 1 or not {src,*sinks} <= groups[0]["endpoints"]:
                    return False
                self._uncommit_net(n)
                for wire in wires:
                    if not self._can_commit(n,wire["points"]):
                        return False
                    self._commit_vertices(n,wire["points"])
                if n in self.tracks:
                    axis = int(self.tracks[n].vertical)
                    track = self.tracks[n]
                    if not any((a[0] == b[0]) == axis and a[1-axis] == track.coordinate
                               and max(min(a[axis],b[axis]),track.start) < min(max(a[axis],b[axis]),track.end)
                               for w in wires for a,b in zip(w["points"],w["points"][1:])):
                        return False
                new[n] = wires
            current = self._objective(new)
            if current >= previous or any(self._pairs()[pair] > count for pair,count in pair_limits.items()):
                return False
            self.records.update(new)
            self.events.append({"phase": phase, "nets": affected, "before": previous, "after": current})
            accepted = True
            return True
        finally:
            self.in_transaction = False
            if not accepted:
                for n in affected:
                    self._uncommit_net(n)
                for n in affected:
                    self._set_track(n,None)
                for n in affected:
                    # The snapshot can contain an unused rail endpoint crossed
                    # orthogonally by a later legal route. Restore ownership
                    # exactly, without trying to turn that endpoint into a via.
                    self._set_track(n, old_tracks[n], check=False)
                for n,wires in old.items():
                    for w in wires:
                        self._commit_vertices(n,w["points"])

    def _local_access(self, net, tree, target):
        distance = lambda p: abs(p[0]-target[0])+abs(p[1]-target[1])
        ports = sorted((p for p in tree if self._can_use_cell(*p,0,net,is_via=True)),
                       key=lambda p:(distance(p),p))[:3]
        if not ports or distance(ports[0]) > 18:
            return None
        points = [target,*ports]
        xs,ys = zip(*points)
        self.local_box = min(xs)-3,min(ys)-3,max(xs)+3,max(ys)+3
        membership = self.context.get("region_of", {})
        related = {membership.get(net),*(membership.get(p.node) for p in self.nets[net].sinks)}
        self.local_avoid = tuple(box for name, box in self.context.get("regions",{}).items()
                                 if name not in related and name not in {"Internal Datapath"}
                                 and "Boundary" not in name and not name.startswith("primitive "))
        try:
            self.local_searches += 1
            return self._route_pair(net, set(ports), target, max_expansions=min(256,self.options.search_budget))
        finally:
            self.local_box = None
            self.local_avoid = ()

    def _branches(self, net, tree, terminals, allow_local=False):
        for target in terminals:
            if target in tree:
                continue
            distance = lambda p: abs(p[0]-target[0])+abs(p[1]-target[1])
            eligible = {p for p in tree if self._can_use_cell(*p,0,net,is_via=True)}
            nearby = sorted(eligible, key=lambda p:(distance(p),p))
            picks = nearby[:4]
            for axis in (0,1):
                aligned = next((p for p in nearby if p[axis] == target[axis]), None)
                if aligned is not None and aligned not in picks:
                    picks.append(aligned)
            def rank(route):
                cost, path = route
                if not self.grammar:
                    return cost, path
                steps = [(b[0]-a[0],b[1]-a[1]) for a,b in zip(path,path[1:])]
                turns = sum(a != b for a,b in zip(steps,steps[1:]))
                return cost[0], turns, sum(dx < 0 for dx, _ in steps), cost[1], path
            best = min((q for p in picks if (q := self._quick_path(
                net,p,target,escape=True,crossing_first=True))), key=rank, default=None)
            path = best[1] if best else self._local_access(net,tree,target) if allow_local else None
            if path is None:
                return False
            join = max((i for i,p in enumerate(path) if p in eligible), default=0)
            branch = path[join:]
            if len(branch) > 1:
                self._commit_path(net, branch)
                tree.update(branch)
        return True

    def build_tree(self, net, *, allow_local=False):
        src,sinks = self._points(net)
        track = self.tracks.get(net)
        if track is None:
            terminals = sorted(sinks,key=lambda p:(abs(p[0]-src[0])+abs(p[1]-src[1]),p))
            return self._branches(net, {src}, terminals, allow_local)
        span = [track.point(track.start),track.point(track.end)]
        if not self._can_commit(net,span):
            return False
        self._commit_vertices(net,span)
        axis = int(track.vertical)
        # Ordered taps grow the existing tree from one end of the shared rail.
        sinks = sorted(sinks,key=lambda p:(p[axis],p[1-axis]))
        return self._branches(net,set(line_points(*span)),[src,*sinks],allow_local)

    def shared_tree(self):
        for net in sorted(self.nets,key=lambda n:(-len(self.nets[n].sinks),n)):
            if len(self.nets[net].sinks) > 1 and self._net_crossings(net):
                self.try_routes([net], self.build_tree, phase="shared_tree")

    def _span(self, net, vertical):
        src,sinks = self._points(net)
        along = [p[int(vertical)] for p in (src,*sinks)]
        return min(along),max(along)

    def bus_first(self):
        operands = [n for n in self.nets if "shared_operand" in self.roles[n] and
                    "external_input" in self.roles[n]]
        operands.sort(key=lambda n:(-self.nets[n].width,self.footprints[n].output[1],n))
        bundle = operands[:2]
        if len(bundle) < 2:
            return
        pins = [p for n in bundle for p in (self._points(n)[0],*self._points(n)[1])]
        for vertical in (True,False):
            axis = int(vertical)
            normal = [p[1-axis] for p in pins]
            # Candidate rails are geometrically adjacent within an existing input/operand band.
            if vertical:
                edge = self.context.get("internal_bounds",(min(normal)+15,0,0,0))[0]
                lanes = range(min(normal)+2,edge)
            else:
                lanes = sorted(range(self.ymin,self.ymax+1), key=lambda i:(abs(i-median(normal)),i))
            lanes = list(lanes)[:24]
            for lane in lanes:
                tracks = {}
                for offset, n in enumerate(bundle):
                    first,last = self._span(n,vertical)
                    if first == last:
                        break
                    tracks[n] = SchematicTrack(n,"operand bundle",vertical,lane+offset,first,last,())
                if len(tracks) == len(bundle) and self.try_routes(bundle,self.build_tree,tracks,"bus_first"):
                    self.protected_pairs.add(tuple(sorted(bundle)))
                    self.channels.append(RoutingChannel("operand bundle",
                        (self.xmin,self.ymin,self.xmax,self.ymax),vertical,tuple(lanes)))
                    return

    @staticmethod
    def _channel_vertices(src, sink, track):
        axis = int(track.vertical)
        return list(dict.fromkeys([src,track.point(src[axis]),track.point(sink[axis]),sink]))

    def _path_crossings(self, net, vertices):
        points = set()
        for a,b in zip(vertices,vertices[1:]):
            other = self.h_occ if a[0] == b[0] else self.v_occ
            points.update(p for p in line_points(a,b) if other.get(p,net) != net)
        return len(points)

    def _channel_walk(self, net, src, sink, track):
        direct = self._channel_vertices(src,sink,track)
        choices = [direct]
        if track.vertical:
            sx,sy = src
            tx,ty = sink
            source_x, sink_x = sx+2, tx-2
            # Joint pin escape and channel entry. Each end retains its pad
            # identity and can reach a nearby row before joining the assigned lane.
            def access(y):
                return sorted({max(track.start,min(track.end,y+d)) for d in (0,-2,2,-5,5)})
            for a in access(sy):
                for b in access(ty):
                    if a != b:
                        choices.append(list(dict.fromkeys([
                            src,(source_x,sy),(source_x,a),track.point(a),
                            track.point(b),(sink_x,b),(sink_x,ty),sink,
                        ])))
        best = None
        for vertices in choices:
            if not self._can_commit(net,vertices):
                continue
            length = sum(abs(a[0]-b[0])+abs(a[1]-b[1]) for a,b in zip(vertices,vertices[1:]))
            rating = self._path_crossings(net,vertices), len(vertices), length, vertices
            if best is None or rating < best:
                best = rating
        return best

    def _build_ordered(self, net):
        src,sinks = self._points(net)
        if len(sinks) != 1:
            return self.build_tree(net)
        choice = self._channel_walk(net,src,sinks[0],self.tracks[net])
        if choice is None:
            return False
        self._commit_vertices(net,choice[-1])
        return True

    def ordered_channels(self):
        membership = self.context.get("region_of", {})
        groups = defaultdict(list)
        split = {n: (alias,bit) for alias, members in (bus_groups(self.nets) | self.context.get("logical_buses", {})).items()
                 for bit,n in members}
        for net, info in self.nets.items():
            if net in self.tracks or "inter_region" not in self.roles[net]:
                continue
            src,sinks = self._points(net)
            x = round((src[0]+median([p[0] for p in sinks]))/2)
            y0,y1 = self._span(net,True)
            if y0 == y1:
                continue
            role = "control" if "control" in self.roles[net] else "feedback" if info.feedback else "data"
            # One mounting band per role and region seam. Inputs still own their true pad order.
            vertical = role != "feedback"
            if not vertical:
                x = self.ymax-5
            groups[(role,x//12,vertical)].append((net,info,src,sinks))
        forbidden = self.body | self.pin_net.keys()
        for (role,bin_id,vertical), entries in sorted(groups.items()):
            channel = RoutingChannel(f"{role} channel {bin_id}",(self.xmin,self.ymin,self.xmax,self.ymax),
                                     vertical,tuple(range(bin_id*12-6,bin_id*12+18)),
                                     tuple(sorted({membership.get(node,"") for n,info,_,_ in entries
                                                   for node in (n,*(p.node for p in info.sinks))})))
            req = []
            for n,info,src,sinks in entries:
                lo,hi = self._span(n,vertical)
                if hi == lo:
                    continue
                axis = int(vertical)
                low_normal = self.xmin if vertical else self.ymin
                high_normal = self.xmax if vertical else self.ymax
                options = []
                for lane in channel.tracks:
                    if not low_normal <= lane <= high_normal:
                        continue
                    track = SchematicTrack(n,channel.id,vertical,lane,lo,hi,())
                    if any(track.point(x) in forbidden for x in range(lo,hi+1)):
                        continue
                    if len(sinks) == 1:
                        self.in_transaction = True
                        try:
                            choice = self._channel_walk(n,src,sinks[0],track)
                        finally:
                            self.in_transaction = False
                        if choice is None:
                            continue
                        crossings, _, length, _ = choice
                    else:
                        crossings = 0
                        length = sum(abs(p[1-axis]-lane) for p in (src,*sinks))
                    options.append((crossings,length,lane))
                alias, bit = split.get(n,("",0))
                if not options:
                    self.failed_assignments.add(n)
                req.append(TrackRequest(n,lo,hi,tuple(x for _,_,x in sorted(options)),
                                        min(options)[2] if options else None,alias,bit,info.priority))
            assigned, overflow = assign_ordered_tracks(channel,req)
            self.channels.append(channel)
            self.requests.extend((channel.id,r) for r in req)
            self.failed_assignments.update(overflow)
            # Bus bits in the same assigned band commit transactionally.
            pending = defaultdict(dict)
            for net,track in assigned.items():
                alias,_ = split.get(net,("",0))
                pending[alias or net][net] = track
            for tracks in pending.values():
                self.try_routes(list(tracks),self._build_ordered,tracks,"ordered_channels")

    def hotspots(self, passes):
        for _ in range(passes):
            before = len(self.events)
            pairs = self._pairs()
            paired = [pair for pair,count in pairs.most_common(3) if count >= 3]
            for pair in paired:
                self.try_routes(pair, lambda n:self.build_tree(n,allow_local=True), phase="paired_hotspot")
            ranking = Counter()
            for (a,b), count in self._pairs().items():
                ranking.update({a:count,b:count})
            for n,_ in sorted(ranking.items(),key=lambda kv:(-kv[1],kv[0])):
                self.try_routes([n],lambda n:self.build_tree(n,allow_local=True),phase="hotspot")
            if len(self.events) == before:
                break

    def _terminal_path(self, net):
        src,sinks = self._points(net)
        if len(sinks) != 1:
            return ()
        target = sinks[0]
        adjacent = defaultdict(set)
        for wire in self.records[net]:
            for p,q in zip(wire["points"],wire["points"][1:]):
                adjacent[p].add(q)
                adjacent[q].add(p)
        pending, parents = deque([src]), {src:None}
        while pending and target not in parents:
            p = pending.popleft()
            for q in sorted(adjacent[p]):
                if q not in parents:
                    pending.append(q)
                    parents[q] = p
        vertices = [target]
        while vertices[-1] != src:
            vertices.append(parents[vertices[-1]])
        vertices.reverse()
        return tuple(vertices)

    def _smooth(self, net):
        old = self._terminal_path(net)
        for i in range(max(0,len(old)-3)):
            j = min(i+5,len(old)-1)
            def rebuild(n):
                prefix, suffix = old[:i+1], old[j:]
                for piece in (prefix,suffix):
                    if len(piece) > 1:
                        self._commit_vertices(n,piece)
                q = self._quick_path(n,old[i],old[j],crossing_first=True)
                if q is None:
                    return False
                self._commit_path(n,q[1])
                return True
            if self.try_routes([net],rebuild,phase="staircase_smoothing"):
                return

    def readable(self):
        self.grammar = True
        for n in sorted(self.nets):
            self.try_routes([n], self.build_tree, phase="geometry_grammar")
            self._smooth(n)
