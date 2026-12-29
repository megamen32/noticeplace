"""The compose image names its modules one by one; a forgotten one stops the start."""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def local_imports(source: str) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            found |= {node.module.split('.')[0]} if node.module else {alias.name for alias in node.names}
    return found


def test_the_image_holds_every_module_the_api_imports():
    package = ROOT / 'notification_center'
    copied = set(re.findall(r'notification_center/(\w+)\.py', (ROOT / 'deploy/container/Dockerfile').read_text()))
    seen, todo = set(), ['http_api']
    while todo:
        module = todo.pop()
        if module not in seen and (package / f'{module}.py').exists():
            seen.add(module)
            todo += local_imports((package / f'{module}.py').read_text())
    assert seen - copied == set()
