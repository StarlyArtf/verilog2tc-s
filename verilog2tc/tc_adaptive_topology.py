"""Opt-in candidate policy shared by production export and experiments."""

from .tc_congestion import analyze_congestion, congestion_delta, congestion_summary
from .tc_search_budget import timed
from .tc_layout_feedback import FeedbackLevel, run_feedback
from .tc_layout_quality import measure_physical_layout
from .tc_macro_experiment import MacroLevel, _accept, run_macro_layout
from .tc_layout_metrics import evaluate_layout
from .tc_semantic_metrics import measure, semantic_cost
from .tc_strategy import candidate_cost
from .tc_primitives import DECODER_PIN
from .tc_skeleton_experiment import SkeletonLevel, run_skeleton_layout
from .tc_structure import recognize
from .tc_topology import analyze_nets


def strategy_for(graph, config):
    if any(node["kind"] in ("sram", "sram_bank") for node in graph.nodes):
        return "stable", "native_stack_requires_channel_ownership"
    if any(node["kind"] == DECODER_PIN for node in graph.nodes):
        return "stable", "multi_output_existing_backend"
    nets = analyze_nets(graph)
    shared = [net for net in nets.values() if net.role not in {"CLOCK", "RESET", "ENABLE", "CONSTANT"}
              and len({pin.node for pin in net.sinks if graph.nodes[pin.node]["kind"] != "cc_output"}) >= 2]
    if len(graph.nodes) > config.topology.flat_leaf_component_limit:
        if config.effort == "fast":
            return "stable", "large_scope_skipped_by_fast_effort"
        if shared:
            return "local_routing_feedback", "large_scope_shared_real_internal_consumers"
        return "stable", "large_scope_without_shared_skeleton"
    if shared:
        return "shared_skeleton_feedback", "shared_real_internal_consumers"
    recognized = recognize(graph, nets)
    if any(item.kind in {"register_bank", "repeat", "carry_chain"} for item in recognized.structures):
        return "macro_feedback", "verified_rigid_structure"
    if graph.lowering_operations and any(
        len(operation.components) >= 2 for operation in graph.lowering_operations.values()
    ):
        return "macro_feedback", "multi_component_lowering"
    return "stable", "simple_pin_growth_or_existing_structure"


@timed("refinement")
def select_adaptive_board(graph, baseline, config):
    strategy, reason = strategy_for(graph, config)
    board_trial_limit = {"fast": 1, "normal": 2, "thorough": 4}[config.effort]
    astar_factor = {"fast": 2, "normal": 4, "thorough": 8}[config.effort]
    trace = {"strategy": strategy, "reason": reason, "candidate_accepted": False,
             "selected": "stable", "stages": [], "board_trial_limit": board_trial_limit,
             "astar_limit": config.routing.search_budget*astar_factor}
    if strategy == "stable":
        congestion = analyze_congestion(graph, baseline)
        summary = congestion_summary(congestion)
        trace.update(
            status="not_triggered", board_trials=0, astar_expansions=0,
            congestion_before=summary, congestion_after=summary,
            congestion_delta=congestion_delta(congestion, congestion),
        )
        return baseline, trace
    stable_metrics = measure_physical_layout(graph, baseline)
    stable_congestion = analyze_congestion(graph, baseline)
    best, best_metrics = baseline, stable_metrics
    best_congestion = stable_congestion
    nets = analyze_nets(graph)
    recognition = recognize(graph, nets)

    def board_rank(board, congestion=None):
        from .tc_validation import validate_layout
        geometry = validate_layout(graph, board)
        metrics = evaluate_layout(board, graph, geometry, nets)
        semantic = measure(recognition, board, geometry)
        metrics["semantic_score"] = semantic_cost(semantic)
        metrics["congestion"] = congestion or analyze_congestion(graph, board)
        return (semantic["mandatory_invariant_failures"],
                candidate_cost(metrics, config, len(board["components"])), metrics["area"])

    best_rank = board_rank(baseline, stable_congestion)
    remaining = trace["astar_limit"]
    trials_left = board_trial_limit

    def consider(board, record, name):
        nonlocal best, best_metrics, best_congestion, best_rank, remaining, trials_left, stable_congestion
        budget = record["budget"]
        trials_left -= budget["board_trials"]
        remaining -= budget.get("astar_expansions", 0)
        metrics = measure_physical_layout(graph, board)
        demand = record.get("demand", ())
        congestion = analyze_congestion(graph, board, demand=demand)
        reference = best_congestion
        if demand:
            # Use the same physical demand evidence on both sides of the comparison.
            stable_congestion = analyze_congestion(graph, baseline, demand=demand)
            reference = stable_congestion if best is baseline else analyze_congestion(graph, best, demand=demand)
            best_congestion = reference
            best_rank = board_rank(best, reference)
        congestion_report = record.get("congestion") or {
            "before": congestion_summary(reference),
            "after": congestion_summary(congestion),
            "delta": congestion_delta(reference, congestion),
            "selected": congestion_summary(congestion),
        }
        rank = board_rank(board, congestion)
        accepted = (record["selected"] is not None and _accept(stable_metrics, metrics)
                    and rank < best_rank)
        trace["stages"].append({
            "stage": name, "accepted": accepted, "metrics": metrics, "rank": rank, "previous_rank": best_rank,
            "congestion": congestion_report, "trace": record,
        })
        if accepted:
            best, best_metrics = board, metrics
            best_congestion, best_rank = congestion, rank
            trace.update(selected=name, candidate_accepted=True)

    if strategy == "local_routing_feedback":
        board, record = run_feedback(
            graph, baseline, best, config, FeedbackLevel.G, board_rank=board_rank,
            limit=min(trials_left, 1 if config.effort == "normal" else 2),
            expansion_budget=min(remaining, config.routing.search_budget*astar_factor),
        )
        consider(board, record, "local_routing_feedback")
        trace.update(
            status="accepted" if trace["candidate_accepted"] else "stable_retained",
            baseline_metrics=stable_metrics, selected_metrics=best_metrics,
            astar_expansions=trace["astar_limit"]-remaining,
            board_trials=board_trial_limit - trials_left,
            congestion_before=stable_congestion,
            congestion_after=best_congestion,
            congestion_delta=congestion_delta(stable_congestion, best_congestion),
        )
        return best, trace

    macro, record = run_macro_layout(graph, best, config, MacroLevel.C, trial_limit=1, board_rank=board_rank,
                                     expansion_budget=min(remaining, config.routing.search_budget*2))
    consider(macro, record, "physical_macro")
    if strategy == "shared_skeleton_feedback" and remaining > 0 and trials_left > 0:
        board, record = run_skeleton_layout(graph, baseline, best, config, SkeletonLevel.G, board_rank=board_rank,
                                            trial_limit=min(2, trials_left), expansion_budget=min(remaining, config.routing.search_budget*4))
        consider(board, record, "shared_skeleton")
    if remaining > 0 and trials_left > 0:
        board, record = run_feedback(graph, baseline, best, config, FeedbackLevel.G, board_rank=board_rank, limit=1,
                                      expansion_budget=remaining)
        consider(board, record, "routing_feedback")
    trace.update(status="accepted" if trace["candidate_accepted"] else "stable_retained",
                 baseline_metrics=stable_metrics, selected_metrics=best_metrics,
                 astar_expansions=trace["astar_limit"]-remaining,
                 board_trials=board_trial_limit - trials_left,
                 congestion_before=stable_congestion,
                 congestion_after=best_congestion,
                 congestion_delta=congestion_delta(stable_congestion, best_congestion))
    return best, trace
