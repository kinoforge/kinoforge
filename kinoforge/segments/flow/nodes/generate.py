from __future__ import annotations

from enum import IntEnum, StrEnum
from math import ceil
from typing import Any, Dict

from pydantic import Field

from kinoforge.contract import AITask, CameraStyle, Delivery, ImageSpec, SpeechMode, VideoSpec
from kinoforge.definitions import DefinitionBundle
from kinoforge.segments.flow.nodes.base import (
    FlowError,
    HostNeed,
    MediaKinds,
    Modality,
    ModelChoice,
    NodeConfig,
    NodeContext,
    NodeGroup,
    NodeSpec,
    language_field,
    model_field,
    style_field,
)
from kinoforge.segments.flow.ports import Port, PortType
from kinoforge.segments.story.media.prompt_text import LabeledPrompt
from kinoforge.service.runtimes.presets import BundleImagePresets


class Aspect(StrEnum):
    PORTRAIT = "9:16"
    LANDSCAPE = "16:9"
    SQUARE = "1:1"


class Resolution(IntEnum):
    SD = 480
    HD = 720
    FULL_HD = 1080


PROMPT = Port("prompt", "Prompt", PortType.TEXT, required=True)
MAX_REFERENCES = 5
ENGINE_VERSION = "0.1.0"


class FlowStyle:
    """A node's art style: an image preset the caller sent, laid over its prompt the way
    the story engine does."""

    @staticmethod
    def _presets(ctx: NodeContext, key: str) -> BundleImagePresets:
        bundle = ctx.host.get(HostNeed.PRESETS.value)
        if not isinstance(bundle, dict):
            raise FlowError("the art style is not set up")
        return BundleImagePresets(
            DefinitionBundle.from_mapping(bundle, engine_version=ENGINE_VERSION),
            scene_key=key, portrait_key=key, negative_key=key,
        )

    @classmethod
    def image(cls, ctx: NodeContext, prompt: str, key: str) -> str:
        return cls._presets(ctx, key).image_scene(prompt, "", key=key) if key else prompt

    @classmethod
    def video(cls, ctx: NodeContext, prompt: str, key: str) -> str:
        if not key:
            return prompt
        presets = cls._presets(ctx, key)
        return LabeledPrompt([
            ("", prompt),
            ("Cinematography", presets.image_motion(prompt, "", key=key)),
            ("Style", presets.image_scene("", "", key=key)),
        ]).join()


class TextGenConfig(NodeConfig):
    system: str = Field(
        default="", max_length=4000, title="Instructions", json_schema_extra={"widget": "textarea"}
    )
    temperature: float = Field(default=0.7, ge=0, le=2, title="Temperature")
    max_tokens: int = Field(default=1000, ge=16, le=8000, title="Max tokens")
    model: ModelChoice = model_field(Modality.TEXT)


class TextGen(NodeSpec):
    type = "generate.text"
    group = NodeGroup.GENERATE
    label = "Write text"
    description = "A language model answers the prompt."
    inputs = (PROMPT,)
    outputs = (Port("text", "Text", PortType.TEXT),)
    config = TextGenConfig
    modality = Modality.TEXT

    def run(self, ctx: NodeContext, inputs: Dict[str, Any], config: Any) -> Dict[str, Any]:
        text, _ = ctx.infrelay.complete(
            AITask.TEXT, config.model.ref(), inputs["prompt"], system=config.system,
            max_tokens=config.max_tokens, temperature=config.temperature,
        )
        return {"text": text.strip()}


class ModelHint(StrEnum):
    """What only some models take; the rest leave it out."""

    REFERENCE = "Only models that take reference images use it."
    LAST_FRAME = "Only models that take an end frame use it."
    SOUND = "Only models that make their own sound use it."
    AUDIO = "Only models that take audio use it; the clip is made to it."


