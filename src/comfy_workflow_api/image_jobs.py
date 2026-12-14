"""Compatibility imports for the durable image queue."""
from .workflows.image_jobs.request import (
    MAX_IMAGES, MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE, MAX_IMAGE_TOTAL_BYTES, ImageJobError,
)
from .workflows.image_jobs.service import ImageJobs

__all__ = [
    'MAX_IMAGES', 'MAX_IMAGE_BYTES', 'MAX_IMAGE_PIXELS', 'MAX_IMAGE_SIDE', 'MAX_IMAGE_TOTAL_BYTES',
    'ImageJobError', 'ImageJobs',
]
