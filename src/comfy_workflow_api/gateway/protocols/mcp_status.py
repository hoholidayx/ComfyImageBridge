"""Advertise the same structured status contract over HTTP MCP and stdio."""
from typing import Literal

from pydantic import BaseModel

from ...task_status import Estimate, QueuePosition


class Timing(BaseModel):
    elapsed_seconds: float | None
    queued_seconds: float | None
    running_seconds: float | None


class Progress(BaseModel):
    scope: Literal['phase', 'task']
    unit: str
    current: float
    total: float | None
    observed_at: str


class Estimates(BaseModel):
    phase: Estimate | None
    task: Estimate | None


class Context(BaseModel):
    kind: Literal['image', 'video', 'speech']
    model: str | None = None
    preset: str | None = None
    width: int | None = None
    height: int | None = None
    aspect_ratio: str | None = None
    reference_count: int | None = None
    workflow: str | None = None
    frames: int | None = None
    fps: int | None = None
    generate_audio: bool | None = None
    pose_control_supported: bool | None = None
    pose_control_reason: str | None = None
    profile: str | None = None
    lane: str | None = None


class StatusDetail(BaseModel):
    phase: str
    reason_code: str | None
    observed_at: str | None
    freshness: Literal['fresh', 'stale', 'unknown', 'final']
    timing: Timing
    queue: QueuePosition | None
    progress: Progress | None
    eta: Estimates
    context: Context
    next_action: Literal['poll', 'inspect', 'fetch_result', 'stop']
    poll_after_seconds: int | None


class JobStatus(BaseModel):
    task_id: str
    state: str
    status_detail: StatusDetail
    error_code: str | None = None
    environment_error: dict | None = None


class ImageStatus(JobStatus):
    pose_control_supported: bool | None = None
    pose_control_applied: bool | None = None
    pose_control_reason: str | None = None


class VideoStatus(JobStatus):
    chain_id: str | None = None
    segment_id: str | None = None
    segment_ids: list[str] | None = None
    parent_segment_id: str | None = None
    last_clip: bool | None = None
    sampling_frames: int | None = None
    chain_state: str | None = None
    continuation_expires_at: float | None = None
    workflow: str
    version: str
    created: float
    requested_resolution: str | None = None
    actual_resolution: str | None = None
    render_resolution: str | None = None
    render_adjustment: str | None = None
    generate_audio: bool | None = None
    image_count: int | None = None
    image_sizes: dict[str, str] | None = None
    prepared_pixels: int | None = None
    conditioning_pixels: int | None = None
    frames: int | None = None
    requested_frames: int | None = None
    fps: int | None = None
    duration: float | None = None
    render_pixel_frames: int | None = None
    warnings: list[dict] | None = None
    estimated_seconds: float | None = None
    elapsed_seconds: float | None = None
    slow: bool | None = None
    result: dict | None = None


class SpeechStatus(BaseModel):
    task_id: str
    state: str
    status_detail: StatusDetail
    seed: int
    profile: str
    lane: str
    voice_id_requested: str | None
    voice_id_applied: str | None
    voice_selection_supported: bool
    voice_notice: str | None = None
    created_at: str
    started_at: str | None
    finished_at: str | None
    error_code: str | None = None
