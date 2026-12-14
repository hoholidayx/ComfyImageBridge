"""Legacy import for the Qwen UNI module."""
import sys
from .workflows.qwen_uni import sampling

sys.modules[__name__] = sampling
