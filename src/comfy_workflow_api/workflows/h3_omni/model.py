"""Expose the enabled ordinary H3 Omni workflows under one model alias."""
from ...backend import WorkflowRejected
from ..video import OMNI_MODEL
from .compiler import default_resolution, frame_count

REFERENCE_FIELDS = ('reference_images', 'reference_videos', 'reference_audios')


class OmniModel:
    model = OMNI_MODEL

    def __init__(self, guided, multiref, retake, motion=None):
        self.motion = motion
        self.guided = guided
        self.multiref = multiref if multiref is not None and multiref.enabled else None
        self.retake = retake if retake is not None and retake.profiles else None

    def select(self, payload):
        if 'continuation' in payload:
            if self.motion is None:
                raise WorkflowRejected('input_mode_unavailable', 'Motion Context is not enabled')
            return self.motion.workflow
        if 'mode' in payload or 'target_frames' in payload:
            if self.retake is None:
                raise WorkflowRejected('input_mode_unavailable', 'H3 Omni retake is disabled on this Bridge')
            return self.retake.workflow
        if any(key in payload for key in REFERENCE_FIELDS):
            if self.multiref is None:
                raise WorkflowRejected('input_mode_unavailable', 'H3 Omni independent reference inputs are disabled')
            return self.multiref.workflow
        return self.guided.workflow

    def capabilities(self):
        modes = dict.fromkeys(('first_frame', 'last_frame', 'first_and_last'), self.guided.workflow)
        if self.multiref:
            modes.update(references=self.multiref.workflow, mixed=self.multiref.workflow)
        profile = self.guided.resource_profile
        audio = 'generated' if self.guided.requires_audio({}) else 'generated_when_available'
        result = {'modes': modes, 'frames': frame_count, 'fps': 24, 'steps': 8, 'output_audio': audio,
                  'reference_audio_video': bool(self.multiref and self.multiref.av_references_enabled)}
        result['continuation'] = (self.motion.capabilities() if self.motion else
                                  {'enabled': False, 'reason': 'Motion Context is not configured'})
        if self.retake:
            modes['retake'] = self.retake.workflow
            result['retake_profiles'] = self.retake.profiles
        if profile is not None:
            result.update(profile.capabilities())
            if not self.multiref:
                result.update(max_reference_images=0, max_total_images=2)
        else:
            result.update(default_resolution=default_resolution,
                          presets=sorted('{}x{}'.format(*size) for size in self.guided.image_capacities),
                          output_dimensions=self.guided.output_dimensions)
        return result
