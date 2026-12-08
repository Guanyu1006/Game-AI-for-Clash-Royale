"""Paths relative to the crforge experiment runtime."""
import os
from pathlib import Path

CORPUS_ROOT = Path(os.environ.get("ROYALE_EXPERT_CORPUS", "outputs/royale-expert-corpus-20261208"))
BASE_CORPUS = Path(os.environ.get("ROYALE_BASE_CORPUS", "outputs/royale-base-v2-20261207"))
