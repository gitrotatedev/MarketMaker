"""Filesystem locations shared by the Apex modules (all relative to the repository root)."""
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"   # scanner CSVs and analysis output (git-ignored)
LOG_DIR = PROJECT_ROOT / "logs"    # run logs (git-ignored)
