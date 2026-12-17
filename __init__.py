"""Unified package: use the same event collector as the backend-only install."""
from pathlib import Path
import runpy

register = runpy.run_path(str(Path(__file__).resolve().parent/'backend'/'__init__.py'))['register']
