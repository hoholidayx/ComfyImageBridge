"""Compatibility imports and process entry for the hardware probe."""
import sys

from comfy_workflow_api.operations.hardware.probe import CpuSampler, gpu_probe, read_kernel_events

__all__ = ['CpuSampler', 'gpu_probe', 'read_kernel_events']


if __name__ == '__main__' and len(sys.argv) == 6 and sys.argv[1] == '--gpu-helper':
    from comfy_workflow_api.operations.hardware.probe import _helper_main

    _helper_main()
