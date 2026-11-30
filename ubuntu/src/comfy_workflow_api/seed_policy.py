"""Legacy import for the Qwen UNI module."""
import sys
from .workflows.qwen_uni import seed_policy

sys.modules[__name__] = seed_policy
