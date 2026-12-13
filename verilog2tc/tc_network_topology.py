"""Layout-oriented signal topology profiles derived from a pin-aware netlist."""

from collections import defaultdict
from dataclasses import dataclass

from .tc_layout_config import TopologyOptions
from .tc_structure import CONTROL, Recognition
from .tc_topology import Net, bus_groups


@dataclass(frozen=True)
class NetworkProfile:
    net: Net
    sink_nodes: frozenset[int]
    region_ids: frozenset[str]
    locality: float
    repeated: bool
    repeated_group: str | None
    shared_group: str | None
    skeleton: bool
    rank: float

    @property
    def net_id(self) -> int:
        return self.net.id

    @property
    def fanout(self) -> int:
        return len(self.net.sinks)

    @property
    def width(self) -> int:
        return self.net.width

    @property
    def region_crossings(self) -> int:
        return len(self.region_ids)

    def to_dict(self) -> dict:
        return {
            "net": self.net_id,
            "width": self.width,
            "role": self.net.role,
            "feedback": self.net.feedback,
            "fanout": self.fanout,
            "sink_nodes": sorted(self.sink_nodes),
            "regions": sorted(self.region_ids),
            "locality": self.locality,
            "repeated": self.repeated,
            "repeated_group": self.repeated_group,
            "shared_group": self.shared_group,
            "skeleton": self.skeleton,
            "rank": self.rank,
        }


@dataclass(frozen=True)
class NetworkTopology:
    profiles: dict[int, NetworkProfile]
    groups: tuple[tuple[int, ...], ...]
    skeletons: frozenset[int]
    region_of: dict[int, str]

    def profile(self, net_id: int) -> NetworkProfile:
        return self.profiles[net_id]

    def shared_group(self, net_id: int) -> str | None:
        profile = self.profiles.get(net_id)
        return None if profile is None else profile.shared_group


def _node_regions(recognition: Recognition) -> dict[int, str]:
    """Assign each leaf to its smallest selected architectural region."""
    selected = set()

    def collect(item):
        selected.add(item.id)
        for child in item.children:
            collect(child)

    collect(recognition.root)
    candidates = [
        item for item in recognition.structures
        if item.id in selected
        and item.kind in {
            "carry_chain", "register_bank", "mux_tree", "repeat",
            "feedback", "functional_region", "control_datapath",
        }
        and len(item.nodes) > 1
    ]
    candidates.sort(key=lambda item: (len(item.nodes), item.kind, item.id))
    result = {}
    for item in candidates:
        for node in item.nodes:
            result.setdefault(node, f"{item.kind}:{item.id}")
    return result


def analyze_network_topology(
    graph, nets: dict[int, Net], recognition: Recognition,
    options: TopologyOptions | None = None,
) -> NetworkTopology:
    """Profile shared consumers and select only organizing nets as skeletons."""
    options = options or TopologyOptions()
    region_of = _node_regions(recognition)
    bus_membership = {}
    for name, bits in bus_groups(nets).items():
        for _, net_id in bits:
            bus_membership.setdefault(net_id, name)

    signatures = {}
    for net_id, net in nets.items():
        if len(net.sinks) < 2:
            continue
        signatures[net_id] = (frozenset(pin.node for pin in net.sinks), net.width)

    parent = {net_id: net_id for net_id in signatures}

    def root(net_id):
        while parent[net_id] != net_id:
            parent[net_id] = parent[parent[net_id]]
            net_id = parent[net_id]
        return net_id

    def union(left, right):
        left, right = root(left), root(right)
        if left != right:
            parent[max(left, right)] = min(left, right)

    by_consumer = defaultdict(list)
    for net_id, (consumers, _) in signatures.items():
        for node in consumers:
            by_consumer[node].append(net_id)
    for members in by_consumer.values():
        members.sort()
        for index, left in enumerate(members):
            for right in members[index + 1:]:
                left_set, left_width = signatures[left]
                right_set, right_width = signatures[right]
                if left_width != right_width:
                    continue
                intersection = len(left_set & right_set)
                union_size = len(left_set | right_set)
                if (intersection / max(1, union_size)
                        >= options.consumer_similarity_threshold):
                    union(left, right)
    component_members = defaultdict(list)
    for net_id in signatures:
        component_members[root(net_id)].append(net_id)
    grouped = [tuple(sorted(members)) for members in component_members.values()
               if len(members) > 1]
    grouped.sort()
    shared = {
        net_id: "shared:" + "-".join(map(str, members))
        for members in grouped for net_id in members
    }
    groups = tuple(grouped)

    profiles = {}
    for net_id, net in nets.items():
        sink_nodes = frozenset(pin.node for pin in net.sinks)
        region_ids = frozenset(
            [region_of.get(net.id, "local")]
            + [region_of.get(node, "local") for node in sink_nodes]
        )
        shared_group = shared.get(net_id)
        repeated_group = bus_membership.get(net_id) or shared_group
        repeated = repeated_group is not None
        organizing_role = net.role in CONTROL or net.role in {"CLOCK", "RESET", "ENABLE"}
        adaptive_skeleton = bool(
            net.sinks
            and (
                net.feedback
                or organizing_role
                or net.high_fanout
                or len(net.sinks) >= 6
                or (len(region_ids) >= 2 and len(net.sinks) >= 2)
                or (shared_group is not None and len(net.sinks) >= 2)
            )
        )
        if options.skeleton_strategy == "component_driven":
            skeleton = False
        elif options.skeleton_strategy == "backbone_driven":
            skeleton = bool(
                net.sinks
                and len(region_ids) >= 2
                and (shared_group is not None or net.feedback)
            )
        else:
            skeleton = adaptive_skeleton
        rank = (
            len(net.sinks) * 1.5
            + min(net.width, 64) * 0.25
            + (4 if len(region_ids) >= 2 else 0)
            + (6 if net.feedback else 0)
            + (4 if organizing_role else 0)
            + (3 if shared_group is not None else 0)
            + (2 if bus_membership.get(net_id) else 0)
        )
        profiles[net_id] = NetworkProfile(
            net=net,
            sink_nodes=sink_nodes,
            region_ids=region_ids,
            locality=1.0 / max(1, len(region_ids)),
            repeated=repeated,
            repeated_group=repeated_group,
            shared_group=shared_group,
            skeleton=skeleton,
            rank=float(rank),
        )

    skeletons = frozenset(
        net_id for net_id, profile in profiles.items() if profile.skeleton
    )
    return NetworkTopology(profiles, groups, skeletons, region_of)
