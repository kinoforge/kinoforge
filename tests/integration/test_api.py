"""API integration tests over the real FastAPI app: routing, path guards, validation.

Exercises the wiring end to end via TestClient without reaching any runtime/ffmpeg/infrelay
work (every case returns at a guard or request validation). Skipped when fastapi/httpx are
absent (dev box); runs under the container/venv deps."""

from __future__ import annotations

import pytest

pytest.importorskip("httpx")
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from kinoforge.api.app import app  # noqa: E402


def _bundle() -> dict:
    return {"schema_version": 1, "id": "cat", "version": "1.0.0", "engine": {"minimum": "0.1.0"}}


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


# --- routing / discovery --------------------------------------------------

def test_health_is_public_and_ok(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "service": "kinoforge", "version": "0.1.0"}


def test_segments_lists_four_available_segments(client):
    r = client.get("/v1/segments")
    assert r.status_code == 200
    segments = r.json()["segments"]
    assert {s["code_name"] for s in segments} == {"clips", "story", "animated", "series"}
    assert all(s["status"] in {"available", "planned"} for s in segments)


def test_unknown_route_is_404(client):
    assert client.get("/v1/does-not-exist").status_code == 404


# --- clips execute guards -------------------------------------------------

def test_execute_requires_audio_or_video(client):
    body = {
        "job_id": "j1", "project_id": "p1", "workspace": "work",
        "input": {}, "definitions": _bundle(),
    }
    r = client.post("/v1/segments/clips/execute", json=body)
    assert r.status_code == 400
    assert "audio_path or video_path" in r.json()["detail"]


def test_execute_rejects_non_clips_segment(client):
    body = {
        "job_id": "j1", "project_id": "p1", "workspace": "work",
        "input": {"video_path": "x.mp4"}, "definitions": _bundle(),
    }
    r = client.post("/v1/segments/story/execute", json=body)
    assert r.status_code == 404


# --- shared-root path guards ----------------------------------------------

def test_probe_rejects_path_outside_shared_root(client, tmp_path, monkeypatch):
    monkeypatch.setenv("KINOFORGE_SHARED_ROOT", str(tmp_path))
    r = client.post("/v1/segments/clips/media/probe", json={"path": "/etc/passwd"})
    assert r.status_code == 400
    assert "outside shared root" in r.json()["detail"]


def test_probe_missing_file_under_root_is_404(client, tmp_path, monkeypatch):
    monkeypatch.setenv("KINOFORGE_SHARED_ROOT", str(tmp_path))
    r = client.post(
        "/v1/segments/clips/media/probe", json={"path": str(tmp_path / "gone.mp4")}
    )
    assert r.status_code == 404


# --- request validation (pydantic model_validators) -----------------------

def test_render_base_rejects_inverted_window(client):
    body = {
        "source": "a.mp4", "output": "b.mp4", "in_sec": 2.0, "out_sec": 1.0,
        "src_width": 1920, "src_height": 1080,
    }
    assert client.post("/v1/segments/clips/media/render-base", json=body).status_code == 422


def test_render_base_rejects_crop_outside_frame(client):
    body = {
        "source": "a.mp4", "output": "b.mp4", "in_sec": 0.0, "out_sec": 5.0,
        "src_width": 1920, "src_height": 1080,
        "crop": {"x": 0.9, "y": 0.0, "w": 0.9, "h": 0.1},
    }
    assert client.post("/v1/segments/clips/media/render-base", json=body).status_code == 422


def test_clips_options_reject_inverted_length_window(client):
    body = {
        "job_id": "j1", "project_id": "p1", "workspace": "work",
        "input": {"video_path": "x.mp4"}, "definitions": _bundle(),
        "options": {"min_length": 60, "max_length": 10},
    }
    assert client.post("/v1/segments/clips/execute", json=body).status_code == 422


# --- execution lease + enum validation -----------------------------------

