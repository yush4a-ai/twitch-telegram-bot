"""Offline video comparison. Run with PYTHONPATH=.:tests and FFmpeg on PATH."""
import asyncio
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from bot.live_preview_provider import LivePreviewArtifactProvider
from bot.preview_analysis import AnalysisResult, AnalysisStatus, HighlightSelection, HighlightWindow
from bot.preview_capture import SegmentRecord, SnapshotAcquireResult, SnapshotStatus
from bot.preview_render import PreviewRenderer
from bot.preview_runtime import PreviewSessionKey
from test_live_preview_provider import FakeAnalyzer, FakeCaptureHandle, FakeSource, _request, _started
from test_preview_render_integration import RealSnapshot


def run(*args):
    return subprocess.check_output(args, timeout=60, stdin=subprocess.DEVNULL)


def fixture(root, number):
    path = root / f"segment-{number:09d}.ts"
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "6",
        "-vf", f"hue=h={number * 60}", "-c:v", "libx264", "-threads", "2",
        "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "mpegts", str(path))
    return RealSnapshot((SegmentRecord(number, path, 6, path.stat().st_size, float(number)),))


def inspect_output(path, seconds):
    info = json.loads(run("ffprobe", "-v", "error", "-show_format", "-show_streams",
                          "-of", "json", str(path)))
    video, = info["streams"]
    assert video["codec_name"] == "h264" and video["pix_fmt"] == "yuv420p"
    assert (video["width"], video["height"], video["r_frame_rate"]) == (854, 480, "30/1")
    assert "mp4" in info["format"]["format_name"]
    assert abs(float(info["format"]["duration"]) - seconds) < 0.05
    assert int(video["nb_frames"]) == 30 * seconds
    assert 0 < path.stat().st_size <= 10 * 1024 * 1024
    pixels = run("ffmpeg", "-v", "error", "-i", str(path), "-f", "hash", "-hash", "sha256", "-")
    return dict(seconds=seconds, frames=int(video["nb_frames"]), size=path.stat().st_size,
                mp4=hashlib.sha256(path.read_bytes()).hexdigest(), decoded=pixels.decode().strip())


async def main(root):
    durations = (6, 12, 18, 24, 6)
    snapshots = [fixture(root, i) for i in range(len(durations))]
    handle = FakeCaptureHandle(*(SnapshotAcquireResult(SnapshotStatus.READY, s) for s in snapshots))
    choice = AnalysisResult(AnalysisStatus.SUCCESS, HighlightSelection((HighlightWindow(0, 6, .9),)))
    renderer = PreviewRenderer.create(ffmpeg_executable=shutil.which("ffmpeg"),
                                      ffprobe_executable=shutil.which("ffprobe"),
                                      temp_root=root / "render")
    provider = LivePreviewArtifactProvider(FakeSource(_started(handle)),
                                           FakeAnalyzer(*([choice] * len(durations))), renderer)
    key = PreviewSessionKey("offline", "synthetic")
    session = await provider.open_session(key)
    results = []
    try:
        for i, seconds in enumerate(durations):
            artifact = await session.create_artifact(_request(key, is_first_preview=i == 0))
            assert artifact is not None, f"no animation at step {i}"
            try:
                results.append(inspect_output(artifact.path, seconds))
            finally:
                await session.release_artifact(artifact)
    finally:
        await session.close()
    assert handle.close_calls == 1 and all(s.release_calls == 1 for s in snapshots)
    assert renderer.active_process_count == renderer.background_task_count == 0
    assert not list(root.rglob("*.mp4"))
    assert results[0]["decoded"] != results[-1]["decoded"]
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="signal-quality-") as directory:
        asyncio.run(main(Path(directory)))
