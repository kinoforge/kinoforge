"""Story segment: screenwriter write, stateless edit operations, and per-scene media renders."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from kinoforge.schemas import (
    ClipJobRequest,
    ClipJobResponse,
    ClipJobSubmitted,
    ImageRenderRequest,
    ImageRenderResponse,
    MusicRenderRequest,
    MusicRenderResponse,
    StoryOperationRequest,
    StoryOperationResponse,
    StoryPromptPreviewRequest,
    StoryPromptPreviewResponse,
    StoryWriteRequest,
    StoryWriteResponse,
    VideoRenderRequest,
    VideoRenderResponse,
    VoiceRenderRequest,
    VoiceRenderResponse,
)
from kinoforge.service.executions import executions
from kinoforge.service.operations import Operations
from kinoforge.service.runtimes import MediaRuntime, StoryRuntime

router = APIRouter(tags=["Story"])


@router.post(
    "/v1/segments/story/write",
    summary="Write a story (screenwriter stage)",
    description=(
        "Runs the resolved screenwriter agent over the story context and returns the "
        "StoryPlan (logline, style, characters, per-scene prompt + narration), plus meter "
        "events and logs. Stateless: the caller persists the story on its project record."
    ),
    response_model=StoryWriteResponse,
    responses=Operations.RESPONSES,
)
def write_story(request: StoryWriteRequest):
    def run() -> dict:
        with executions.running(request.job_id) as control:
            return StoryRuntime.from_env().write(request, is_cancelled=control.is_cancelled)

    return Operations.answer(request, run)


@router.post(
    "/v1/segments/story/operate",
    summary="Edit, translate or direct an existing story",
    description=(
        "Runs one stateless Story operation from frozen definitions: rewrite_scene, "
        "rewrite_characters, translate, direct_shots, summarize_episode or suggest_field. "
        "Caller persists returned changes."
    ),
    response_model=StoryOperationResponse,
    responses=Operations.RESPONSES,
)
def operate_story(request: StoryOperationRequest):
    return Operations.answer(request, lambda: StoryRuntime.from_env().operate(request))


@router.post(
    "/v1/segments/story/media/image",
    summary="Render one scene image or character sheet",
    description=(
        "Builds the image prompt from the frozen presets, calls the gateway, and returns the "
        "image bytes plus any learned prompt ceiling. Stateless: the caller stores the bytes, "
        "composes reference sheets, places assets, and bills."
    ),
    response_model=ImageRenderResponse,
    responses=Operations.RESPONSES,
)
def render_image(request: ImageRenderRequest):
    return Operations.answer(request, lambda: MediaRuntime.from_env().render_image(request))


@router.post(
    "/v1/segments/story/media/video",
    summary="Render one scene clip",
    description=(
        "Builds the clip prompt (shot, cast, cinematography) from the frozen presets, calls the "
        "gateway, and returns the clip bytes plus any learned prompt ceiling. Stateless: the "
        "caller runs the director pass, stores the clip, places assets, and bills."
    ),
    response_model=VideoRenderResponse,
)
def render_clip(request: VideoRenderRequest) -> dict:
    return MediaRuntime.from_env().render_clip(request)


@router.post(
    "/v1/segments/story/media/video/jobs",
    summary="Queue one scene clip",
    description=(
        "Builds the clip prompt like the render above, queues it on the gateway and answers at "
        "once with a job id; nothing waits on the GPU. The gateway posts the job to "
        "`callback_url` when it ends; read it with GET .../video/jobs/{job_id}."
    ),
    response_model=ClipJobSubmitted,
)
def submit_clip(request: ClipJobRequest) -> dict:
    return MediaRuntime.from_env().submit_clip(request)


@router.get(
    "/v1/segments/story/media/video/jobs/{job_id}",
    summary="Read a queued scene clip",
    description=(
        "Its state, queue position while queued, the clip bytes once done, or the error with "
        "any smaller prompt ceiling the provider declared."
    ),
    response_model=ClipJobResponse,
)
def read_clip_job(job_id: str, owner: str = "") -> dict:
    return MediaRuntime.from_env().clip_job(owner, job_id)


@router.post(
    "/v1/segments/story/media/video/jobs/{job_id}",
    summary="Read a scene clip from the job the gateway called back with",
    description="As GET .../video/jobs/{job_id}, from the signed job the caller received.",
    response_model=ClipJobResponse,
)
def read_ended_clip_job(job_id: str, job: Dict[str, Any] = Body(...), owner: str = "") -> dict:
    if job.get("id") != job_id:
        raise HTTPException(400, "the job is not the one named")
    return MediaRuntime.from_env().clip_job(owner, job_id, job)


@router.delete(
    "/v1/segments/story/media/video/jobs/{job_id}",
    summary="Cancel a queued scene clip",
    response_model=ClipJobResponse,
)
def cancel_clip_job(job_id: str, owner: str = "") -> dict:
    return MediaRuntime.from_env().cancel_clip_job(owner, job_id)


@router.post(
    "/v1/segments/story/media/music",
    summary="Render the story music bed",
    description=(
        "Derives an instrumental mood from the story and sizes one bed to its scenes, calls the "
        "gateway, and returns the audio bytes. Stateless: the caller stores the track and bills."
    ),
    response_model=MusicRenderResponse,
    responses=Operations.RESPONSES,
)
def render_music(request: MusicRenderRequest):
    return Operations.answer(request, lambda: MediaRuntime.from_env().render_music(request))


@router.post(
    "/v1/segments/story/media/voice",
    summary="Render one narration voiceover",
    description=(
        "Synthesizes one narration line through resolved TTS route. Caller stores audio, "
        "aligns captions, updates project progress, and bills."
    ),
    response_model=VoiceRenderResponse,
    responses=Operations.RESPONSES,
)
def render_voice(request: VoiceRenderRequest):
    return Operations.answer(request, lambda: MediaRuntime.from_env().render_voice(request))


@router.post(
    "/v1/segments/story/media/prompts",
    summary="Preview resolved image and video prompts",
    description="Builds exact provider prompts without running or billing media inference.",
    response_model=StoryPromptPreviewResponse,
)
def preview_story_prompts(request: StoryPromptPreviewRequest) -> dict:
    return MediaRuntime.from_env().preview_prompts(request)
