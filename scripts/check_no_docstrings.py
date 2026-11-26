import ast
import sys
from pathlib import Path

ROOTS = ["src", "tests"]

bad = []
for base in ROOTS:
    for path in sorted(Path(base).rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module))
                and node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                kind = getattr(node, "name", "<module>")
                bad.append(f"{path}:{node.lineno} {kind}")

if bad:
    print(f"docstrings found ({len(bad)}) — repo convention forbids them, use # comments:")
    for line in bad:
        print(f"  {line}")
    sys.exit(1)
print(f"ok: no docstrings under {', '.join(ROOTS)}")
