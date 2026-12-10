"""ComfyUI node for scoped Qwen Image 2.1 edit acceleration on Windows/gfx1100."""
from dataclasses import replace
import logging
import os

import torch
from comfy import model_management
from comfy_api.latest import ComfyExtension
from comfy_extras.nodes_qwen import TextEncodeQwenImage21

NODE_ID = "ComfyBridgeTextEncodeQwenImage21MIOpen"
LOG = logging.getLogger(__name__)


def _supported():
    if os.name != "nt" or not torch.version.hip or os.environ.get("MIOPEN_FIND_MODE") != "2":
        return False
    device = model_management.get_torch_device()
    if device.type != "cuda":  # PyTorch uses the CUDA device type for HIP.
        return False
    arch = getattr(torch.cuda.get_device_properties(device), "gcnArchName", "")
    return arch.split(":", 1)[0] == "gfx1100"


class _ScopedClip:
    """Proxy only this invocation; never replace a method on the shared CLIP."""
    def __init__(self, clip):
        self._clip = clip

    def __getattr__(self, name):
        return getattr(self._clip, name)

    def encode_from_tokens_scheduled(self, *args, **kwargs):
        # ComfyUI's standard prompt worker executes one graph at a time.
        # This is process-wide; don't run concurrent graph executors.
        backend = torch.backends.cudnn
        previous = backend.enabled
        try:
            backend.enabled = True
            return self._clip.encode_from_tokens_scheduled(*args, **kwargs)
        finally:
            backend.enabled = previous


class BridgeQwenEditMIOpen(TextEncodeQwenImage21):
    @classmethod
    def define_schema(cls):
        return replace(TextEncodeQwenImage21.define_schema(), node_id=NODE_ID,
                       display_name="Qwen Image 2.1 Edit Encode (Scoped MIOpen)")

    @classmethod
    def execute(cls, clip, prompt, negative_prompt, vae=None, resolution=1024, images=None):
        if images and _supported() and not torch.backends.cudnn.enabled:
            clip = _ScopedClip(clip)
        elif images:
            LOG.warning("Scoped Qwen Edit MIOpen inactive; check Windows/gfx1100, FIND_MODE=2 and global MIOpen OFF")
        return super().execute(clip, prompt, negative_prompt, vae=vae, resolution=resolution, images=images)


class _Extension(ComfyExtension):
    async def get_node_list(self):
        return [BridgeQwenEditMIOpen]


async def comfy_entrypoint():
    return _Extension()
