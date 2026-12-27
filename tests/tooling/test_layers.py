"""Each layer imports only what it may, here and inside functions.

What it may import is the table in ``smolbench/README.md``.
"""

import ast
from collections.abc import Iterator
from pathlib import Path

from tests._paths import REPO_ROOT

#: Layer -> the layers it may import. "experiments" also stands for
# induction, deduction, notebooks/ and scripts/.
ALLOWED = {
    "common": {"common"},
    "storage": {"storage", "common"},
    "io": {"io", "common", "storage"},
    "hosting": {"hosting", "common", "storage"},
    "serving": {"serving", "common", "hosting"},
    "experiments": {"experiments", "common", "serving", "io"},
}
#: Third-party package -> the folders and files that may import it.
ONLY_IN = {
    "boto3": (
        "smolbench/storage/",
        "smolbench/hosting/",
        "smolbench/serving/bedrock.py",
    ),
    "botocore": (
        "smolbench/storage/",
        "smolbench/hosting/",
        "smolbench/serving/bedrock.py",
    ),
    "matplotlib": ("smolbench/io/",),
}


def _layer(dotted: str) -> str:
    """Layer of ``smolbench.<package>...``, or of a file outside smolbench/."""
    top, _, rest = dotted.partition(".")
    package = rest.partition(".")[0]
    return (
        "experiments"
        if top != "smolbench" or package in ("induction", "deduction")
        else package
    )


def _is_module(dotted: str) -> bool:
    path = REPO_ROOT.joinpath(*dotted.split("."))
    return path.is_dir() or path.with_suffix(".py").is_file()


def _imports(path: Path) -> Iterator[str]:
    """Every module ``path`` imports.

    ``from package import submodule`` names the submodule.
    """
    package = path.relative_to(REPO_ROOT).parts[:-1]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = (
                package[: len(package) - node.level + 1] if node.level else ()
            )
            module = ".".join([*base, *([node.module] if node.module else [])])
            for alias in node.names:
                submodule = f"{module}.{alias.name}"
                yield submodule if _is_module(submodule) else module


def _violations() -> Iterator[tuple[str, str]]:
    for folder in ("smolbench", "notebooks", "scripts"):
        for path in (REPO_ROOT / folder).rglob("*.py"):
            name = path.relative_to(REPO_ROOT).as_posix()
            own = _layer(name.removesuffix(".py").replace("/", "."))
            for module in _imports(path):
                top = module.partition(".")[0]
                if top in ONLY_IN and not name.startswith(ONLY_IN[top]):
                    yield name, top
                elif (
                    module.startswith("smolbench.")
                    and _layer(module) not in ALLOWED[own]
                ):
                    yield name, module


def test_layers_import_only_what_they_may() -> None:
    assert sorted(set(_violations())) == [], "(file, module it may not import)"
