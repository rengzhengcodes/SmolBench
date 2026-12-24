"""Figure output shared by ``notebooks/deduction/analysis/`` and ``notebooks/ablations/plot_entropy.py``.

matplotlib is imported inside each function, so importing this module does not need it.
"""

from pathlib import Path


def use_agg() -> None:
    """Select matplotlib's file-only Agg backend."""
    import matplotlib  # pylint: disable=import-outside-toplevel

    matplotlib.use("Agg")


def save_fig(fig, out: Path, stem: str, dpi: int | None = None, **options) -> list[Path]:
    """Save ``<out>/<stem>.pdf`` and ``.png`` and close ``fig``.

    Args:
        dpi: Resolution applied to the PNG output only.
    """
    import matplotlib.pyplot as plt  # pylint: disable=import-outside-toplevel

    pdf, png = out / f"{stem}.pdf", out / f"{stem}.png"
    fig.savefig(pdf, **options)
    fig.savefig(png, dpi=dpi, **options)
    plt.close(fig)
    return [pdf, png]
