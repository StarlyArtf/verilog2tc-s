import json
import tempfile
import unittest
from pathlib import Path

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_layout_quality_report import (
    build_quality_issues,
    write_quality_report,
)
from verilog2tc.tc_route import build_tc_comps
from verilog2tc.tc_structure import recognize


def detour_fixture():
    graph = TCNetlist("quality_issues")
    a = graph.cc_input(1, "a")
    n = graph.not1(a)
    graph.cc_output(n, 1, "y")
    board = {
        "components": build_tc_comps(
            graph, {0: (0, 0), 1: (10, 0), 2: (20, 0)}
        ),
        "wires": [
            {"start": (3, 0), "end": (9, 0),
             "points": [(3, 0), (3, 2), (9, 2), (9, 0)],
             "color": 1, "comment": ""},
            {"start": (12, 0), "end": (17, 0),
             "points": [(12, 0), (17, 0)], "color": 1, "comment": ""},
        ],
    }
    return graph, board


class LayoutQualityReportTests(unittest.TestCase):
    def test_issue_ranking_finds_local_failures(self):
        graph, board = detour_fixture()
        recognition = recognize(graph)
        report = {"variants": {"topology": {
            "requested_layout": "topology",
            "topology_completion": "independent",
            "metrics": {},
            "skeleton_status": {
                "overall_status": "repaired_retained",
                "nets": {"0": {"branch_access_lengths": [8]}},
            },
            "_board": board,
            "_debug": {"recognition": recognition},
        }}}
        spacing = {"invalid_empty": ((30, 0, 38, 4),)}
        issues = build_quality_issues(graph, report, spacing_observations=spacing)
        kinds = {issue["kind"] for issue in issues}

        self.assertIn("longest_point_to_point", kinds)
        self.assertIn("highest_detour", kinds)
        self.assertIn("farthest_auxiliary", kinds)
        self.assertIn("longest_skeleton_access", kinds)
        self.assertIn("invalid_empty", kinds)

    def test_report_writer_creates_report_html_and_vector_artifacts(self):
        graph, board = detour_fixture()
        recognition = recognize(graph)
        base = {
            "requested_layout": "topology",
            "topology_completion": "independent",
            "validation_status": {
                "drc": "pass", "lvs": "pass", "readback": "pass",
                "finite_cycle_simulation": "not_run",
            },
            "postprocessing_history": [],
            "stage_seconds": .1,
            "cumulative_seconds": .1,
            "_board": board,
            "_debug": {"recognition": recognition, "topology": {"spacing": {"decisions": []}}},
        }
        report = {
            "variants": {
                "semantic": {**base, "requested_layout": "semantic"},
                "topology": base,
                "topology_local": {**base, "requested_layout": "topology_local"},
                "topology_2d": {**base, "requested_layout": "topology_2d"},
            },
            "summary": {"variant_order": [
                "semantic", "topology", "topology_local", "topology_2d",
            ]},
            "issues": [],
        }
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "quality"
            write_quality_report(directory, graph, report)
            names = {path.relative_to(directory).as_posix()
                     for path in directory.rglob("*") if path.is_file()}
            payload = json.loads(
                (directory / "report.json").read_text(encoding="utf-8")
            )

        self.assertIn("index.html", names)
        self.assertIn("comparison.svg", names)
        self.assertIn("variants/topology/preview.svg", names)
        self.assertIn("variants/topology/spacing_map.svg", names)
        self.assertIn("variants/topology/circuit.data", names)
        self.assertIn("finite_cycle_simulation", payload["variants"]["topology"]["validation_status"])
        self.assertNotIn("_board", payload["variants"]["topology"])


if __name__ == "__main__":
    unittest.main()