class ImageGenConfig(NodeConfig):
    style: str = style_field()
    aspect_ratio: Aspect = Field(default=Aspect.PORTRAIT, title="Aspect")
    negative: str = Field(default="", max_length=2000, title="Avoid")
    seed: int = Field(default=0, ge=0, le=2**31 - 1, title="Seed (0 is random)")
    model: ModelChoice = model_field(Modality.IMAGE)


class ImageGen(NodeSpec):
    type = "generate.image"
    group = NodeGroup.GENERATE
    label = "Image"
    description = "Paints the prompt, optionally from a reference image."
    inputs = (PROMPT, Port("reference", "Reference", PortType.IMAGE, hint=ModelHint.REFERENCE))
    outputs = (Port("image", "Image", PortType.IMAGE),)
    config = ImageGenConfig
    modality = Modality.IMAGE
    needs = (HostNeed.PRESETS,)

    def run(self, ctx: NodeContext, inputs: Dict[str, Any], config: Any) -> Dict[str, Any]:
        spec = ImageSpec(
            aspect_ratio=config.aspect_ratio.value,
            seed=config.seed or None,
            negative=config.negative,
            reference=ctx.file(inputs.get("reference")),
        )
        prompt = FlowStyle.image(ctx, inputs["prompt"], config.style)
        data = ctx.infrelay.image(AITask.IMAGE, config.model.ref(), prompt, spec)
        return {"image": ctx.write("image", data, MediaKinds.image_suffix(data))}


class SpokenLength:
    """A clip as long as its spoken line: the words at the pace, plus the pad, within Seconds'
    own bounds."""

    MOST_PACE = 6
    MOST_PAD = 5
    LEAST, MOST = 1, 20

    @classmethod
    def seconds(cls, line: str, config: Any) -> int:
        words = len(line.split())
        if not words or config.speaking_pace <= 0:
            return config.seconds
        asked = ceil(words / config.speaking_pace + config.speaking_pad)
        return max(cls.LEAST, min(cls.MOST, asked))


class VideoGenConfig(NodeConfig):
    retired = ("resolution",)

    style: str = style_field()
    seconds: int = Field(
        default=5, ge=SpokenLength.LEAST, le=SpokenLength.MOST, title="Seconds",
        description="The length asked for; a model makes the nearest length it supports.",
    )
    aspect_ratio: Aspect = Field(default=Aspect.PORTRAIT, title="Aspect")
    music: bool = Field(default=False, title="Model's own music", description=ModelHint.SOUND)
    speaker: str = Field(
        default="", max_length=60, title="Spoken by",
        description="Who says the spoken line: blank for a narrator off camera, a name for that "
        "person on camera.",
    )
    speech_mode: SpeechMode = Field(
        default=SpeechMode.IN_SCENE, title="Line said",
        description="To the others in the scene, or into the camera.",
    )
    camera_style: CameraStyle = Field(
        default=CameraStyle.FREE, title="Camera",
        description="As the prompt says, observing from aside, or facing the speaker.",
    )
    delivery: str = Field(
        default="", max_length=Delivery.MOST, pattern=Delivery.PATTERN, title="How it is said",
        description="In words, e.g. at a lively, natural pace. Blank says nothing of it.",
    )
    speaking_pace: float = Field(
        default=0, ge=0, le=SpokenLength.MOST_PACE, title="Speaking pace",
        description="Words per second the spoken line is said at; the clip is then as long as "
        "the line. 0 keeps Seconds.",
    )
    speaking_pad: float = Field(
        default=0, ge=0, le=SpokenLength.MOST_PAD, title="Speaking pad",
        description="Seconds added after the line when Speaking pace sets the length.",
    )
    model: ModelChoice = model_field(Modality.VIDEO)


