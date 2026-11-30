"""Legacy import for the Qwen UNI module."""
import sys
from .workflows.qwen_uni import snapshots

sys.modules[__name__] = snapshots
