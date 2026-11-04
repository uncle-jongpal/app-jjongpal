"""긴 녹음을 잘라 보내고 구간 시각을 원본 기준으로 맞추는지 (2026-11-05, 82분 녹음 413·시간초과)."""
import shutil
import subprocess

import pytest

from app import config, workers

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg 없음")


def _make_audio(path, seconds):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-ac", "1", "-ar", "16000", "-b:a", "32k", str(path)],
        check=True,
    )


def test_short_audio_sent_whole(tmp_path, monkeypatch):
    f = tmp_path / "short.mp3"
    _make_audio(f, 30)
    calls = []
    monkeypatch.setattr(workers, "_transcribe_file", lambda p: calls.append(p) or ("안녕", []))
    assert workers._transcribe_via_api(str(f)) == ("안녕", [])
    assert calls == [str(f)]


def test_long_audio_chunked_with_offsets(tmp_path, monkeypatch):
    f = tmp_path / "long.mp3"
    _make_audio(f, 250)
    monkeypatch.setattr(config, "WHISPER_CHUNK_SEC", 100)
    calls = []

    def fake(p):
        calls.append(p)
        return f"조각{len(calls)}", [{"s": 1.0, "e": 2.0, "t": f"조각{len(calls)}"}]

    monkeypatch.setattr(workers, "_transcribe_file", fake)
    text, segs = workers._transcribe_via_api(str(f))
    assert len(calls) == 3
    assert text == "조각1 조각2 조각3"
    # 두 번째·세 번째 조각 구간은 앞 조각 길이(약 100초)만큼 밀림
    assert [round(s["s"]) for s in segs] == [1, 101, 201]


def test_chunk_failure_propagates(tmp_path, monkeypatch):
    f = tmp_path / "long.mp3"
    _make_audio(f, 250)
    monkeypatch.setattr(config, "WHISPER_CHUNK_SEC", 100)

    def boom(p):
        raise workers.WhisperFileTransient("timeout")

    monkeypatch.setattr(workers, "_transcribe_file", boom)
    with pytest.raises(workers.WhisperFileTransient):
        workers._transcribe_via_api(str(f))
