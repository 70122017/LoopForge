"""The scripted responses are code fixtures; only the isolated runner executes them."""

import ast
from collections import Counter

from packages.benchmark.spreadsheet_examples import EXAMPLES, RULE_A, RULE_B


def test_public_examples_have_fixed_inputs_and_outputs():
    assert len(EXAMPLES) == len({e[0] for e in EXAMPLES.values()}) == 12
    assert Counter(e[2] for e in EXAMPLES.values()) == {RULE_A: 6, RULE_B: 6}
    for task, (family, protected, _, source) in EXAMPLES.items():
        assert family and protected and source == source.strip()
        assert task not in source
        tree = ast.parse(source)
        assert isinstance(tree.body[-1], ast.Expr)
        assert ast.unparse(tree.body[-1]) == "wb.save(OUTPUT_PATH)"
        assert source.count("INPUT_PATH") == source.count("OUTPUT_PATH") == 1
        assert "load_workbook(INPUT_PATH)" in source
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module in {"openpyxl", "openpyxl.styles", "itertools"}
            if isinstance(node, ast.Import):
                assert all(module.name == "re" for module in node.names)
            if isinstance(node, ast.Name):
                assert node.id not in {"open", "eval", "exec", "compile", "__import__"}
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not any(s in node.value.lower() for s in ("golden", "answer", ".xlsx"))
