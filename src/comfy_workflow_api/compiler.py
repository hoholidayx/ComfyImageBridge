"""Legacy import for the Qwen UNI module."""
import sys
from .workflows.qwen_uni import compiler

sys.modules[__name__] = compiler