def test_second_run_of_an_active_job_is_409(client, monkeypatch, tmp_path):
    from kinoforge.service.executions import executions

    monkeypatch.setenv("KINOFORGE_SHARED_ROOT", str(tmp_path))
    (tmp_path / "v.mp4").write_bytes(b"x")
    body = {
        "job_id": "busy", "project_id": "p1", "workspace": str(tmp_path / "w"),
        "input": {"video_path": str(tmp_path / "v.mp4")}, "definitions": _bundle(),
    }
    with executions.running("busy"):
        r = client.post("/v1/segments/clips/execute", json=body)
    assert r.status_code == 409
    assert "already active" in r.json()["detail"]


def test_unknown_output_format_is_422(client):
    body = {
        "job_id": "j1", "project_id": "p1", "workspace": "w",
        "input": {"video_path": "v.mp4"}, "definitions": _bundle(),
        "options": {"formats": ["4:3"]},
    }
    assert client.post("/v1/segments/clips/execute", json=body).status_code == 422


# --- transcription --------------------------------------------------------

def test_alignment_falls_back_to_even_timing_when_infrelay_fails(client, monkeypatch, tmp_path):
    from kinoforge.inference import InfrelayError

    def fail(*_args, **_kwargs):
        raise InfrelayError("gateway unavailable")

    monkeypatch.setenv("KINOFORGE_SHARED_ROOT", str(tmp_path))
    monkeypatch.setattr("kinoforge.inference.InfrelayClient.transcribe", fail)
    (tmp_path / "voice.mp3").write_bytes(b"audio")
    r = client.post("/v1/segments/clips/transcription/align", json={
        "path": str(tmp_path / "voice.mp3"), "text": "Keep generated voiceover",
        "duration": 3, "transcription": {"model": "medium"},
    })
    assert r.status_code == 200
    assert r.json()["segments"] == []
    words = [word["word"] for word in r.json()["aligned"][0]["words"]]
    assert words == ["Keep", "generated", "voiceover"]


# --- background requests --------------------------------------------------------------------


def test_a_render_naming_a_callback_answers_at_once_and_posts_its_response(client, monkeypatch):
    import json

    from kinoforge.service import operations
    from kinoforge.service.runtimes import MediaRuntime

    posted = []
    monkeypatch.setattr(operations.Operations, "_pool", _Inline())
    monkeypatch.setattr(operations.Operations, "_http", _Recorder(posted))
    monkeypatch.setattr(MediaRuntime, "render_voice", lambda self, request: {"audio_b64": "QQ=="})
    body = {"job_id": "j", "text": "hello", "callback_url": "http://core/ops/1/secret"}

    r = client.post("/v1/segments/story/media/voice", json=body)

    assert r.status_code == 202 and r.json() == {"status": "accepted"}
    [(url, raw, headers)] = posted
    assert url == "http://core/ops/1/secret"
    assert json.loads(raw) == {"status": "done", "result": {"audio_b64": "QQ=="}}
    assert headers == {"Content-Type": "application/json"}


def test_a_background_failure_is_posted_as_its_error(client, monkeypatch):
    import json

    from kinoforge.inference import InfrelayError
    from kinoforge.service import operations
    from kinoforge.service.runtimes import MediaRuntime

    posted = []
    monkeypatch.setattr(operations.Operations, "_pool", _Inline())
    monkeypatch.setattr(operations.Operations, "_http", _Recorder(posted))

    def fails(self, request):
        raise InfrelayError("infrelay audio failed (502): down")

    monkeypatch.setattr(MediaRuntime, "render_voice", fails)
    body = {"job_id": "j", "text": "hello", "callback_url": "http://core/ops/1/secret"}

    assert client.post("/v1/segments/story/media/voice", json=body).status_code == 202
    outcome = json.loads(posted[0][1])
    assert (outcome["status"], outcome["status_code"]) == ("error", 502)
    assert "down" in outcome["error"]


class _Inline:
    def submit(self, fn, *args):
        fn(*args)


class _Recorder:
    def __init__(self, posted):
        self.posted = posted

    def post(self, url, content, headers):
        self.posted.append((url, content, headers))
        from types import SimpleNamespace

        return SimpleNamespace(status_code=202)


def test_a_clip_read_from_a_called_back_job_must_name_that_job(client):
    r = client.post("/v1/segments/story/media/video/jobs/job-9", json={"id": "job-8"})
    assert r.status_code == 400