class VideoGen(NodeSpec):
    type = "generate.video"
    group = NodeGroup.GENERATE
    label = "Video"
    description = (
        "A clip from the prompt, optionally starting or ending on an image. References (up to "
        f"{MAX_REFERENCES}) keep people and places the same; the model uses as many as it takes."
    )
    inputs = (
        PROMPT,
        Port("first_frame", "First frame", PortType.IMAGE),
        Port("last_frame", "Last frame", PortType.IMAGE, hint=ModelHint.LAST_FRAME),
        Port("dialogue", "Spoken line", PortType.TEXT, hint=ModelHint.SOUND),
        Port("audio", "Audio", PortType.AUDIO, hint=ModelHint.AUDIO),
        Port(
            "references", "References", PortType.IMAGE, many=True, most=MAX_REFERENCES,
            hint=ModelHint.REFERENCE,
        ),
    )
    outputs = (Port("video", "Video", PortType.VIDEO),)
    apart = ("dialogue", "audio")
    config = VideoGenConfig
    modality = Modality.VIDEO
    needs = (HostNeed.PRESETS,)
    # Clips are made small; an upscale comes after.
    resolution = Resolution.SD

    def run(self, ctx: NodeContext, inputs: Dict[str, Any], config: Any) -> Dict[str, Any]:
        dialogue = str(inputs.get("dialogue") or "")
        spec = VideoSpec(
            seconds=SpokenLength.seconds(dialogue, config),
            resolution=int(self.resolution),
            aspect_ratio=config.aspect_ratio.value,
            image=ctx.file(inputs.get("first_frame")),
            last_frame=ctx.file(inputs.get("last_frame")),
            references=tuple(
                file for media in inputs.get("references") or [] if (file := ctx.file(media))
            ),
            dialogue=dialogue,
            speaker=config.speaker.strip(),
            music=config.music,
            audio=ctx.file(inputs.get("audio")),
            speech_mode=config.speech_mode.value,
            camera_style=config.camera_style.value,
            delivery=" ".join(config.delivery.split()),
        )
        prompt = FlowStyle.video(ctx, inputs["prompt"], config.style)
        data = ctx.infrelay.video(AITask.VIDEO, config.model.ref(), prompt, spec)
        return {"video": ctx.write("video", data, ".mp4")}


class VoiceConfig(NodeConfig):
    # The model is the voice: a voice model's list is its voices.
    retired = ("voice",)

    language: str = language_field()
    model: ModelChoice = model_field(Modality.AUDIO)


class VoiceGen(NodeSpec):
    type = "generate.voice"
    group = NodeGroup.GENERATE
    label = "Voice"
    description = "Speaks the text."
    inputs = (Port("text", "Text", PortType.TEXT, required=True),)
    outputs = (Port("audio", "Audio", PortType.AUDIO),)
    config = VoiceConfig
    modality = Modality.AUDIO

    def run(self, ctx: NodeContext, inputs: Dict[str, Any], config: Any) -> Dict[str, Any]:
        data = ctx.infrelay.speech(
            AITask.AUDIO, config.model.ref(), inputs["text"], language=config.language,
        )
        return {"audio": ctx.write("audio", data, MediaKinds.audio_suffix(data))}


class MusicConfig(NodeConfig):
    seconds: int = Field(default=30, ge=5, le=240, title="Seconds")
    model: ModelChoice = model_field(Modality.MUSIC)


class MusicGen(NodeSpec):
    type = "generate.music"
    group = NodeGroup.GENERATE
    label = "Music"
    description = "An instrumental track from the prompt."
    inputs = (PROMPT,)
    outputs = (Port("audio", "Music", PortType.AUDIO),)
    config = MusicConfig
    modality = Modality.MUSIC

    def run(self, ctx: NodeContext, inputs: Dict[str, Any], config: Any) -> Dict[str, Any]:
        data = ctx.infrelay.music(
            AITask.MUSIC, config.model.ref(), inputs["prompt"], seconds=config.seconds
        )
        return {"audio": ctx.write("audio", data, MediaKinds.audio_suffix(data))}
