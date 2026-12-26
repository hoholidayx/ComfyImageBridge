"""Shared facilities for versioned video adapters."""

slow_seconds = 180
advisory_seconds = 600

OMNI_MODEL = 'minimax-h3-omni'
DWD_MODEL = 'minimax-h3-dwd'
# Existing native jobs and their recovery receipts use this directory for all adapters.
RUN_DIRECTORY = 'omni-runs'
