"""Resolve the pinned tau-bench data directory before any ``tau2`` import.

``tau2.utils.utils`` freezes ``DATA_DIR`` at first import, so this module must be imported
before anything from ``tau2``.
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_TAU2_DATA = Path(__file__).resolve().parents[3] / ".third_party" / "tau2-bench" / "data"
os.environ.setdefault("TAU2_DATA_DIR", str(DEFAULT_TAU2_DATA))


def assert_tau2_data_dir() -> Path:
    """Fail clearly when tau2 resolved a data directory that does not exist."""
    from tau2.utils.utils import DATA_DIR

    data_dir = Path(DATA_DIR)
    if not (data_dir / "tau2" / "domains" / "retail").is_dir():
        raise RuntimeError(
            f"tau-bench Retail data not found under {data_dir}. Run `make benchmark-setup` "
            "or set TAU2_DATA_DIR before importing tau2."
        )
    return data_dir
