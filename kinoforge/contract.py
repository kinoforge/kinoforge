from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Dict, Mapping, Optional, Protocol, Tuple, runtime_checkable


class AITask(StrEnum):
    """What an inference call is for; the gateway routes each task (Infrelay's AITask). The
    modalities are the general-purpose tasks."""

    TEXT = "text"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    MUSIC = "music"
    TRANSCRIBE = "transcribe"
    VIRAL_CLIP_TRANSCRIBE = "viralClip.transcribe"
    VIRAL_CLIP_FIND = "viralClip.find"
    STORY_WRITE = "story.write"
    STORY_IDEAS = "story.ideas"
    STORY_SUGGEST = "story.suggest"
    STORY_DIRECT = "story.direct"
    STORY_BOARD = "story.board"
    STORY_ELEMENT = "story.element"
    STORY_TRANSLATE = "story.translate"
    STORY_CAST = "story.cast"
    STORY_IMAGE = "story.image"
    STORY_VIDEO = "story.video"
    STORY_VOICE = "story.voice"
    STORY_MUSIC = "story.music"
    STORY_CAPTIONS = "story.captions"


AUTO = "auto"


@dataclass(frozen=True)
class ModelRef:
    """One inference pick: a model (blank is `auto`, the task's route on the gateway) on a
    provider (blank is any that serves it), with fallback picks tried after it and models the
    gateway must not try."""

    provider: str = ""
    model: str = ""
    fallback: Tuple["ModelRef", ...] = ()
    exclude: Tuple["ModelRef", ...] = ()

    @classmethod
    def from_mapping(cls, value: Optional[Mapping[str, Any]]) -> "ModelRef":
        value = value or {}
        fallback = value.get("fallback") or ()
        return cls(
            cls._clean(value.get("provider")),
            cls._clean(value.get("model")),
            tuple(cls.from_mapping(item) for item in fallback if isinstance(item, Mapping)),
        )

    @staticmethod
    def _clean(value: Any) -> str:
        text = str(value or "").strip()
        return "" if text.lower() == AUTO else text

    @property
    def auto(self) -> bool:
        return not self.model

    def with_overrides(self, provider: str = "", model: str = "") -> "ModelRef":
        if not (provider.strip() or model.strip()):
            return self
        return ModelRef(provider.strip() or self.provider, model.strip() or self.model)

    def excluding(self, *refs: "ModelRef") -> "ModelRef":
        """This pick, never asking those models again: an auto pick moves to the route's next
        step."""
        return replace(self, exclude=tuple(dict.fromkeys(self.exclude + refs)))

    def inference(self) -> Dict[str, Any]:
        """The gateway's `inference` field for this pick."""
        out: Dict[str, Any] = {"model": self.model or AUTO, "provider": self.provider or AUTO}
        for name, refs in (("fallback", self.fallback), ("exclude", self.exclude)):
            if refs:
                out[name] = [{"model": r.model or AUTO, "provider": r.provider or AUTO}
                             for r in refs]
        return out

    def __str__(self) -> str:
        return f"{self.provider or AUTO}/{self.model or AUTO}"


@dataclass(frozen=True)
class TaskRoute:
    task: str
    ref: ModelRef = ModelRef()
    reads: Tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "TaskRoute":
        inference = value.get("inference")
        return cls(
            str(value.get("task") or "").strip(),
            ModelRef.from_mapping(inference if isinstance(inference, Mapping) else None),
            tuple(str(read) for read in value.get("reads") or ()),
        )

    @classmethod
    def table(cls, value: Optional[Mapping[str, Any]]) -> Dict[str, "TaskRoute"]:
        routes = {str(key): cls.from_mapping(item) for key, item in (value or {}).items()
                  if isinstance(item, Mapping)}
        return {key: route for key, route in routes.items() if route.task}


@dataclass(frozen=True)
class MediaFile:
    """A file a call reads: a link the inference service fetches itself, when the caller has
    one (cloud storage), else its bytes (a self-hosted run's local files)."""

    data: bytes = b""
    url: str = ""


@dataclass(frozen=True)
class ImageSpec:
    aspect_ratio: str = "9:16"
    seed: Optional[int] = None
    negative: str = ""
    reference: Optional[MediaFile] = None
    enhance: bool = False
    enhance_style: str = ""


class Delivery:
    """The bounds of a caller's word on how a line is said: one short line, no brackets (they
    would open or close a model's own tags)."""

    MOST = 80
    PATTERN = r"^[^<>\[\]{}\n\r]*$"


class SpeechMode(StrEnum):
    """How a named speaker says the spoken line: to the others in the scene, or into the
    camera."""

    IN_SCENE = "in_scene"
    TO_CAMERA = "to_camera"


class CameraStyle(StrEnum):
    """How the camera behaves: as the prompt says, observing from a third-person view, or
    facing the speaker like a presenter."""

    FREE = "free"
    OBSERVED = "observed"
    PRESENTER = "presenter"


class ShotStart(StrEnum):
    """How a planned shot joins the one before: its clip goes on from that clip's last frame,
    or the film cuts to the scene's own picture (another place, time or side)."""

    CONTINUE = "continue"
    CUT = "cut"

    @classmethod
    def of(cls, value: object) -> str:
        """The planner's answer when it is one of these, else blank (the caller's default)."""
        text = str(value or "").strip().lower()
        return text if text in cls._value2member_map_ else ""


@dataclass(frozen=True)
class VideoSpec:
    seconds: float
    resolution: int
    aspect_ratio: str
    image: Optional[MediaFile] = None
    enhance: bool = False
    enhance_style: str = ""
    dialogue: str = ""
    speaker: str = ""
    music: bool = True
    references: Tuple[MediaFile, ...] = ()
    last_frame: Optional[MediaFile] = None
    # A soundtrack a model that takes one makes the clip to.
    audio: Optional[MediaFile] = None
    # Blank keeps the model's own default. A render preset is a name the model's deployment
    # defines (our H3: draft, cartoon, realistic, high).
    speech_mode: str = ""
    camera_style: str = ""
    # How a named speaker says the line, in words ("at a lively, natural pace"); blank: unsaid.
    delivery: str = ""
    preset: str = ""


class JobKind(StrEnum):
    CLIPS = "clips"
    SERIES = "series"
    STORY = "story"
    ANIMATED = "animated"


class MeterAction(StrEnum):
    CLIP_RENDER = "clip_render"
    CLIP_CAPTIONS = "clip_captions"
    CLIP_VARIANT = "clip_variant"
    AGENT_RUN = "agent_run"


@runtime_checkable
class Meter(Protocol):
    def __call__(self, action: MeterAction, qty: float, variant: str = "") -> None: ...


def no_meter(action: MeterAction, qty: float, variant: str = "") -> None:
    return None
