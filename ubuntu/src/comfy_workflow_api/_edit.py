"""Legacy import for the Qwen UNI module."""
import sys
from .workflows.qwen_uni import _edit

sys.modules[__name__] = _edit
