"""Request limits shared by the still-image gateway and model adapters."""
from typing import Literal, get_args

ImagePreset = Literal['fast', 'quality']
PRESET_NAMES = get_args(ImagePreset)
FAST, QUALITY = PRESET_NAMES

MAX_PROMPT_LENGTH = 8000
MAX_IMAGE_SIDE = 8192
MAX_IMAGE_PIXELS = 32_000_000
SEED_BITS = 64
SEED_LIMIT = 2**SEED_BITS

DEFAULT_OUTPUT_SIDE = 1024
MIN_OUTPUT_SIDE = 64
MAX_OUTPUT_SIDE = 2048
DIMENSION_MULTIPLE = 32

# Qwen's ResolutionSelector uses the labels as part of the input value.
ASPECT_RATIO_LABELS = {
    '1:1': 'Square',
    '2:3': 'Portrait Photo',
    '3:2': 'Photo',
    '3:4': 'Portrait Standard',
    '4:3': 'Standard',
    '9:16': 'Portrait Widescreen',
    '16:9': 'Widescreen',
    '21:9': 'Ultrawide',
}
ASPECT_RATIOS = tuple(ASPECT_RATIO_LABELS)


def valid_output_side(value):
    return type(value) is int and MIN_OUTPUT_SIDE <= value <= MAX_OUTPUT_SIDE and value % DIMENSION_MULTIPLE == 0
