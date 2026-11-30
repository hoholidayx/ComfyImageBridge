"""Legacy import for the Qwen UNI module."""
import sys
from .workflows.qwen_uni import generation

sys.modules[__name__] = generation
