"""Public import for shared image execution."""
import sys
from .workflows import image_runs as generation

sys.modules[__name__] = generation
