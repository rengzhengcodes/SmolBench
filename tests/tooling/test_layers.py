"""Each layer imports only what it may, here and inside functions.

What it may import is the table in ``smolbench/README.md``.
"""

import grimp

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
AWS = ("smolbench.storage.", "smolbench.hosting.", "smolbench.serving.bedrock.")
#: Third-party package -> the packages and modules that may import it.
ONLY_IN = {"boto3": AWS, "botocore": AWS, "matplotlib": ("smolbench.io.",)}
ROOTS = ("smolbench", "notebooks", "scripts")


def _layer(module: str) -> str:
    """Layer of ``smolbench.<package>...``, or of a file outside smolbench/."""
    top, package, *_ = f"{module}.".split(".")
    return (
        "experiments"
        if top != "smolbench" or package in ("induction", "deduction")
        else package
    )


def _is_allowed(importer: str, imported: str) -> bool:
    if imported in ONLY_IN:
        return f"{importer}.".startswith(ONLY_IN[imported])
    if not imported.startswith("smolbench."):
        return True
    return _layer(imported) in ALLOWED[_layer(importer)]


def test_layers_import_only_what_they_may() -> None:
    graph = grimp.build_graph(
        *ROOTS, include_external_packages=True, cache_dir=None
    )
    # grimp skips a file whose path is not a dotted module name.
    files = (p for root in ROOTS for p in (REPO_ROOT / root).rglob("*.py"))
    modules = {
        ".".join(p.relative_to(REPO_ROOT).with_suffix("").parts) for p in files
    }
    assert {m.removesuffix(".__init__") for m in modules} <= graph.modules
    links = {
        (link["importer"], link["imported"])
        for link in graph.find_matching_direct_imports("** -> **")
    }
    assert [link for link in sorted(links) if not _is_allowed(*link)] == []
