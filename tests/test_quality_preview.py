import unittest

from verilog2tc.tc_ir import TCNetlist
from verilog2tc.tc_quality_preview import (
    render_contact_sheet,
    render_game_style,
    render_preview,
    render_role_map,
)
from verilog2tc.tc_route import build_tc_comps


def chain_board():
    graph = TCNetlist("preview_chain")
    a = graph.cc_input(1, "a")
    n = graph.not1(a)
    graph.cc_output(n, 1, "y")
    board = {
        "components": build_tc_comps(
            graph, {0: (0, 0), 1: (10, 0), 2: (20, 0)}
        ),
        "wires": [
            {"start": (3, 0), "end": (9, 0), "points": [(3, 0), (9, 0)],
             "color": 1, "comment": ""},
            {"start": (12, 0), "end": (17, 0), "points": [(12, 0), (17, 0)],
             "color": 1, "comment": ""},
        ],
    }
    return graph, board


class QualityPreviewTests(unittest.TestCase):
    def test_preview_is_vector_scalable_and_preserves_ids(self):
        graph, board = chain_board()
        svg = render_preview(graph, board, title="chain")

        self.assertIn('viewBox="-3 -3 27 7"', svg)
        self.assertIn("max-width:100%", svg)
        self.assertIn('data-node="1"', svg)
        self.assertIn("<title>node 1", svg)
        self.assertIn("<title>net 0", svg)

    def test_contact_sheet_uses_one_common_grid_scale(self):
        graph, board = chain_board()
        svg = render_contact_sheet([
            {"label": "channels", "graph": graph, "board": board},
            {"label": "topology", "graph": graph, "board": board},
        ], title="comparison")

        self.assertEqual(svg.count('data-grid-unit="1"'), 2)
        self.assertEqual(svg.count('viewBox="-3 -3 27 7"'), 2)

    def test_role_map_uses_semantic_role_colors(self):
        graph = TCNetlist("preview_fanout")
        source = graph.cc_input(8, "source")
        for index in range(3):
            graph.cc_output(source, 8, f"y{index}")
        board = {
            "components": build_tc_comps(graph, {
                0: (0, 0), 1: (20, -8), 2: (20, 0), 3: (20, 8),
            }),
            "wires": [
                {"start": (3, 0), "end": (16, 0), "points": [(3, 0), (16, 0)],
                 "color": 1, "comment": ""},
                {"start": (16, -8), "end": (16, 0), "points": [(16, -8), (16, 0)],
                 "color": 1, "comment": ""},
                {"start": (16, 0), "end": (16, 8), "points": [(16, 0), (16, 8)],
                 "color": 1, "comment": ""},
                {"start": (16, -8), "end": (17, -8), "points": [(16, -8), (17, -8)],
                 "color": 1, "comment": ""},
                {"start": (16, 0), "end": (17, 0), "points": [(16, 0), (17, 0)],
                 "color": 1, "comment": ""},
                {"start": (16, 8), "end": (17, 8), "points": [(16, 8), (17, 8)],
                 "color": 1, "comment": ""},
            ],
        }
        svg = render_role_map(graph, board)

        self.assertIn('data-role="shared_operand"', svg)

    def test_game_style_is_explicitly_labelled(self):
        graph, board = chain_board()
        svg = render_game_style(graph, board)

        self.assertIn('data-style="game"', svg)
        self.assertIn('data-kind="not_bit"', svg)


if __name__ == "__main__":
    unittest.main()
