from __future__ import annotations

import base64
import time
from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urljoin

import httpx

from kinoforge.contract import AITask, ImageSpec, MediaFile, ModelRef, TaskRoute, VideoSpec
from kinoforge.inference.charges import InferenceCharges
from kinoforge.observ import active, shape


class InfrelayError(RuntimeError):
    def __init__(self, message: str, failure: str = ""):
        super().__init__(message)
        self.failure = failure

    @classmethod
    def answered(cls, what: str, response: httpx.Response) -> "InfrelayError":
        try:
            body = response.json()
        except ValueError:
            body = None
        failure = str(body.get("failure") or "") if isinstance(body, dict) else ""
        return cls(f"{what} failed ({response.status_code}): {response.text[:300]}", failure)


class InfrelayLate(InfrelayError):
    """A late answer still not ready at the call's deadline."""


class InfrelayLimited(InfrelayError):
    """Infrelay took no more of this tenant's calls for now (429): send it again once earlier
    ones end."""


class InfrelayClient:
    """Client for the Infrelay POST /v1/inference/{task} contract (cloud Infrelay or
    Infrelay-lite). Every call names its task; the pick says which model (or `auto`). A call
    past Infrelay's timeout is read again at the link its 504 names until it ends."""

    # One connection pool for every call, so a story's many calls reuse warm connections
    # instead of paying a TCP and TLS handshake each.
    _http = httpx.Client(limits=httpx.Limits(max_connections=64, max_keepalive_connections=16))
    # Seconds between reads of a late answer when Infrelay does not say (Retry-After).
    READ_EVERY = 2.0
    # Seconds a clip may take: a cold GPU machine boots for about half an hour first.
    VIDEO_SECONDS = 2 * 3600
    # The only links a late answer is read at, so the token goes nowhere else.
    LATE_LINK = "/v1/requests/"
    CONVERSATIONS = "/v1/conversations"
    TENANT_HEADER = "X-Infrelay-Tenant"
    PLATFORM_TENANT = "platform"

    def __init__(
        self, url: str, token: str = "", tenant: str = "",
        tasks: Optional[Mapping[str, TaskRoute]] = None,
    ) -> None:
        self._url = url.rstrip("/")
        self._token = token
        self._tenant = tenant
        self._tasks = dict(tasks or {})
        # Prompt rewrites infrelay ran for this client's calls, for the caller to bill.
        self.rewrites: List[Dict[str, Any]] = []
        # The provider and model that answered the last call; an auto pick only learns them
        # from the answer.
        self.served: Dict[str, str] = {}

    def _routed(self, task: AITask, ref: ModelRef) -> Tuple[str, ModelRef, Tuple[str, ...], bool]:
        route = self._tasks.get(task.value)
        if route is None:
            return task.value, ref, (), False
        if ref.model or ref.provider or route.ref.auto:
            return route.task, ref, route.reads, False
        return route.task, replace(route.ref, exclude=ref.exclude), route.reads, True

    def _body(
        self, ref: ModelRef, payload: Dict[str, Any], reads: Tuple[str, ...] = (),
    ) -> Dict[str, Any]:
        inference = ref.inference()
        if reads:
            inference["reads"] = list(reads)
        body: Dict[str, Any] = {"inference": inference, "input": payload}
        if self._tenant:
            body["tenant_id"] = self._tenant
        return body

    def _infer(
        self, task: AITask, ref: ModelRef, payload: Dict[str, Any], *, timeout: float
    ) -> Dict[str, Any]:
        log = active()
        if not self._url:
            raise InfrelayError("INFRELAY_URL is required")
        name, ref, reads, picked = self._routed(task, ref)
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        url = f"{self._url}/v1/inference/{name}"
        log.debug(f"infrelay -> {task} {ref}", task=task.value, route=str(ref),
                  tenant=self._tenant or None, url=url, timeout=timeout,
                  payload=shape(payload, max_depth=2))
        log.trace(f"infrelay {task} input", **shape(payload, max_depth=1))
        started = time.monotonic()
        try:
            response = self._admitted(task, ref, url, headers, payload, started + timeout, reads)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            late = response.status_code == 504 and "retry_url" in response.text
            if late:
                log.debug(f"infrelay {task} {ref} answers late: reading its link", ms=elapsed_ms)
                result = self._late(self._json(response, task.value), started + timeout)
        except InfrelayLate as exc:
            minutes = round(timeout / 60)
            raise InfrelayError(f"{task} timed out: no answer after {minutes} minutes") from exc
        if not late and response.status_code >= 400:
            log.warning(f"infrelay {task} {ref} failed ({response.status_code}) in {elapsed_ms}ms",
                        status=response.status_code, body=response.text[:300])
            raise InfrelayError.answered(f"infrelay {task} {ref}", response)
        if not late:
            result = self._json(response, task.value)
        self._answered(task, ref, result, picked)
        log.debug(f"infrelay <- {task} {ref} {response.status_code} in {elapsed_ms}ms",
                  status=response.status_code, ms=elapsed_ms, served=self.served,
                  output_type=(result.get("output") or {}).get("type"),
                  request_id=result.get("request_id"))
        return result

    def _admitted(
        self, task: AITask, ref: ModelRef, url: str, headers: Dict[str, str],
        payload: Dict[str, Any], deadline: float, reads: Tuple[str, ...] = (),
    ) -> httpx.Response:
        """Infrelay's answer to the call. While it takes no more of the tenant's calls (429)
        the call is sent again after its Retry-After, until the deadline; past it the call is
        InfrelayLimited."""
        while True:
            try:
                response = self._http.post(
                    url, headers=headers, json=self._body(ref, payload, reads),
                    timeout=max(1.0, deadline - time.monotonic()),
                )
            except httpx.TimeoutException as exc:
                raise InfrelayLate(url) from exc
            except httpx.HTTPError as exc:
                active().warning(f"infrelay {task} {ref} unreachable: {exc}")
                raise InfrelayError(f"infrelay {task} {ref} unreachable: {exc}") from exc
            if response.status_code != 429:
                return response
            wait = float(response.headers.get("Retry-After") or self.READ_EVERY)
            if time.monotonic() + wait > deadline:
                raise InfrelayLimited(f"infrelay {task} {ref}: {response.text[:300]}")
            active().debug(f"infrelay {task} {ref} is full for this tenant: again in {wait}s")
            time.sleep(wait)

    def _answered(
        self, task: AITask, ref: ModelRef, result: Dict[str, Any], picked: bool = False,
    ) -> None:
        """Notes who served a call, what it cost (for the caller to bill) and its rewrite."""
        usage = result.get("usage") or {}
        self.served = {
            "provider": str(result.get("provider") or ref.provider),
            "model": str(result.get("model") or ref.model),
        }
        InferenceCharges.add({
            "task": task.value,
            "modality": str(result.get("modality") or ""),
            **self.served,
            "credits": int(usage.get("credits") or 0),
            "byok": bool(usage.get("byok")),
            "units": int(usage.get("units") or 1),
            "routed": True if picked else usage.get("routed"),
        })
        rewrite = usage.get("enhance")
        if isinstance(rewrite, dict):
            self.rewrites.append(dict(rewrite))

    @staticmethod
    def _json(response: httpx.Response, what: str) -> Dict[str, Any]:
        """The answer's JSON object; a redirect or any other body is an error naming its status,
        so a stale INFRELAY_URL is not mistaken for a model failure."""
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and not 300 <= response.status_code < 400:
            return body
        moved = response.headers.get("location", "")
        raise InfrelayError(
            f"infrelay {what} answered {response.status_code} without JSON"
            + (f" (moved to {moved}: check INFRELAY_URL)" if moved else "")
        )

    def _late(self, late: Dict[str, Any], deadline: float) -> Dict[str, Any]:
        """A direct call's answer read at the link Infrelay's 504 named, until it ends or the
        deadline passes."""
        link = str(late["retry_url"])
        if not link.startswith(self.LATE_LINK) or "@" in link:
            raise InfrelayError(f"infrelay named an unexpected answer link: {link[:100]}")
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        while True:
            try:
                response = self._http.get(f"{self._url}{link}", headers=headers, timeout=60)
            except httpx.HTTPError as exc:
                raise InfrelayError(f"infrelay unreachable reading {link}: {exc}") from exc
            if response.status_code == 200:
                return self._json(response, link)
            if response.status_code not in (202, 429):
                raise InfrelayError.answered(f"infrelay {link}", response)
            wait = float(response.headers.get("Retry-After") or self.READ_EVERY)
            if time.monotonic() + wait > deadline:
                raise InfrelayLate(link)
            time.sleep(wait)

    def text(
        self, task: AITask, ref: ModelRef, system: str, user: str, *, temperature: float,
        max_tokens: int, conversation: str = "", compact: bool = False,
    ) -> Tuple[str, Dict]:
        """One chat completion: (text, usage). Usage carries model, token counts and
        finish_reason so a stage runner can detect a cut-off answer."""
        output = self._chat(
            task, ref, system, user, temperature, max_tokens, conversation, compact
        )["output"]
        return str(output.get("value") or ""), dict(output.get("meta") or {})

    def open_conversation(self, system: str) -> str:
        found = self._jobs("POST", self.CONVERSATIONS, body={"system": system},
                           headers=self._tenant_header())
        if not found.get("id"):
            raise InfrelayError("infrelay opened a conversation without an id")
        return str(found["id"])

    def close_conversation(self, conversation: str) -> None:
        self._jobs("DELETE", f"{self.CONVERSATIONS}/{conversation}",
                   headers=self._tenant_header(), answers=False)

    def _tenant_header(self) -> Dict[str, str]:
        return {self.TENANT_HEADER: self._tenant or self.PLATFORM_TENANT}

    def complete(self, task: AITask, ref: ModelRef, prompt: str, *, max_tokens: int,
                 temperature: float, system: str = "", reasoning: str = "") -> Tuple[str, ModelRef]:
        """One chat completion: the text, and the provider and model that served it."""
        result = self._chat(task, ref, system, prompt, temperature, max_tokens, reasoning=reasoning)
        served = ModelRef(str(result.get("provider") or ""), str(result.get("model") or ""))
        return str(result["output"].get("value") or ""), served

    def _chat(self, task: AITask, ref: ModelRef, system: str, user: str, temperature: float,
              max_tokens: int, conversation: str = "", compact: bool = False,
              reasoning: str = "") -> Dict[str, Any]:
        payload: Dict[str, Any] = {"system": system, "user": user,
                                   "temperature": temperature, "max_tokens": max_tokens}
        if reasoning:
            payload["reasoning"] = reasoning
        if conversation:
            payload["conversation"] = conversation
        if conversation and compact:
            payload["compact"] = True
        result = self._infer(task, ref, payload, timeout=300)
        if (result.get("output") or {}).get("type") != "text":
            raise InfrelayError("infrelay text returned unsupported output")
        return result

    def image(self, task: AITask, ref: ModelRef, prompt: str, spec: ImageSpec) -> bytes:
        payload: Dict[str, Any] = {
            "prompt": prompt, "aspect_ratio": spec.aspect_ratio, "safe": True,
        }
        if spec.seed is not None:
            payload["seed"] = int(spec.seed)
        if spec.negative:
            payload["negative"] = spec.negative
        self._add_file(payload, "reference", spec.reference)
        self._add_enhance(payload, spec.enhance, spec.enhance_style)
        return self._bytes(self._infer(task, ref, payload, timeout=1000))

    def video(self, task: AITask, ref: ModelRef, prompt: str, spec: VideoSpec) -> bytes:
        """Video (mp4) bytes. A native-audio model voices `dialogue` itself, said on camera by
        `speaker` when one is named; `music` toggles a non-diegetic score. Providers without
        their own audio ignore all three."""
        payload = self._video_payload(prompt, spec)
        return self._bytes(self._infer(task, ref, payload, timeout=self.VIDEO_SECONDS))

    def submit_video(
        self, task: AITask, ref: ModelRef, prompt: str, spec: VideoSpec, callback_url: str
    ) -> str:
        """Queues a clip on infrelay and returns its job id at once. Infrelay posts the job to
        `callback_url` when it ends; read it with job and job_media."""
        name, ref, reads, _ = self._routed(task, ref)
        body = self._body(ref, self._video_payload(prompt, spec), reads)
        body["callback_url"] = callback_url
        job = self._jobs("POST", f"/v1/inference/{name}", body=body)
        active().debug(f"infrelay queued video {ref}", job=job.get("id"), status=job.get("status"))
        return str(job["id"])

    def job(self, job_id: str) -> Dict[str, Any]:
        return self._jobs("GET", f"/v1/jobs/{job_id}")

    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        return self._jobs("DELETE", f"/v1/jobs/{job_id}")

    def job_media(self, job: Dict[str, Any]) -> Tuple[str, bytes]:
        """A finished job's media: the gateway's link to it when the gateway stored it (no bytes
        are fetched), else its bytes; what it cost and its prompt rewrite are kept for the
        caller to bill."""
        result = job.get("result") or {}
        task = AITask(str(job.get("task") or result.get("task") or job.get("modality") or "video"))
        self._answered(task, ModelRef(str(job.get("provider") or ""), str(job.get("model") or "")),
                       result)
        if result.get("stored"):
            return urljoin(f"{self._url}/", str(result["output"]["value"])), b""
        return "", self._bytes(result)

    def _jobs(
        self, method: str, path: str, *, body: Dict[str, Any] | None = None,
        headers: Dict[str, str] | None = None, answers: bool = True,
    ) -> Dict[str, Any]:
        if not self._url:
            raise InfrelayError("INFRELAY_URL is required")
        headers = {**({"Authorization": f"Bearer {self._token}"} if self._token else {}),
                   **(headers or {})}
        try:
            response = self._http.request(method, f"{self._url}{path}", headers=headers,
                                          json=body, timeout=60)
        except httpx.HTTPError as exc:
            raise InfrelayError(f"infrelay jobs unreachable: {exc}") from exc
        failed = InfrelayLimited if response.status_code == 429 else InfrelayError
        if response.status_code >= 400:
            raise failed(
                f"infrelay job {method} failed ({response.status_code}): {response.text[:300]}"
            )
        if not answers:
            return {}
        return self._json(response, f"job {method}")

    def _video_payload(self, prompt: str, spec: VideoSpec) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "prompt": prompt, "seconds": spec.seconds, "resolution": spec.resolution,
            "aspect_ratio": spec.aspect_ratio, "safe": True,
        }
        self._add_file(payload, "reference", spec.image)
        self._add_file(payload, "last_frame", spec.last_frame)
        self._add_files(payload, "ref_images", spec.references)
        self._add_file(payload, "audio", spec.audio)
        self._add_enhance(payload, spec.enhance, spec.enhance_style)
        if spec.dialogue:
            payload["dialogue"] = spec.dialogue
            if spec.speaker:
                payload["speaker"] = spec.speaker
        if not spec.music:
            payload["music"] = False
        for key in ("speech_mode", "camera_style", "delivery", "preset"):
            if value := getattr(spec, key):
                payload[key] = value
        return payload

    def music(self, task: AITask, ref: ModelRef, prompt: str, *, seconds: int = 30) -> bytes:
        payload: Dict[str, Any] = {"prompt": prompt, "seconds": seconds}
        return self._bytes(self._infer(task, ref, payload, timeout=1800))

    def speech(self, task: AITask, ref: ModelRef, text: str, *, voice: str = "",
               language: str = "", rate: str = "") -> bytes:
        payload: Dict[str, Any] = {"text": text}
        if voice:
            payload["voice"] = voice
        if rate:
            payload["rate"] = rate
        if language:
            payload["language"] = language
        return self._bytes(self._infer(task, ref, payload, timeout=600))

    def transcribe(self, task: AITask, audio: bytes, ref: ModelRef,
                   **kwargs: Any) -> Tuple[List[Dict], Dict]:
        payload: Dict[str, Any] = {"audio_b64": base64.b64encode(audio).decode()}
        if kwargs.get("language"):
            payload["language"] = kwargs["language"]
        if kwargs.get("word_timestamps"):
            payload["word_timestamps"] = True
        params = kwargs.get("params") or {}
        payload.update({key: value for key, value in params.items() if value is not None})
        output = self._infer(task, ref, payload, timeout=1800).get("output") or {}
        if output.get("type") != "transcript":
            raise InfrelayError("infrelay transcribe returned unsupported output")
        meta = output.get("meta") or {}
        return list(meta.get("segments") or []), meta

    @staticmethod
    def _add_file(payload: Dict[str, Any], name: str, media: Optional[MediaFile]) -> None:
        """A file as `<name>_url` when it has a link, else inline as `<name>_b64`."""
        if media is not None:
            if media.url:
                payload[f"{name}_url"] = media.url
            else:
                payload[f"{name}_b64"] = base64.b64encode(media.data).decode()

    @staticmethod
    def _add_files(payload: Dict[str, Any], name: str, files: Sequence[MediaFile]) -> None:
        links = [media.url for media in files if media.url]
        inline = [base64.b64encode(media.data).decode() for media in files if not media.url]
        if links:
            payload[f"{name}_url"] = links
        if inline:
            payload[f"{name}_b64"] = inline

    @staticmethod
    def _add_enhance(payload: Dict[str, Any], enhance: bool, style: str) -> None:
        if enhance:
            payload["enhance"] = True
            if style:
                payload["enhance_style"] = style

    def _bytes(self, result: Dict[str, Any]) -> bytes:
        """The media a result carries; a link from the gateway's own root is read from it."""
        output = result.get("output") or {}
        kind = output.get("type")
        if kind == "b64":
            return base64.b64decode(output["value"])
        if kind == "url":
            url = urljoin(f"{self._url}/", str(output["value"]))
            try:
                response = InfrelayClient._http.get(url, timeout=600, follow_redirects=True)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                raise InfrelayError(f"could not fetch generated media: {exc}") from exc
            return response.content
        raise InfrelayError(f"infrelay returned unsupported output type: {kind}")
