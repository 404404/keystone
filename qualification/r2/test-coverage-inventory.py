"""Compare named test functions in three local source trees without importing them."""

import ast
import sys
from pathlib import Path


def test_names(root: Path) -> set[str]:
    names = set()
    for directory in ("tests", "packages/keystone-perception/tests"):
        for path in (root / directory).rglob("test_*.py"):
            tree = ast.parse(path.read_bytes(), filename=str(path))
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                    names.add(f"{path.relative_to(root)}::{node.name}")
    return names


def main() -> None:
    upstream, r1, r2 = (test_names(Path(arg)) for arg in sys.argv[1:4])
    print("# Test function inventory")
    print()
    print("Counts are static function names, excluding parametrization and runtime collection.")
    for label, names in (("Upstream", upstream), ("R1", r1), ("R2", r2)):
        print(f"- {label}: {len(names)}")
    for label, names in (("Upstream names absent from R2", upstream - r2),
                         ("R1 names absent from R2", r1 - r2),
                         ("R2 names absent from both", r2 - upstream - r1)):
        print(f"\n## {label} ({len(names)})\n")
        for name in sorted(names):
            print(f"- `{name}`")


if __name__ == "__main__":
    main()
