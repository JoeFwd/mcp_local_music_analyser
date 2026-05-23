import os
import json
import logging
import tempfile
import time
import argparse

import numpy as np
import librosa
from mcp.server.fastmcp import FastMCP

SERVER_NAME = "mcp_local_music_analysis"

# ---------------------------------------------------------------------------
# Logging setup — file + stderr, with timestamps and level
# ---------------------------------------------------------------------------
LOG_FILE = os.environ.get(
    "LIBROSA_MCP_LOG_FILE",
    os.path.join(tempfile.gettempdir(), "mcp_local_music_analysis.log"),
)
LOG_LEVEL = os.environ.get("LIBROSA_MCP_LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s.%(msecs)03d  %(levelname)-8s  %(name)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(SERVER_NAME)

# Quiet noisy third-party loggers that aren't useful for diagnostics
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("anyio").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)

log.info("=== %s server starting ===", SERVER_NAME)
log.info("Log file: %s", LOG_FILE)

# ---------------------------------------------------------------------------
# FastMCP
# ---------------------------------------------------------------------------
HOST = os.environ.get("LIBROSA_MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("LIBROSA_MCP_PORT", "8000"))

mcp = FastMCP(
    SERVER_NAME,
    host=HOST,
    port=PORT,
    log_level=LOG_LEVEL,
)

log.info("MCP server configured")

# In-memory cache: file_path -> (y, sr)
_audio_cache: dict[str, tuple[np.ndarray, int]] = {}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _load(file_path: str) -> tuple[np.ndarray, int]:
    """Load audio from cache or disk, with logging."""
    if file_path in _audio_cache:
        log.debug("Cache HIT for %s", file_path)
        return _audio_cache[file_path]

    log.info("Cache MISS — loading from disk: %s", file_path)
    if not os.path.exists(file_path):
        log.error("File not found: %s", file_path)
        raise FileNotFoundError(f"Audio file not found: {file_path}")

    file_size_mb = os.path.getsize(file_path) / 1_048_576
    log.info("File size: %.2f MB", file_size_mb)

    t0 = time.perf_counter()
    y, sr = librosa.load(file_path, sr=None, mono=True)
    elapsed = time.perf_counter() - t0

    duration_sec = len(y) / sr
    log.info(
        "librosa.load completed in %.3fs — %.1fs audio @ %d Hz (%d samples)",
        elapsed, duration_sec, sr, len(y),
    )

    _audio_cache[file_path] = (y, sr)
    log.debug("Cached %s (cache now has %d entries)", file_path, len(_audio_cache))
    return y, sr


def _timed(name: str):
    """Context manager that logs how long a librosa operation took."""
    class _Timer:
        def __enter__(self):
            self._t = time.perf_counter()
            log.debug("  -> starting %s ...", name)
            return self
        def __exit__(self, *_):
            log.info("  -> %s done in %.3fs", name, time.perf_counter() - self._t)
    return _Timer()


def _estimate_key(chroma_mean: np.ndarray) -> str:
    """Estimate musical key using Krumhansl-Schmuckler key profiles."""
    major_profile = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09,
                               2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
    minor_profile = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53,
                               2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
    note_names = ["C", "C#", "D", "D#", "E", "F",
                  "F#", "G", "G#", "A", "A#", "B"]

    best_score = -np.inf
    best_key = "C major"

    for i in range(12):
        rotated = np.roll(chroma_mean, -i)
        maj_score = np.corrcoef(rotated, major_profile)[0, 1]
        min_score = np.corrcoef(rotated, minor_profile)[0, 1]
        if maj_score > best_score:
            best_score = maj_score
            best_key = f"{note_names[i]} major"
        if min_score > best_score:
            best_score = min_score
            best_key = f"{note_names[i]} minor"

    return best_key


def _bpm_description(bpm: float) -> str:
    if bpm < 60:
        return "Largo / very slow"
    elif bpm < 76:
        return "Adagio / slow"
    elif bpm < 108:
        return "Andante / moderate"
    elif bpm < 120:
        return "Moderato"
    elif bpm < 156:
        return "Allegro / fast"
    elif bpm < 176:
        return "Vivace / very fast"
    else:
        return "Presto / extremely fast"


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def full_analysis(file_path: str) -> str:
    """Run a complete analysis of an audio file: duration, tempo, beat times,
    key, MFCC means/stds, chroma, and spectral features.

    Args:
        file_path: Absolute path to the audio file (mp3, wav, ogg, flac, etc.)

    Returns:
        JSON with all analysis results combined.
    """
    log.info("[tool:full_analysis] file_path=%s", file_path)
    t0 = time.perf_counter()

    y, sr = _load(file_path)

    duration_sec = len(y) / sr
    minutes = int(duration_sec // 60)
    seconds = duration_sec % 60

    with _timed("beat_track"):
        tempo_val, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
    bpm = float(np.atleast_1d(tempo_val)[0])
    beat_times = librosa.frames_to_time(beat_frames, sr=sr).tolist()

    with _timed("chroma_cqt"):
        chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
    chroma_mean = chroma.mean(axis=1)
    estimated_key = _estimate_key(chroma_mean)
    note_names = ["C", "C#", "D", "D#", "E", "F",
                  "F#", "G", "G#", "A", "A#", "B"]

    with _timed("mfcc"):
        mfccs = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=13)
    mfcc_means = mfccs.mean(axis=1).tolist()
    mfcc_stds = mfccs.std(axis=1).tolist()

    with _timed("spectral_centroid"):
        centroid = float(librosa.feature.spectral_centroid(y=y, sr=sr).mean())
    with _timed("spectral_bandwidth"):
        bandwidth = float(librosa.feature.spectral_bandwidth(y=y, sr=sr).mean())
    with _timed("spectral_rolloff"):
        rolloff = float(librosa.feature.spectral_rolloff(y=y, sr=sr, roll_percent=0.85).mean())
    with _timed("zero_crossing_rate"):
        zcr = float(librosa.feature.zero_crossing_rate(y).mean())
    with _timed("rms"):
        rms = float(librosa.feature.rms(y=y).mean())

    brightness = "bright/treble-heavy" if centroid > 3000 else \
                 "mid-range" if centroid > 1500 else "dark/bass-heavy"

    result = {
        "file": os.path.basename(file_path),
        "sample_rate_hz": int(sr),
        "duration": {
            "seconds": round(duration_sec, 3),
            "formatted": f"{minutes}:{seconds:05.2f}",
        },
        "rhythm": {
            "tempo_bpm": round(bpm, 2),
            "tempo_description": _bpm_description(bpm),
            "num_beats": len(beat_times),
            "beat_times_seconds": [round(t, 3) for t in beat_times],
        },
        "harmony": {
            "estimated_key": estimated_key,
            "pitch_class_energy": {
                note_names[i]: round(float(chroma_mean[i]), 4) for i in range(12)
            },
        },
        "timbre": {
            "mfcc": {
                "n_mfcc": 13,
                "coefficients": [
                    {
                        "index": i,
                        "mean": round(mfcc_means[i], 4),
                        "std": round(mfcc_stds[i], 4),
                    }
                    for i in range(13)
                ],
            },
        },
        "spectral": {
            "centroid_hz": round(centroid, 1),
            "bandwidth_hz": round(bandwidth, 1),
            "rolloff_hz": round(rolloff, 1),
            "zero_crossing_rate": round(zcr, 5),
            "rms_energy": round(rms, 5),
            "brightness": brightness,
        },
    }
    log.info("[tool:full_analysis] COMPLETE in %.3fs — key=%s bpm=%.1f",
             time.perf_counter() - t0, estimated_key, bpm)
    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Run the MCP server.

    The default is stdio because `uvx -n mcp_local_music_analysis` launches a
    subprocess MCP server. Use --transport http to expose the HTTP transport
    used during local debugging.
    """
    parser = argparse.ArgumentParser(description="Run the local music analysis MCP server.")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="MCP transport to use. Defaults to stdio.",
    )
    args = parser.parse_args()
    transport = args.transport.lower()

    if transport == "http":
        log.info("Starting streamable HTTP transport on http://%s:%d/mcp", HOST, PORT)
        log.info("Set LIBROSA_MCP_HOST / LIBROSA_MCP_PORT env vars to change address")
        mcp.run(transport="streamable-http")
        return

    log.info("Starting stdio transport")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
