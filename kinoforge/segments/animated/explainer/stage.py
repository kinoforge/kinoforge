import json
from collections.abc import Mapping

from kinoforge.contract import ModelRef
from kinoforge.definitions.models import DefinitionError
from kinoforge.segments.animated.check import BoardCheck, KitAsk, KitRefused
from kinoforge.segments.animated.prompts import FilmLanguage
from kinoforge.segments.common.ports import TextPorts
from kinoforge.segments.common.text import clean_text

PROMPT_KEY = "animated_stage"


class StageWriter:
    TEMPERATURE = 0.4
    FILES = "files"
    NAME = "stage"

    def __init__(self, ports: TextPorts, kit: Mapping) -> None:
        stage = kit.get("stage") or {}
        schema = stage.get("schema") or {}
        files = (schema.get("properties") or {}).get(self.FILES) or {}
        self.ports = ports
        self.format = str(stage.get("format") or "")
        self.check = BoardCheck(schema, self.NAME) if self.format else None
        self.most_files = int(files.get("maxItems") or 0)

    def write(
        self, rec: dict, route: ModelRef | None, max_tokens: int, tries: int = BoardCheck.TRIES
    ) -> dict:
        try:
            stage = self.stage(rec, route, max_tokens, tries)
        except KitRefused as error:
            return BoardCheck.failed(str(error), error.answer)
        if stage is None:
            return {"ok": False, "error": "the explainer kit or the stage prompt is missing"}
        return {"ok": True, "stage": stage}

    def stage(
        self, rec: dict, route: ModelRef | None, max_tokens: int, tries: int = BoardCheck.TRIES
    ) -> dict | None:
        if self.check is None:
            return None
        given = self.given(rec)
        story = rec.get("story") or {}
        kept = story.get("stage")
        if isinstance(kept, dict) and not self.check.problems(self.own(kept, given)):
            return self.joined(kept, given)
        try:
            system = self.ports.prompt(
                PROMPT_KEY,
                stage_format=self.format,
                language_rule=FilmLanguage.rule(self.ports, rec, "node labels"),
            )
        except DefinitionError:
            return None
        written = KitAsk(self.ports, self.check, self.TEMPERATURE).ask(
            system, self._brief(rec, given), route, max_tokens, tries
        )
        return self.joined(self.own(written, given), given)

    @classmethod
    def given(cls, rec: dict) -> list[dict]:
        files = (rec.get("input") or {}).get(cls.FILES)
        if not isinstance(files, list):
            return []
        return [
            {key: item[key] for key in ("id", "name", "lang", "lines") if key in item}
            for item in files
            if isinstance(item, Mapping) and item.get("id") and isinstance(item.get("lines"), list)
        ]

    @classmethod
    def own(cls, stage: dict, given: list[dict]) -> dict:
        if not given:
            return stage
        ids = {item["id"] for item in given}
        files = [
            item
            for item in stage.get(cls.FILES) or []
            if not (isinstance(item, Mapping) and item.get("id") in ids)
        ]
        out = {key: value for key, value in stage.items() if key != cls.FILES}
        return {**out, cls.FILES: files} if files else out

    def joined(self, stage: dict, given: list[dict]) -> dict:
        if not given:
            return stage
        room = max(0, self.most_files - len(given))
        own = list(self.own(stage, given).get(self.FILES) or [])[:room]
        return {**stage, self.FILES: [*given, *own]}

    @staticmethod
    def _brief(rec: dict, given: list[dict]) -> str:
        story = rec.get("story") or {}
        scenes = story.get("scenes") or []
        directions = [clean_text(scene.get("prompt")) for scene in scenes]
        return json.dumps(
            {
                "topic": clean_text(story.get("logline")) or clean_text(story.get("title")),
                "brief": clean_text((rec.get("input") or {}).get("description")),
                "narration": [clean_text(scene.get("narration")) for scene in scenes],
                **({"visual_directions": directions} if any(directions) else {}),
                "given_files": given,
            },
            ensure_ascii=False,
        )
