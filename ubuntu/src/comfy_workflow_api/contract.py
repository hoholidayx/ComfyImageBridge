"""Legacy import for the Qwen UNI module."""
import sys
from .workflows.qwen_uni import contract

sys.modules[__name__] = contract
