#!/usr/bin/env python3
"""
Offline photo-to-synchronized-video indexer for PhotoRanking.

Workflow:
  1. Discover videos under --photos-root and probe metadata via ffprobe.
  2. Sample keyframes every --interval seconds (default 5s), preprocess with the
     exact CLIP ViT-B/32 normalization used by ImageAnalysisService.cs, infer
     512-dim L2-normalized embeddings via clip-visual.onnx, and persist them
     incrementally into a sidecar SQLite database (--index-db).
  3. Match existing Photo.FeatureVector rows in --app-db against indexed videos
     using a calibrated two-stage mean-vector algorithm with 4-tier quality bands:
       - Stage 1 (Video Selection via Mean Feature Vector):
         Represent each video by the L2-normalized mean vector of its keyframes
         (plus 3-minute sliding-window segment mean vectors for multi-scene
         videos, collection modality-centering to remove shared domain bias,
         model/date stem affinity, and deduplication of near-identical twin
         encodes preferring browser-playable MP4). For each album (or individual
         photo in loose/tiny folders), select AT MOST 2 candidate videos.
       - Stage 2 (Keyframe Localization STRICTLY within the <= 2 Videos):
         Search keyframes ONLY inside those <= 2 selected videos (with temporal
         smoothing across neighboring photos in the album) to locate the best
         timestamp and +-15s clip window, classifying each match into:
           * Blue   [0.80, 0.99]: High-precision match (exact calibrated baseline)
           * Yellow [0.60, 0.79]: Medium-confidence / imperfect match
           * Red    [0.40, 0.59]: Weak / long-shot match
           * Hidden (omitted)   : Below Red gates -> 0 rows -> no button shown
  4. Write lightweight metadata & match results back into --app-db while strictly
     preserving any user-rejected (IsRejected=1) or manual rows across re-runs.

Example:
  python3 scripts/index_videos.py \\
    --photos-root /photos \\
    --app-db /data/app.db \\
    --index-db /data/video-index.db \\
    --model /app/models/clip-visual.onnx
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import os
import re
import sqlite3
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional for pure-python unit tests
    np = None  # type: ignore[assignment]

VIDEO_EXTENSIONS = {
    ".mp4",
    ".m4v",
    ".mkv",
    ".mov",
    ".webm",
    ".avi",
    ".wmv",
    ".ts",
    ".m2ts",
}

BROWSER_PLAYABLE_CONTAINERS = {".mp4", ".m4v", ".webm", ".mov"}
BROWSER_PLAYABLE_VCODECS = {"h264", "avc1", "vp8", "vp9", "av1"}
BROWSER_PLAYABLE_ACODECS = {"", "aac", "mp3", "opus", "vorbis", "flac"}

CLIP_MEAN = (0.48145466, 0.4578275, 0.40821073)
CLIP_STD = (0.26862954, 0.26130258, 0.27577711)
CLIP_DIM = 512

# Segment window (in sampled frames; 36 frames * 5s = 3 minutes, stride 18 = 90s)
SEGMENT_MIN_FRAMES = 48
SEGMENT_WINDOW_FRAMES = 36
SEGMENT_STRIDE_FRAMES = 18

TIER_BLUE = "blue"
TIER_YELLOW = "yellow"
TIER_RED = "red"
TIER_RANK = {TIER_RED: 1, TIER_YELLOW: 2, TIER_BLUE: 3}

# Known photo-collection prefix -> video-collection prefix pairs in the media library.
DEFAULT_COLLECTION_PAIRS: List[Tuple[str, str]] = [
    ("girls/LargePhotoCollections/CL-Videos.com-Photos", "girls/Videos/CL-Videos.com"),
    ("girls/LargePhotoCollections/FantasticBodies", "girls/Videos/FantasticBodies"),
    ("girls/LargePhotoCollections/Flexy-Teens-Photos", "girls/Videos/Flexy-Teens-Videos"),
    ("girls/LargePhotoCollections/Hegre.com-Photos", "girls/Videos/Hegre.com"),
    ("girls/LargePhotoCollections/Stunning18-Photos", "girls/Videos/Stunning-18"),
    ("girls/Photos/Ins-Beauty", "girls/Videos/Ins-Beauty"),
    ("girls/Photos/Ins-Dancers-Clustered", "girls/Videos/Ins-Dancer"),
]

# Root folders where unrelated loose photos sit together without sub-albums; match per-photo instead of album mean.
LOOSE_PHOTO_ROOTS = {
    "girls/Photos/Ins-Beauty",
    "girls/Photos/Friends",
    "girls/Photos/Twitter",
    "girls/Photos/Wechat",
}

NAME_STOPWORDS = {
    "mp4",
    "m4v",
    "avi",
    "mkv",
    "mov",
    "webm",
    "wmv",
    "fhd",
    "fullhd",
    "uhd",
    "hd",
    "sd",
    "high",
    "low",
    "parsed",
    "sorted",
    "level",
    "photos",
    "videos",
    "video",
    "photo",
    "largephotocollections",
    "girls",
    "com",
    "net",
    "org",
    "the",
    "and",
    "for",
    "with",
    "from",
    "into",
    "part",
    "vol",
    "hegre",
    "stunning",
    "metart",
    "fantasticbodies",
    "flexy",
    "teens",
    "ins",
    "beauty",
    "dancer",
    "dancers",
    "clustered",
    "cluster",
    "size",
    "reels",
    "utc",
    "wechat",
    "screen",
    "bilibili",
    "twitter",
    "friends",
    "taobao",
    "clb",
    "cls",
    "making",
    "film",
}


@dataclass
class VideoMeta:
    rel_path: str
    file_name: str
    collection: str
    file_size: int
    last_modified: float
    duration_seconds: float
    width: int
    height: int
    video_codec: str
    audio_codec: str
    is_browser_playable: bool


@dataclass
class PhotoRecord:
    photo_id: int
    file_path: str
    album_id: str
    vector: object  # np.ndarray (512,) float32 or List[float]


@dataclass
class AlbumLinkCandidate:
    album_id: str
    video_path: str
    confidence: float
    matched_photo_count: int
    total_photo_count: int
    average_similarity: float


@dataclass
class PhotoMatchCandidate:
    photo_id: int
    video_path: str
    rank: int
    timestamp_seconds: float
    clip_start_seconds: float
    clip_end_seconds: float
    frame_similarity: float
    confidence: float


def tier_from_confidence(confidence: float) -> str:
    if confidence >= 0.80:
        return TIER_BLUE
    if confidence >= 0.60:
        return TIER_YELLOW
    return TIER_RED


def encode_tier_confidence(tier: str, raw_score: float) -> float:
    """
    Deterministically map a match score into the target tier's Confidence band so
    SQLite storage, C# VideoMatchTiers, and Angular UI badges agree 100% without
    requiring a schema migration:
      - blue   -> [0.80, 0.99]
      - yellow -> [0.60, 0.79]
      - red    -> [0.40, 0.59]
    """
    if tier == TIER_BLUE:
        return max(0.80, min(0.99, raw_score))
    if tier == TIER_YELLOW:
        ratio = max(0.0, min(1.0, (raw_score - 0.66) / 0.18))
        return round(0.60 + 0.19 * ratio, 4)
    ratio = max(0.0, min(1.0, (raw_score - 0.56) / 0.18))
    return round(0.40 + 0.19 * ratio, 4)


def normalize_rel_path(root: Path, full_path: Path) -> str:
    return full_path.relative_to(root).as_posix()


def infer_collection(rel_path: str) -> str:
    parts = rel_path.split("/")
    if len(parts) >= 3:
        return "/".join(parts[:3])
    if len(parts) == 2:
        return parts[0]
    return ""


def extract_name_features(rel_path: str) -> Tuple[set[str], set[str], set[str]]:
    """
    Extract (alpha_roots, numbered_roots, iso_dates) from the trailing folder + leaf
    of an album ID or video path while ignoring hex IDs, resolutions, and boilerplate.
    Examples:
      'CLB/ludaP30' -> ({'ludap'}, {'ludap#30'}, set())
      'milana/v-2-1-HD_parsed_265.mp4' -> ({'milana'}, set(), set())
      'FantasticBodies-5f53a51b3d7c6.mp4' -> (set(), set(), set())
      'Stunning_2017-06-09_PRESENTING-NIMFA' -> ({'presenting', 'nimfa'}, set(), {'2017-06-09'})
    """
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    tail = parts[-2:] if len(parts) >= 2 else parts[-1:]
    joined = " / ".join(os.path.splitext(p)[0] for p in tail).lower()

    dates = set(re.findall(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)", joined))
    cleaned = re.sub(r"(?<!\d)20\d{2}-\d{2}-\d{2}(?!\d)", " ", joined)
    cleaned = re.sub(r"(?<![a-z0-9])[0-9a-f]{10,}(?![a-z0-9])", " ", cleaned)
    cleaned = re.sub(r"(?<![a-z0-9])\d{3,5}(?:p|px|k)(?![a-z0-9])", " ", cleaned)

    roots: set[str] = set()
    numbered: set[str] = set()

    for m in re.finditer(r"(?<![a-z0-9])([a-z]{3,})[-_](\d{1,3})(?![a-z0-9])", cleaned):
        alpha, digits = m.group(1), m.group(2)
        if alpha not in NAME_STOPWORDS and not (len(alpha) >= 8 and all(c in "0123456789abcdef" for c in alpha)):
            numbered.add(f"{alpha}#{int(digits)}")

    for raw_tok in re.split(r"[^a-z0-9]+", cleaned):
        if not raw_tok or raw_tok.isdigit():
            continue
        if len(raw_tok) >= 8 and all(c in "0123456789abcdef" for c in raw_tok):
            continue
        m = re.fullmatch(r"([a-z]+?)(\d*)", raw_tok)
        if not m:
            continue
        alpha, digits = m.group(1), m.group(2)
        if len(alpha) < 3 or alpha in NAME_STOPWORDS:
            continue
        roots.add(alpha)
        if digits:
            numbered.add(f"{alpha}#{int(digits)}")

    return roots, numbered, dates


def name_affinity_from_features(
    a_feats: Tuple[set[str], set[str], set[str]],
    v_feats: Tuple[set[str], set[str], set[str]],
) -> Tuple[float, float]:
    """
    Return (centered_adjustment, raw_adjustment) between an album and a video:
      - Exact YYYY-MM-DD date or exact <model>#<episode> overlap: (+0.08, +0.03)
      - Shared model/title alphabetic root: (+0.06, +0.02)
      - Explicit 1..2-token slug on both sides with zero root/prefix overlap
        (e.g. 'monika6' vs 'priora-14'): (-0.05, 0.0)
      - Opaque codes / hex IDs / numeric folders: (0.0, 0.0)
    """
    a_roots, a_num, a_dates = a_feats
    v_roots, v_num, v_dates = v_feats

    if (a_dates and v_dates and (a_dates & v_dates)) or (a_num and v_num and (a_num & v_num)):
        return (0.08, 0.03)

    if a_roots and v_roots:
        if a_roots & v_roots:
            return (0.06, 0.02)
        for ar in a_roots:
            for vr in v_roots:
                if len(ar) >= 4 and len(vr) >= 4 and (ar.startswith(vr) or vr.startswith(ar)):
                    return (0.05, 0.015)
        if 1 <= len(a_roots) <= 2 and 1 <= len(v_roots) <= 2:
            return (-0.05, 0.0)

    return (0.0, 0.0)


def is_browser_playable(ext: str, vcodec: str, acodec: str) -> bool:
    ext_l = ext.lower()
    v_l = (vcodec or "").lower()
    a_l = (acodec or "").lower()
    return (
        ext_l in BROWSER_PLAYABLE_CONTAINERS
        and v_l in BROWSER_PLAYABLE_VCODECS
        and a_l in BROWSER_PLAYABLE_ACODECS
    )


def discover_videos(photos_root: Path, collection_filter: Optional[str] = None) -> List[Path]:
    search_root = photos_root / collection_filter if collection_filter else photos_root
    if not search_root.exists():
        return []
    found: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(search_root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext in VIDEO_EXTENSIONS:
                found.append(Path(dirpath) / fname)
    return found


def probe_video(photos_root: Path, disk_path: Path) -> Optional[VideoMeta]:
    stat = disk_path.stat()
    rel_path = normalize_rel_path(photos_root, disk_path)
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(disk_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
        info = json.loads(proc.stdout)
    except Exception as exc:
        print(f"[warn] ffprobe failed for {rel_path}: {exc}", file=sys.stderr)
        return None

    streams = info.get("streams", [])
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if vstream is None:
        return None
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = 0.0
    for candidate in (info.get("format", {}).get("duration"), vstream.get("duration")):
        if candidate is not None:
            try:
                val = float(candidate)
                if math.isfinite(val) and val > 0:
                    duration = val
                    break
            except (TypeError, ValueError):
                pass

    width = int(vstream.get("width") or 0)
    height = int(vstream.get("height") or 0)
    vcodec = str(vstream.get("codec_name") or "")
    acodec = str(astream.get("codec_name") or "") if astream else ""

    return VideoMeta(
        rel_path=rel_path,
        file_name=disk_path.name,
        collection=infer_collection(rel_path),
        file_size=int(stat.st_size),
        last_modified=float(stat.st_mtime),
        duration_seconds=duration,
        width=width,
        height=height,
        video_codec=vcodec,
        audio_codec=acodec,
        is_browser_playable=is_browser_playable(disk_path.suffix, vcodec, acodec),
    )


def extract_frames_fps(disk_path: Path, interval: float, duration: float) -> Tuple[List[float], List[bytes]]:
    vf = f"fps=1/{interval:g},scale=224:224:force_original_aspect_ratio=increase,crop=224:224"
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(disk_path),
        "-vf",
        vf,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=True, timeout=600)
    frame_bytes = 224 * 224 * 3
    raw = proc.stdout
    count = len(raw) // frame_bytes
    frames: List[bytes] = []
    timestamps: List[float] = []
    for idx in range(count):
        chunk = raw[idx * frame_bytes : (idx + 1) * frame_bytes]
        ts = round((idx + 0.5) * interval, 3)
        if duration > 0 and ts > duration:
            ts = round(max(0.0, duration - 0.1), 3)
        timestamps.append(ts)
        frames.append(chunk)

    if not frames and duration >= 0:
        single = extract_single_frame_seek(disk_path, 0.0)
        if single is not None:
            timestamps.append(0.0)
            frames.append(single)

    return timestamps, frames


def extract_single_frame_seek(disk_path: Path, ts: float) -> Optional[bytes]:
    vf = "scale=224:224:force_original_aspect_ratio=increase,crop=224:224"
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-ss",
        f"{ts:.3f}",
        "-i",
        str(disk_path),
        "-frames:v",
        "1",
        "-vf",
        vf,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=True, timeout=60)
    except Exception:
        return None
    frame_bytes = 224 * 224 * 3
    if len(proc.stdout) < frame_bytes:
        return None
    return proc.stdout[:frame_bytes]


def extract_frames_seek(
    disk_path: Path, interval: float, duration: float, workers: int = 4
) -> Tuple[List[float], List[bytes]]:
    if duration <= 0:
        single = extract_single_frame_seek(disk_path, 0.0)
        return ([0.0], [single]) if single else ([], [])

    target_ts: List[float] = []
    t = 0.0
    while t < duration:
        target_ts.append(round(t, 3))
        t += interval
    if not target_ts:
        target_ts = [0.0]

    timestamps: List[float] = []
    frames: List[bytes] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(lambda ts_val: (ts_val, extract_single_frame_seek(disk_path, ts_val)), target_ts))

    for ts_val, raw in results:
        if raw is not None:
            timestamps.append(ts_val)
            frames.append(raw)
    return timestamps, frames


def extract_video_frames(
    disk_path: Path, interval: float, duration: float, mode: str = "auto", seek_workers: int = 4
) -> Tuple[List[float], List[bytes]]:
    chosen = mode
    if chosen == "auto":
        chosen = "seek" if duration >= 900.0 and interval >= 4.0 else "fps"
    if chosen == "seek":
        ts, frames = extract_frames_seek(disk_path, interval, duration, workers=seek_workers)
        if frames:
            return ts, frames
    return extract_frames_fps(disk_path, interval, duration)


class OnnxClipEmbedder:
    """Runs clip-visual.onnx with exact ImageAnalysisService.cs preprocessing."""

    def __init__(self, model_path: Path, batch_size: int = 32):
        if np is None:
            raise RuntimeError("numpy is required for ONNX embedding inference.")
        import onnxruntime as ort  # type: ignore[import-not-found]

        sess_opts = ort.SessionOptions()
        sess_opts.intra_op_num_threads = max(1, (os.cpu_count() or 4) // 2)
        self.session = ort.InferenceSession(
            str(model_path), sess_options=sess_opts, providers=["CPUExecutionProvider"]
        )
        self.input_name = self.session.get_inputs()[0].name
        self.batch_size = max(1, batch_size)
        self._mean = np.array(CLIP_MEAN, dtype=np.float32).reshape(1, 3, 1, 1)
        self._std = np.array(CLIP_STD, dtype=np.float32).reshape(1, 3, 1, 1)

    def embed_frames(self, raw_rgb_frames: Sequence[bytes]):
        assert np is not None
        if not raw_rgb_frames:
            return np.zeros((0, CLIP_DIM), dtype=np.float32)

        outputs = []
        for start in range(0, len(raw_rgb_frames), self.batch_size):
            batch = raw_rgb_frames[start : start + self.batch_size]
            arr = np.frombuffer(b"".join(batch), dtype=np.uint8).reshape(len(batch), 224, 224, 3)
            chw = arr.transpose(0, 3, 1, 2).astype(np.float32) / 255.0
            normed = (chw - self._mean) / self._std
            raw_out = self.session.run(None, {self.input_name: normed})[0].astype(np.float32)
            norms = np.linalg.norm(raw_out, axis=1, keepdims=True)
            norms = np.where(norms > 1e-12, norms, 1.0)
            outputs.append(raw_out / norms)
        return np.vstack(outputs)


def encode_f16_vector(vec) -> bytes:
    if np is not None:
        return np.asarray(vec, dtype=np.float16).tobytes()
    return struct.pack(f"<{len(vec)}e", *vec)


def decode_f16_matrix(blobs: Sequence[bytes]):
    if np is not None:
        if not blobs:
            return np.zeros((0, CLIP_DIM), dtype=np.float32)
        arr = np.frombuffer(b"".join(blobs), dtype=np.float16).reshape(len(blobs), CLIP_DIM)
        return arr.astype(np.float32)
    return [list(struct.unpack(f"<{CLIP_DIM}e", b)) for b in blobs]


def decode_f32_vector(blob: bytes):
    if np is not None:
        return np.frombuffer(blob, dtype=np.float32).copy()
    return list(struct.unpack(f"<{CLIP_DIM}f", blob))


def init_index_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS indexed_videos (
            video_path TEXT PRIMARY KEY,
            file_name TEXT NOT NULL,
            collection TEXT NOT NULL,
            file_size INTEGER NOT NULL,
            last_modified REAL NOT NULL,
            duration_seconds REAL NOT NULL,
            width INTEGER NOT NULL,
            height INTEGER NOT NULL,
            video_codec TEXT NOT NULL,
            audio_codec TEXT NOT NULL,
            is_browser_playable INTEGER NOT NULL,
            frame_interval REAL NOT NULL,
            frame_count INTEGER NOT NULL,
            indexed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS video_frames (
            video_path TEXT NOT NULL,
            frame_index INTEGER NOT NULL,
            timestamp_seconds REAL NOT NULL,
            vector_f16 BLOB NOT NULL,
            PRIMARY KEY (video_path, frame_index),
            FOREIGN KEY (video_path) REFERENCES indexed_videos(video_path) ON DELETE CASCADE
        );
        """
    )
    conn.commit()


def index_videos_to_sidecar(
    photos_root: Path,
    index_conn: sqlite3.Connection,
    embedder,
    interval: float = 5.0,
    extract_mode: str = "auto",
    seek_workers: int = 4,
    collection_filter: Optional[str] = None,
    limit: Optional[int] = None,
) -> Tuple[int, int]:
    disk_videos = discover_videos(photos_root, collection_filter)
    if limit is not None:
        disk_videos = disk_videos[: max(0, limit)]

    existing: Dict[str, Tuple[int, float, float, int]] = {}
    for row in index_conn.execute(
        "SELECT video_path, file_size, last_modified, frame_interval, frame_count FROM indexed_videos"
    ):
        existing[row[0]] = (int(row[1]), float(row[2]), float(row[3]), int(row[4]))

    indexed_count = 0
    skipped_count = 0
    seen_paths: set[str] = set()

    for idx, disk_path in enumerate(disk_videos, start=1):
        rel_path = normalize_rel_path(photos_root, disk_path)
        seen_paths.add(rel_path)
        stat = disk_path.stat()
        prev = existing.get(rel_path)
        if (
            prev is not None
            and prev[0] == int(stat.st_size)
            and abs(prev[1] - float(stat.st_mtime)) < 1.0
            and abs(prev[2] - interval) < 1e-6
            and prev[3] > 0
        ):
            skipped_count += 1
            continue

        t0 = time.monotonic()
        meta = probe_video(photos_root, disk_path)
        if meta is None:
            continue

        try:
            timestamps, raw_frames = extract_video_frames(
                disk_path, interval=interval, duration=meta.duration_seconds, mode=extract_mode, seek_workers=seek_workers
            )
        except Exception as exc:
            print(f"[warn] ffmpeg failed for {rel_path}: {exc}", file=sys.stderr)
            continue

        if not raw_frames:
            print(f"[warn] 0 frames extracted for {rel_path}", file=sys.stderr)
            continue

        vectors = embedder.embed_frames(raw_frames)
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        with index_conn:
            index_conn.execute("DELETE FROM video_frames WHERE video_path = ?", (rel_path,))
            index_conn.execute(
                """
                INSERT OR REPLACE INTO indexed_videos (
                    video_path, file_name, collection, file_size, last_modified,
                    duration_seconds, width, height, video_codec, audio_codec,
                    is_browser_playable, frame_interval, frame_count, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    meta.rel_path,
                    meta.file_name,
                    meta.collection,
                    meta.file_size,
                    meta.last_modified,
                    meta.duration_seconds,
                    meta.width,
                    meta.height,
                    meta.video_codec,
                    meta.audio_codec,
                    1 if meta.is_browser_playable else 0,
                    interval,
                    len(timestamps),
                    now,
                ),
            )
            index_conn.executemany(
                "INSERT INTO video_frames (video_path, frame_index, timestamp_seconds, vector_f16) VALUES (?, ?, ?, ?)",
                [
                    (rel_path, frame_idx, timestamps[frame_idx], encode_f16_vector(vectors[frame_idx]))
                    for frame_idx in range(len(timestamps))
                ],
            )
        indexed_count += 1
        elapsed = time.monotonic() - t0
        print(
            f"[{idx}/{len(disk_videos)}] Indexed {rel_path} "
            f"({len(timestamps)} frames, {meta.duration_seconds:.1f}s) in {elapsed:.1f}s"
        )

    if collection_filter is None and limit is None:
        stale = [path for path in existing if path not in seen_paths]
        if stale:
            with index_conn:
                index_conn.executemany("DELETE FROM video_frames WHERE video_path = ?", [(p,) for p in stale])
                index_conn.executemany("DELETE FROM indexed_videos WHERE video_path = ?", [(p,) for p in stale])

    return indexed_count, skipped_count


def load_indexed_videos(index_conn: sqlite3.Connection):
    videos: Dict[str, VideoMeta] = {}
    frames_by_video: Dict[str, Tuple[List[float], object]] = {}

    for row in index_conn.execute(
        """
        SELECT video_path, file_name, collection, file_size, last_modified,
               duration_seconds, width, height, video_codec, audio_codec, is_browser_playable
        FROM indexed_videos
        ORDER BY video_path
        """
    ).fetchall():
        meta = VideoMeta(
            rel_path=row[0],
            file_name=row[1],
            collection=row[2],
            file_size=int(row[3]),
            last_modified=float(row[4]),
            duration_seconds=float(row[5]),
            width=int(row[6]),
            height=int(row[7]),
            video_codec=row[8],
            audio_codec=row[9],
            is_browser_playable=bool(row[10]),
        )
        videos[meta.rel_path] = meta

    grouped_ts: Dict[str, List[float]] = {}
    grouped_blobs: Dict[str, List[bytes]] = {}
    for video_path, ts, blob in index_conn.execute(
        "SELECT video_path, timestamp_seconds, vector_f16 FROM video_frames ORDER BY video_path, frame_index"
    ):
        grouped_ts.setdefault(video_path, []).append(float(ts))
        grouped_blobs.setdefault(video_path, []).append(blob)

    for video_path, blobs in grouped_blobs.items():
        if video_path not in videos:
            continue
        frames_by_video[video_path] = (grouped_ts[video_path], decode_f16_matrix(blobs))

    return videos, frames_by_video


def load_photos_by_album(app_conn: sqlite3.Connection) -> Dict[str, List[PhotoRecord]]:
    albums: Dict[str, List[PhotoRecord]] = {}
    cursor = app_conn.execute(
        "SELECT Id, FilePath, AlbumId, FeatureVector FROM Photos WHERE FeatureVector IS NOT NULL ORDER BY AlbumId, FilePath"
    )
    for photo_id, file_path, album_id, blob in cursor:
        if not blob or len(blob) != CLIP_DIM * 4:
            continue
        albums.setdefault(album_id, []).append(
            PhotoRecord(
                photo_id=int(photo_id),
                file_path=file_path,
                album_id=album_id,
                vector=decode_f32_vector(blob),
            )
        )
    return albums


def paired_video_prefixes(album_id: str, collection_pairs: Sequence[Tuple[str, str]]) -> List[str]:
    prefixes = []
    for photo_prefix, video_prefix in collection_pairs:
        if album_id == photo_prefix or album_id.startswith(photo_prefix + "/"):
            prefixes.append(video_prefix)
    return prefixes


def _l2_normalize_1d(vec: Sequence[float]) -> List[float]:
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm <= 1e-12:
        return [float(x) for x in vec]
    return [float(x) / norm for x in vec]


def _mean_unit_vec_py(vecs: Sequence[Sequence[float]]) -> List[float]:
    dim = len(vecs[0])
    acc = [0.0] * dim
    for v in vecs:
        for d in range(dim):
            acc[d] += float(v[d])
    return _l2_normalize_1d(acc)


def _dot_py(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(float(x) * float(y) for x, y in zip(a, b))


def _l2_normalize_np(arr):
    assert np is not None
    arr = np.asarray(arr, dtype=np.float32)
    if arr.ndim == 1:
        n = float(np.linalg.norm(arr))
        return arr / n if n > 1e-12 else arr
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    return np.divide(arr, np.maximum(norms, 1e-12))


def _compute_segment_starts(n_frames: int) -> List[int]:
    if n_frames < SEGMENT_MIN_FRAMES:
        return []
    starts = list(range(0, n_frames - SEGMENT_WINDOW_FRAMES + 1, SEGMENT_STRIDE_FRAMES))
    tail_start = n_frames - SEGMENT_WINDOW_FRAMES
    if not starts or starts[-1] != tail_start:
        starts.append(tail_start)
    return starts


def _deduplicate_pool_videos(
    pool_vids: Sequence[str],
    videos: Dict[str, VideoMeta],
    raw_means: List[List[float]],
    dup_sim_threshold: float = 0.993,
) -> List[int]:
    """
    Filter out near-identical twin encodes of the same shoot (e.g. .avi + -1080.mp4)
    so both Top-2 video slots are not wasted on duplicate encodes and browser-playable
    MP4 is preferred over legacy AVI.
    """
    n = len(pool_vids)
    keep = [True] * n
    for i in range(n):
        if not keep[i]:
            continue
        mi = raw_means[i]
        meta_i = videos[pool_vids[i]]
        for j in range(i + 1, n):
            if not keep[j]:
                continue
            sim = _dot_py(mi, raw_means[j])
            if sim < dup_sim_threshold:
                continue
            meta_j = videos[pool_vids[j]]
            max_dur = max(meta_i.duration_seconds, meta_j.duration_seconds)
            if max_dur > 0 and abs(meta_i.duration_seconds - meta_j.duration_seconds) / max_dur > 0.08:
                continue
            key_i = (meta_i.is_browser_playable, meta_i.width * meta_i.height, len(meta_i.file_name))
            key_j = (meta_j.is_browser_playable, meta_j.width * meta_j.height, len(meta_j.file_name))
            if key_j > key_i:
                keep[i] = False
                break
            else:
                keep[j] = False
    return [idx for idx, k in enumerate(keep) if k]


def compute_matches(
    albums: Dict[str, List[PhotoRecord]],
    videos: Dict[str, VideoMeta],
    frames_by_video: Dict[str, Tuple[List[float], object]],
    collection_pairs: Sequence[Tuple[str, str]] = DEFAULT_COLLECTION_PAIRS,
    min_similarity: float = 0.74,
    min_confidence: float = 0.78,
    album_vote_threshold: float = 0.79,
    album_min_avg_sim: float = 0.83,
    min_centered_sim: float = 0.57,
    clip_half_window: float = 15.0,
    max_candidates: int = 2,
    paired_only: bool = False,
    enable_multi_tier: bool = True,
    shortlist_k: int = 24,  # kept for CLI backwards compatibility
) -> Tuple[List[AlbumLinkCandidate], List[PhotoMatchCandidate]]:
    """
    Calibrated two-stage mean-vector matching algorithm with 4-tier classification:
      1. Video Representation:
         Each video's feature vector is the L2-normalized mean of its keyframe
         vectors (plus 3-minute sliding-window segment mean vectors for multi-scene
         videos >= 4 min). Within pools of >= 5 videos and >= 5 albums, we also
         compute modality-centered mean vectors (subtracting the collection's mean
         photo vector / mean video vector) to strip shared category bias.
      2. Stage 1 — Top-K (default <= 2) Video Selection:
         Find at most `max_candidates` (default 2) candidate videos using
         mean-vector similarity + model/date stem affinity, classified into:
           - Blue   (Confidence [0.80, 0.99]): exact calibrated high-precision gates
             (`c_sim+adj >= min_centered_sim`, `r_sim+adj >= album_min_avg_sim`, `p80 >= album_vote_threshold`)
           - Yellow (Confidence [0.60, 0.79]): medium-confidence gates
             (`c_sim+adj >= min_centered_sim - 0.12`, `r_sim+adj >= album_min_avg_sim - 0.05`, `p80 >= album_vote_threshold - 0.05`)
           - Red    (Confidence [0.40, 0.59]): weak / long-shot gates
             (`c_sim+adj >= min_centered_sim - 0.23`, `r_sim+adj >= album_min_avg_sim - 0.10`, `p80 >= album_vote_threshold - 0.10`)
           - Hidden (0 DB rows -> no button): anything worse than Red.
      3. Stage 2 — Keyframe Localization ONLY within Selected Videos:
         For each photo, search keyframes strictly inside its <= 2 selected videos
         (with +-60s neighbor temporal smoothing for coherent albums).
    """
    del shortlist_k
    video_paths = sorted(vp for vp in frames_by_video.keys() if frames_by_video[vp][0])
    if not video_paths or not albums:
        return [], []

    top_k_videos = max(1, min(int(max_candidates), 2))
    t_start = time.monotonic()

    # Yellow & Red thresholds derived directly from the calibrated Blue anchor parameters
    yellow_raw_gate = album_min_avg_sim - 0.05
    yellow_cen_gate = min_centered_sim - 0.12
    yellow_vote_gate = album_vote_threshold - 0.05
    yellow_photo_fsim = min_similarity - 0.06  # 0.68 when Blue is 0.74

    red_raw_gate = album_min_avg_sim - 0.10
    red_cen_gate = min_centered_sim - 0.23
    red_vote_gate = album_vote_threshold - 0.10
    red_photo_fsim = min_similarity - 0.12  # 0.62 when Blue is 0.74

    floor_raw_gate = red_raw_gate if enable_multi_tier else album_min_avg_sim
    floor_cen_gate = red_cen_gate if enable_multi_tier else min_centered_sim
    floor_photo_fsim = red_photo_fsim if enable_multi_tier else min_similarity

    frame_mats_np: Dict[str, object] = {}
    frame_lists_py: Dict[str, List[List[float]]] = {}
    video_raw_mean_py: Dict[str, List[float]] = {}
    video_seg_means_np: Dict[str, object] = {}
    video_seg_means_py: Dict[str, List[List[float]]] = {}
    video_name_feats: Dict[str, Tuple[set[str], set[str], set[str]]] = {}

    for vp in video_paths:
        ts_list, fmat = frames_by_video[vp]
        if not ts_list:
            continue
        video_name_feats[vp] = extract_name_features(vp)
        seg_starts = _compute_segment_starts(len(ts_list))
        if np is not None:
            mat = _l2_normalize_np(fmat)
            frame_mats_np[vp] = np.ascontiguousarray(mat, dtype=np.float32)
            mvec = _l2_normalize_np(mat.mean(axis=0))
            video_raw_mean_py[vp] = mvec.tolist()
            if seg_starts:
                seg_stack = np.vstack([mat[s : s + SEGMENT_WINDOW_FRAMES].mean(axis=0) for s in seg_starts])
                video_seg_means_np[vp] = np.ascontiguousarray(_l2_normalize_np(seg_stack), dtype=np.float32)
        else:
            vecs = [_l2_normalize_1d(row) for row in fmat]
            frame_lists_py[vp] = vecs
            video_raw_mean_py[vp] = _mean_unit_vec_py(vecs)
            if seg_starts:
                video_seg_means_py[vp] = [
                    _mean_unit_vec_py(vecs[s : s + SEGMENT_WINDOW_FRAMES]) for s in seg_starts
                ]

    albums_by_pool: Dict[Tuple[str, ...], List[Tuple[str, List[PhotoRecord]]]] = {}
    for album_id, photos in albums.items():
        if not photos:
            continue
        paired_prefixes = tuple(paired_video_prefixes(album_id, collection_pairs))
        if paired_prefixes:
            pool_key = paired_prefixes
        else:
            if paired_only:
                continue
            pool_key = ("__all__",)
        albums_by_pool.setdefault(pool_key, []).append((album_id, photos))

    album_links: List[AlbumLinkCandidate] = []
    photo_matches: List[PhotoMatchCandidate] = []
    evaluated_albums = 0

    for pool_key, pool_albums in albums_by_pool.items():
        if pool_key == ("__all__",):
            raw_pool_vids = video_paths
        else:
            raw_pool_vids = [
                vp for vp in video_paths if any(vp == pref or vp.startswith(pref + "/") for pref in pool_key)
            ]
        if not raw_pool_vids:
            continue

        raw_means_for_pool = [video_raw_mean_py[vp] for vp in raw_pool_vids]
        kept_indices = _deduplicate_pool_videos(raw_pool_vids, videos, raw_means_for_pool)
        pool_vids = [raw_pool_vids[i] for i in kept_indices]
        n_vids = len(pool_vids)
        v_raw_list = [video_raw_mean_py[vp] for vp in pool_vids]
        pool_v_feats = [video_name_feats[vp] for vp in pool_vids]

        album_entries = []
        for album_id, photos in pool_albums:
            is_loose = album_id in LOOSE_PHOTO_ROOTS or len(photos) < 3
            a_feats = extract_name_features(album_id)
            if np is not None:
                pmat = np.ascontiguousarray(_l2_normalize_np([p.vector for p in photos]), dtype=np.float32)
                amean = _l2_normalize_np(pmat.mean(axis=0))
                album_entries.append((album_id, photos, is_loose, pmat, amean, a_feats))
            else:
                pvecs = [_l2_normalize_1d(p.vector) for p in photos]
                amean_py = _mean_unit_vec_py(pvecs)
                album_entries.append((album_id, photos, is_loose, pvecs, amean_py, a_feats))

        use_centering = n_vids >= 5 and len(album_entries) >= 5

        # Build contiguous segment matrix for this pool so segment mean scoring is a single BLAS call
        seg_owner_indices: List[int] = []
        if np is not None:
            v_raw_mat = np.ascontiguousarray(np.asarray(v_raw_list, dtype=np.float32))
            v_center = v_raw_mat.mean(axis=0)
            a_raw_mat = np.vstack([e[4] for e in album_entries])
            a_center = a_raw_mat.mean(axis=0)
            if use_centering:
                v_cen_mat = np.ascontiguousarray(_l2_normalize_np(v_raw_mat - v_center), dtype=np.float32)
            else:
                v_cen_mat = v_raw_mat

            seg_blocks = []
            for v_idx, vp in enumerate(pool_vids):
                s_mat = video_seg_means_np.get(vp)
                if s_mat is not None:
                    seg_blocks.append(s_mat)
                    seg_owner_indices.extend([v_idx] * s_mat.shape[0])
            if seg_blocks:
                pool_seg_raw_mat = np.ascontiguousarray(np.vstack(seg_blocks), dtype=np.float32)
                pool_seg_cen_mat = (
                    np.ascontiguousarray(_l2_normalize_np(pool_seg_raw_mat - v_center), dtype=np.float32)
                    if use_centering
                    else pool_seg_raw_mat
                )
                seg_owners_np = np.asarray(seg_owner_indices, dtype=np.int32)
            else:
                pool_seg_raw_mat = None
                pool_seg_cen_mat = None
                seg_owners_np = None
        else:
            v_center_py = [sum(v[d] for v in v_raw_list) / n_vids for d in range(CLIP_DIM)]
            a_center_py = [
                sum(e[4][d] for e in album_entries) / len(album_entries) for d in range(CLIP_DIM)
            ]
            if use_centering:
                v_cen_list = [
                    _l2_normalize_1d([v[d] - v_center_py[d] for d in range(CLIP_DIM)]) for v in v_raw_list
                ]
            else:
                v_cen_list = v_raw_list

            pool_seg_raw_py: List[List[float]] = []
            pool_seg_cen_py: List[List[float]] = []
            for v_idx, vp in enumerate(pool_vids):
                s_list = video_seg_means_py.get(vp, [])
                for s_vec in s_list:
                    pool_seg_raw_py.append(s_vec)
                    if use_centering:
                        pool_seg_cen_py.append(
                            _l2_normalize_1d([s_vec[d] - v_center_py[d] for d in range(CLIP_DIM)])
                        )
                    else:
                        pool_seg_cen_py.append(s_vec)
                    seg_owner_indices.append(v_idx)

        for album_id, photos, is_loose, p_data, a_mean, a_feats in album_entries:
            evaluated_albums += 1
            n_photos = len(photos)

            # -----------------------------------------------------------------
            # CASE A: Coherent Album (>= 3 photos and not a loose-photo root)
            # Step 1: Use Album Mean Vector <-> Video Mean Vector to pick <= 2 videos
            # Step 2: Search keyframes ONLY within those <= 2 videos
            # -----------------------------------------------------------------
            if not is_loose:
                if np is not None:
                    whole_raw = v_raw_mat @ a_mean
                    if use_centering:
                        a_cen = _l2_normalize_np(a_mean - a_center)
                        whole_cen = v_cen_mat @ a_cen
                    else:
                        a_cen = a_mean
                        whole_cen = whole_raw

                    eff_raw = whole_raw.copy()
                    eff_cen = whole_cen.copy()
                    if pool_seg_raw_mat is not None and seg_owners_np is not None:
                        seg_r = pool_seg_raw_mat @ a_mean
                        best_seg_r = np.full(n_vids, -2.0, dtype=np.float32)
                        np.maximum.at(best_seg_r, seg_owners_np, seg_r)
                        has_seg = best_seg_r > -1.5
                        eff_raw = np.where(has_seg, np.maximum(whole_raw, 0.35 * whole_raw + 0.65 * best_seg_r), whole_raw)
                        if use_centering and pool_seg_cen_mat is not None:
                            seg_c = pool_seg_cen_mat @ a_cen
                            best_seg_c = np.full(n_vids, -2.0, dtype=np.float32)
                            np.maximum.at(best_seg_c, seg_owners_np, seg_c)
                            eff_cen = np.where(has_seg, np.maximum(whole_cen, 0.35 * whole_cen + 0.65 * best_seg_c), whole_cen)
                        else:
                            eff_cen = eff_raw
                    raw_sims = eff_raw.tolist()
                    cen_sims = eff_cen.tolist()
                else:
                    whole_raw_py = [_dot_py(vm, a_mean) for vm in v_raw_list]
                    if use_centering:
                        a_cen_py = _l2_normalize_1d([a_mean[d] - a_center_py[d] for d in range(CLIP_DIM)])
                        whole_cen_py = [_dot_py(vc, a_cen_py) for vc in v_cen_list]
                    else:
                        a_cen_py = a_mean
                        whole_cen_py = list(whole_raw_py)

                    raw_sims = list(whole_raw_py)
                    cen_sims = list(whole_cen_py)
                    if seg_owner_indices:
                        best_sr: Dict[int, float] = {}
                        best_sc: Dict[int, float] = {}
                        for s_idx, owner in enumerate(seg_owner_indices):
                            sr = _dot_py(pool_seg_raw_py[s_idx], a_mean)
                            if sr > best_sr.get(owner, -2.0):
                                best_sr[owner] = sr
                            sc = _dot_py(pool_seg_cen_py[s_idx], a_cen_py) if use_centering else sr
                            if sc > best_sc.get(owner, -2.0):
                                best_sc[owner] = sc
                        for owner, sr in best_sr.items():
                            raw_sims[owner] = max(whole_raw_py[owner], 0.35 * whole_raw_py[owner] + 0.65 * sr)
                            cen_sims[owner] = (
                                max(whole_cen_py[owner], 0.35 * whole_cen_py[owner] + 0.65 * best_sc[owner])
                                if use_centering
                                else raw_sims[owner]
                            )

                scored_vids: List[Tuple[float, float, float, float, float, int]] = []
                for v_idx in range(n_vids):
                    r_sim = float(raw_sims[v_idx])
                    c_sim = float(cen_sims[v_idx])
                    cen_adj, raw_adj = name_affinity_from_features(a_feats, pool_v_feats[v_idx])
                    rank_score = (c_sim + cen_adj) if use_centering else (r_sim + raw_adj)
                    scored_vids.append((rank_score, c_sim, r_sim, cen_adj, raw_adj, v_idx))

                scored_vids.sort(key=lambda x: (-x[0], -x[2], pool_vids[x[5]]))

                # Evaluate ONLY the top-4 mean-vector candidates to select <= 2 verified videos
                # Tuple: (vp, album_tier, raw_album_conf, encoded_album_conf, per_photo)
                selected_videos: List[Tuple[str, str, float, float, List[Tuple[float, float, List[Tuple[float, float]]]]]] = []
                best_rank_score = scored_vids[0][0] if scored_vids else -1.0

                for rank_score, c_sim, r_sim, cen_adj, raw_adj, v_idx in scored_vids[: min(4, n_vids)]:
                    if len(selected_videos) >= top_k_videos:
                        break
                    vp = pool_vids[v_idx]
                    eff_r = r_sim + raw_adj
                    eff_c = c_sim + cen_adj

                    # Stage-1 floor gates (below Red -> 0 matches, no button displayed!)
                    if eff_r < floor_raw_gate:
                        continue
                    if use_centering and eff_c < floor_cen_gate:
                        continue
                    if selected_videos and rank_score < best_rank_score - (0.12 if use_centering else 0.045):
                        continue

                    timestamps = frames_by_video[vp][0]
                    n_frames = len(timestamps)
                    k_peaks = min(5, n_frames)
                    per_photo: List[Tuple[float, float, List[Tuple[float, float]]]] = []

                    if np is not None:
                        sim_mat = p_data @ frame_mats_np[vp].T  # (N_photos, N_frames)
                        best_indices = np.argmax(sim_mat, axis=1)
                        best_sims = sim_mat[np.arange(n_photos), best_indices]
                        p80_frame_sim = float(np.percentile(best_sims, 80))

                        blue_cnt = int((best_sims >= album_vote_threshold).sum())
                        yellow_cnt = int((best_sims >= yellow_vote_gate).sum())
                        red_cnt = int((best_sims >= red_vote_gate).sum())

                        blue_avg = float(best_sims[best_sims >= album_vote_threshold].mean()) if blue_cnt > 0 else 0.0
                        yellow_avg = float(best_sims[best_sims >= yellow_vote_gate].mean()) if yellow_cnt > 0 else 0.0
                        red_avg = float(best_sims[best_sims >= red_vote_gate].mean()) if red_cnt > 0 else 0.0
                    else:
                        f_vecs = frame_lists_py[vp]
                        best_list: List[float] = []
                        for p_vec in p_data:
                            row = [_dot_py(p_vec, fv) for fv in f_vecs]
                            indexed = sorted(enumerate(row), key=lambda x: x[1], reverse=True)[:k_peaks]
                            peaks = [(float(s), float(timestamps[i])) for i, s in indexed]
                            best_list.append(peaks[0][0])
                            per_photo.append((peaks[0][0], peaks[0][1], peaks))
                        s_sorted = sorted(best_list)
                        p80_frame_sim = s_sorted[min(n_photos - 1, int(n_photos * 0.8))]

                        above_blue = [s for s in best_list if s >= album_vote_threshold]
                        above_yellow = [s for s in best_list if s >= yellow_vote_gate]
                        above_red = [s for s in best_list if s >= red_vote_gate]

                        blue_cnt = len(above_blue)
                        yellow_cnt = len(above_yellow)
                        red_cnt = len(above_red)

                        blue_avg = (sum(above_blue) / blue_cnt) if blue_cnt > 0 else 0.0
                        yellow_avg = (sum(above_yellow) / yellow_cnt) if yellow_cnt > 0 else 0.0
                        red_avg = (sum(above_red) / red_cnt) if red_cnt > 0 else 0.0

                    # Classify album-video link into Blue (exact v2 standard), Yellow, Red, or None
                    album_tier: Optional[str] = None
                    above_count = 0
                    avg_best_fsim = 0.0
                    raw_album_conf = 0.0

                    min_blue_votes = max(2 if np is not None else 1, int(math.ceil(n_photos * 0.25)))
                    if (
                        eff_r >= album_min_avg_sim
                        and (not use_centering or eff_c >= min_centered_sim)
                        and p80_frame_sim >= album_vote_threshold
                        and blue_cnt >= min_blue_votes
                    ):
                        cand_conf = min(0.99, 0.45 * r_sim + 0.55 * blue_avg + max(0.0, raw_adj))
                        if cand_conf >= min_confidence:
                            album_tier = TIER_BLUE
                            above_count = blue_cnt
                            avg_best_fsim = blue_avg
                            raw_album_conf = cand_conf

                    if album_tier is None and enable_multi_tier:
                        min_yellow_votes = max(2 if n_photos >= 2 else 1, int(math.ceil(n_photos * 0.20)))
                        min_red_votes = max(1, int(math.ceil(n_photos * 0.15)))
                        if (
                            eff_r >= yellow_raw_gate
                            and (not use_centering or eff_c >= yellow_cen_gate)
                            and p80_frame_sim >= yellow_vote_gate
                            and yellow_cnt >= min_yellow_votes
                        ):
                            cand_conf = min(0.99, 0.45 * r_sim + 0.55 * yellow_avg + max(0.0, raw_adj))
                            if cand_conf >= (min_confidence - 0.07):
                                album_tier = TIER_YELLOW
                                above_count = yellow_cnt
                                avg_best_fsim = yellow_avg
                                raw_album_conf = cand_conf
                        elif (
                            eff_r >= red_raw_gate
                            and (not use_centering or eff_c >= red_cen_gate)
                            and p80_frame_sim >= red_vote_gate
                            and red_cnt >= min_red_votes
                        ):
                            cand_conf = min(0.99, 0.45 * r_sim + 0.55 * red_avg + max(0.0, raw_adj))
                            if cand_conf >= (min_confidence - 0.14):
                                album_tier = TIER_RED
                                above_count = red_cnt
                                avg_best_fsim = red_avg
                                raw_album_conf = cand_conf

                    if album_tier is None:
                        continue

                    if np is not None:
                        for p_idx in range(n_photos):
                            row = sim_mat[p_idx]
                            if k_peaks == n_frames:
                                top_f = np.argsort(-row)
                            else:
                                part = np.argpartition(-row, k_peaks - 1)[:k_peaks]
                                top_f = part[np.argsort(-row[part])]
                            peaks = [(float(row[i]), float(timestamps[i])) for i in top_f]
                            per_photo.append((peaks[0][0], peaks[0][1], peaks))

                    encoded_album_conf = encode_tier_confidence(album_tier, raw_album_conf)
                    selected_videos.append((vp, album_tier, raw_album_conf, encoded_album_conf, per_photo))
                    album_links.append(
                        AlbumLinkCandidate(
                            album_id=album_id,
                            video_path=vp,
                            confidence=round(encoded_album_conf, 4),
                            matched_photo_count=above_count,
                            total_photo_count=n_photos,
                            average_similarity=round(avg_best_fsim, 4),
                        )
                    )

                if not selected_videos:
                    continue

                # Step 2: Locate best keyframe per photo STRICTLY inside `selected_videos` (<= 2 videos)
                smoothed_ts: Dict[Tuple[int, str], Tuple[float, float]] = {}
                for vp, album_tier, _, _, per_photo in selected_videos:
                    anchor_fsim = (
                        min_similarity
                        if album_tier == TIER_BLUE
                        else (yellow_photo_fsim if album_tier == TIER_YELLOW else red_photo_fsim)
                    )
                    raw_best = [per_photo[i][1] if per_photo[i][0] >= anchor_fsim else None for i in range(n_photos)]
                    for i in range(n_photos):
                        best_sim, best_ts, peaks = per_photo[i]
                        chosen_sim, chosen_ts = best_sim, best_ts
                        neighbor_ts = [
                            raw_best[j]
                            for j in range(max(0, i - 2), min(n_photos, i + 3))
                            if j != i and raw_best[j] is not None
                        ]
                        if len(neighbor_ts) >= 2:
                            neighbor_ts.sort()
                            median_t = neighbor_ts[len(neighbor_ts) // 2]
                            for cand_sim, cand_ts in peaks:
                                if abs(cand_ts - median_t) <= 60.0 and cand_sim >= best_sim - 0.035:
                                    chosen_sim, chosen_ts = cand_sim, cand_ts
                                    break
                        smoothed_ts[(i, vp)] = (chosen_sim, chosen_ts)

                for i, photo in enumerate(photos):
                    p_cands: List[Tuple[int, float, float, float, str]] = []
                    for vp, album_tier, raw_album_conf, _, _ in selected_videos:
                        f_sim, ts = smoothed_ts[(i, vp)]
                        if f_sim < floor_photo_fsim:
                            continue

                        raw_photo_conf = min(0.99, 0.65 * f_sim + 0.35 * raw_album_conf)
                        photo_tier: Optional[str] = None

                        if (
                            album_tier == TIER_BLUE
                            and f_sim >= min_similarity
                            and raw_photo_conf >= min_confidence
                        ):
                            photo_tier = TIER_BLUE
                        elif enable_multi_tier:
                            if (
                                TIER_RANK[album_tier] >= TIER_RANK[TIER_YELLOW]
                                and f_sim >= yellow_photo_fsim
                                and raw_photo_conf >= (min_confidence - 0.09)
                            ):
                                photo_tier = TIER_YELLOW
                            elif f_sim >= red_photo_fsim and raw_photo_conf >= (min_confidence - 0.16):
                                photo_tier = TIER_RED

                        if photo_tier is None:
                            continue

                        encoded_conf = encode_tier_confidence(photo_tier, raw_photo_conf)
                        p_cands.append((TIER_RANK[photo_tier], encoded_conf, f_sim, ts, vp))

                    p_cands.sort(key=lambda c: (-c[0], -c[1], -c[2], c[4]))
                    for rank_idx, (_, conf, f_sim, ts, vp) in enumerate(p_cands[:top_k_videos], start=1):
                        duration = videos[vp].duration_seconds
                        clip_start = max(0.0, ts - clip_half_window)
                        clip_end = min(duration, ts + clip_half_window) if duration > 0 else ts + clip_half_window
                        if clip_end <= clip_start and duration > 0:
                            clip_start = max(0.0, duration - clip_half_window * 2)
                            clip_end = duration
                        photo_matches.append(
                            PhotoMatchCandidate(
                                photo_id=photo.photo_id,
                                video_path=vp,
                                rank=rank_idx,
                                timestamp_seconds=round(ts, 2),
                                clip_start_seconds=round(clip_start, 2),
                                clip_end_seconds=round(clip_end, 2),
                                frame_similarity=round(f_sim, 4),
                                confidence=round(conf, 4),
                            )
                        )

            # -----------------------------------------------------------------
            # CASE B: Loose-photo folder or tiny album (< 3 photos)
            # Step 1: Per-photo vector <-> Video Mean Vector picks top <= 2 videos
            # Step 2: Search keyframes ONLY within those <= 2 videos
            # -----------------------------------------------------------------
            else:
                loose_blue_raw = album_min_avg_sim - 0.03
                loose_blue_cen = min_centered_sim - 0.04
                loose_blue_fsim = max(min_similarity, 0.80)
                loose_blue_conf = max(min_confidence, 0.80)

                loose_yellow_raw = album_min_avg_sim - 0.08
                loose_yellow_cen = min_centered_sim - 0.14
                loose_yellow_fsim = max(yellow_photo_fsim, 0.73)

                loose_red_raw = album_min_avg_sim - 0.13
                loose_red_cen = min_centered_sim - 0.24
                loose_red_fsim = max(red_photo_fsim, 0.67)

                loose_floor_raw = loose_red_raw if enable_multi_tier else loose_blue_raw
                loose_floor_cen = loose_red_cen if enable_multi_tier else loose_blue_cen

                album_vid_hits: Dict[str, List[Tuple[float, float]]] = {}
                for i, photo in enumerate(photos):
                    if np is not None:
                        p_vec = p_data[i]
                        r_sims = (v_raw_mat @ p_vec).tolist()
                        if use_centering:
                            p_cen = _l2_normalize_np(p_vec - a_center)
                            c_sims = (v_cen_mat @ p_cen).tolist()
                        else:
                            c_sims = r_sims
                    else:
                        p_vec = p_data[i]
                        r_sims = [_dot_py(vm, p_vec) for vm in v_raw_list]
                        if use_centering:
                            p_cen_py = _l2_normalize_1d([p_vec[d] - a_center_py[d] for d in range(CLIP_DIM)])
                            c_sims = [_dot_py(vc, p_cen_py) for vc in v_cen_list]
                        else:
                            c_sims = r_sims

                    order = sorted(
                        range(n_vids),
                        key=lambda idx: -(c_sims[idx] if use_centering else r_sims[idx]),
                    )
                    top2_indices = [
                        idx
                        for idx in order[:top_k_videos]
                        if r_sims[idx] >= loose_floor_raw
                        and (not use_centering or c_sims[idx] >= loose_floor_cen)
                    ]
                    if not top2_indices:
                        continue

                    p_cands_loose: List[Tuple[int, float, float, float, str]] = []
                    for idx in top2_indices:
                        vp = pool_vids[idx]
                        r_val = float(r_sims[idx])
                        c_val = float(c_sims[idx])
                        timestamps = frames_by_video[vp][0]
                        if np is not None:
                            f_row = frame_mats_np[vp] @ p_data[i]
                            best_f_idx = int(np.argmax(f_row))
                            f_sim = float(f_row[best_f_idx])
                        else:
                            f_row_py = [_dot_py(p_data[i], fv) for fv in frame_lists_py[vp]]
                            best_f_idx = max(range(len(f_row_py)), key=lambda k: f_row_py[k])
                            f_sim = float(f_row_py[best_f_idx])

                        raw_conf = min(0.99, 0.75 * f_sim + 0.25 * r_val)
                        p_tier: Optional[str] = None
                        if (
                            r_val >= loose_blue_raw
                            and (not use_centering or c_val >= loose_blue_cen)
                            and f_sim >= loose_blue_fsim
                            and raw_conf >= loose_blue_conf
                        ):
                            p_tier = TIER_BLUE
                        elif enable_multi_tier:
                            if (
                                r_val >= loose_yellow_raw
                                and (not use_centering or c_val >= loose_yellow_cen)
                                and f_sim >= loose_yellow_fsim
                                and raw_conf >= (loose_blue_conf - 0.07)
                            ):
                                p_tier = TIER_YELLOW
                            elif (
                                r_val >= loose_red_raw
                                and (not use_centering or c_val >= loose_red_cen)
                                and f_sim >= loose_red_fsim
                                and raw_conf >= (loose_blue_conf - 0.13)
                            ):
                                p_tier = TIER_RED

                        if p_tier is None:
                            continue

                        ts = float(timestamps[best_f_idx])
                        enc_conf = encode_tier_confidence(p_tier, raw_conf)
                        p_cands_loose.append((TIER_RANK[p_tier], enc_conf, f_sim, ts, vp))

                    p_cands_loose.sort(key=lambda c: (-c[0], -c[1], -c[2], c[4]))
                    for rank_idx, (_, conf, f_sim, ts, vp) in enumerate(p_cands_loose[:top_k_videos], start=1):
                        album_vid_hits.setdefault(vp, []).append((f_sim, conf))
                        duration = videos[vp].duration_seconds
                        clip_start = max(0.0, ts - clip_half_window)
                        clip_end = min(duration, ts + clip_half_window) if duration > 0 else ts + clip_half_window
                        if clip_end <= clip_start and duration > 0:
                            clip_start = max(0.0, duration - clip_half_window * 2)
                            clip_end = duration
                        photo_matches.append(
                            PhotoMatchCandidate(
                                photo_id=photo.photo_id,
                                video_path=vp,
                                rank=rank_idx,
                                timestamp_seconds=round(ts, 2),
                                clip_start_seconds=round(clip_start, 2),
                                clip_end_seconds=round(clip_end, 2),
                                frame_similarity=round(f_sim, 4),
                                confidence=round(conf, 4),
                            )
                        )

                ranked_loose_links = []
                for vp, pairs in album_vid_hits.items():
                    avg_s = sum(p[0] for p in pairs) / len(pairs)
                    best_c = max(p[1] for p in pairs)
                    ranked_loose_links.append(
                        AlbumLinkCandidate(
                            album_id=album_id,
                            video_path=vp,
                            confidence=round(min(0.99, best_c), 4),
                            matched_photo_count=len(pairs),
                            total_photo_count=n_photos,
                            average_similarity=round(avg_s, 4),
                        )
                    )
                ranked_loose_links.sort(key=lambda item: (-item.matched_photo_count, -item.confidence, item.video_path))
                album_links.extend(ranked_loose_links[:top_k_videos])

    elapsed = time.monotonic() - t_start
    print(f"Evaluated {evaluated_albums}/{len(albums)} albums via mean-vector Top-{top_k_videos} in {elapsed:.2f}s")
    return album_links, photo_matches


def write_results_to_app_db(
    app_conn: sqlite3.Connection,
    videos: Dict[str, VideoMeta],
    frames_by_video: Dict[str, Tuple[List[float], object]],
    album_links: Sequence[AlbumLinkCandidate],
    photo_matches: Sequence[PhotoMatchCandidate],
    interval: float,
) -> Dict[str, int]:
    app_conn.execute("PRAGMA busy_timeout = 30000;")
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    with app_conn:
        video_rows = []
        for vp, meta in videos.items():
            frame_count = len(frames_by_video.get(vp, ([], []))[0])
            mtime_iso = dt.datetime.fromtimestamp(meta.last_modified, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            video_rows.append(
                (
                    meta.rel_path,
                    meta.file_name,
                    meta.collection,
                    meta.file_size,
                    mtime_iso,
                    meta.duration_seconds,
                    meta.width,
                    meta.height,
                    meta.video_codec,
                    meta.audio_codec,
                    1 if meta.is_browser_playable else 0,
                    interval,
                    frame_count,
                    now_iso,
                    now_iso,
                )
            )
        if video_rows:
            app_conn.executemany(
                """
                INSERT INTO Videos (
                    FilePath, FileName, Collection, FileSize, LastModified,
                    DurationSeconds, Width, Height, VideoCodec, AudioCodec,
                    IsBrowserPlayable, FrameIntervalSeconds, FrameCount, IndexedAt, CreatedAt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(FilePath) DO UPDATE SET
                    FileName = excluded.FileName,
                    Collection = excluded.Collection,
                    FileSize = excluded.FileSize,
                    LastModified = excluded.LastModified,
                    DurationSeconds = excluded.DurationSeconds,
                    Width = excluded.Width,
                    Height = excluded.Height,
                    VideoCodec = excluded.VideoCodec,
                    AudioCodec = excluded.AudioCodec,
                    IsBrowserPlayable = excluded.IsBrowserPlayable,
                    FrameIntervalSeconds = excluded.FrameIntervalSeconds,
                    FrameCount = excluded.FrameCount,
                    IndexedAt = excluded.IndexedAt
                """,
                video_rows,
            )

        video_id_map: Dict[str, int] = {
            row[0]: int(row[1]) for row in app_conn.execute("SELECT FilePath, Id FROM Videos").fetchall()
        }

        # Sync AlbumVideoLinks (preserve Source != 'auto')
        desired_album_pairs: set[Tuple[str, int]] = set()
        link_rows = []
        for link in album_links:
            vid = video_id_map.get(link.video_path)
            if vid is None:
                continue
            desired_album_pairs.add((link.album_id, vid))
            link_rows.append(
                (
                    link.album_id,
                    vid,
                    link.confidence,
                    link.matched_photo_count,
                    link.total_photo_count,
                    link.average_similarity,
                    now_iso,
                )
            )
        if link_rows:
            app_conn.executemany(
                """
                INSERT INTO AlbumVideoLinks (
                    AlbumId, VideoId, Confidence, MatchedPhotoCount, TotalPhotoCount,
                    AverageSimilarity, Source, UpdatedAt
                ) VALUES (?, ?, ?, ?, ?, ?, 'auto', ?)
                ON CONFLICT(AlbumId, VideoId) DO UPDATE SET
                    Confidence = excluded.Confidence,
                    MatchedPhotoCount = excluded.MatchedPhotoCount,
                    TotalPhotoCount = excluded.TotalPhotoCount,
                    AverageSimilarity = excluded.AverageSimilarity,
                    UpdatedAt = excluded.UpdatedAt
                WHERE AlbumVideoLinks.Source = 'auto'
                """,
                link_rows,
            )

        existing_auto_links = app_conn.execute(
            "SELECT Id, AlbumId, VideoId FROM AlbumVideoLinks WHERE Source = 'auto'"
        ).fetchall()
        stale_link_ids = [
            (int(row[0]),) for row in existing_auto_links if (row[1], int(row[2])) not in desired_album_pairs
        ]
        if stale_link_ids:
            app_conn.executemany("DELETE FROM AlbumVideoLinks WHERE Id = ?", stale_link_ids)

        # Sync PhotoVideoMatches (NEVER overwrite IsRejected = 1 or Source != 'auto')
        protected_photo_pairs: set[Tuple[int, int]] = {
            (int(row[0]), int(row[1]))
            for row in app_conn.execute(
                "SELECT PhotoId, VideoId FROM PhotoVideoMatches WHERE IsRejected = 1 OR Source != 'auto'"
            ).fetchall()
        }

        desired_photo_pairs: set[Tuple[int, int]] = set()
        match_rows = []
        for match in photo_matches:
            vid = video_id_map.get(match.video_path)
            if vid is None:
                continue
            pair = (match.photo_id, vid)
            desired_photo_pairs.add(pair)
            if pair in protected_photo_pairs:
                continue
            match_rows.append(
                (
                    match.photo_id,
                    vid,
                    match.rank,
                    match.timestamp_seconds,
                    match.clip_start_seconds,
                    match.clip_end_seconds,
                    match.frame_similarity,
                    match.confidence,
                    now_iso,
                )
            )

        if match_rows:
            app_conn.executemany(
                """
                INSERT INTO PhotoVideoMatches (
                    PhotoId, VideoId, Rank, TimestampSeconds, ClipStartSeconds, ClipEndSeconds,
                    FrameSimilarity, Confidence, Source, IsRejected, RejectedAt, UpdatedAt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'auto', 0, NULL, ?)
                ON CONFLICT(PhotoId, VideoId) DO UPDATE SET
                    Rank = excluded.Rank,
                    TimestampSeconds = excluded.TimestampSeconds,
                    ClipStartSeconds = excluded.ClipStartSeconds,
                    ClipEndSeconds = excluded.ClipEndSeconds,
                    FrameSimilarity = excluded.FrameSimilarity,
                    Confidence = excluded.Confidence,
                    UpdatedAt = excluded.UpdatedAt
                WHERE PhotoVideoMatches.IsRejected = 0 AND PhotoVideoMatches.Source = 'auto'
                """,
                match_rows,
            )

        existing_auto_matches = app_conn.execute(
            "SELECT Id, PhotoId, VideoId FROM PhotoVideoMatches WHERE IsRejected = 0 AND Source = 'auto'"
        ).fetchall()
        stale_match_ids = [
            (int(row[0]),) for row in existing_auto_matches if (int(row[1]), int(row[2])) not in desired_photo_pairs
        ]
        if stale_match_ids:
            app_conn.executemany("DELETE FROM PhotoVideoMatches WHERE Id = ?", stale_match_ids)

    return {
        "videos": len(video_id_map),
        "album_links": len(desired_album_pairs),
        "photo_matches": len(match_rows),
        "preserved_rejected_or_manual": len(protected_photo_pairs),
    }


def summarize_tier_breakdown(
    album_links: Sequence[AlbumLinkCandidate],
    photo_matches: Sequence[PhotoMatchCandidate],
) -> Dict[str, Dict[str, int]]:
    album_best: Dict[str, float] = {}
    for link in album_links:
        if link.confidence > album_best.get(link.album_id, -1.0):
            album_best[link.album_id] = link.confidence

    photo_primary: Dict[int, Tuple[int, float]] = {}
    for match in photo_matches:
        cur = photo_primary.get(match.photo_id)
        cand = (match.rank, -match.confidence)
        if cur is None or cand < (cur[0], -cur[1]):
            photo_primary[match.photo_id] = (match.rank, match.confidence)

    albums_by_tier = {TIER_BLUE: 0, TIER_YELLOW: 0, TIER_RED: 0}
    for conf in album_best.values():
        albums_by_tier[tier_from_confidence(conf)] += 1

    photos_by_tier = {TIER_BLUE: 0, TIER_YELLOW: 0, TIER_RED: 0}
    for _, conf in photo_primary.values():
        photos_by_tier[tier_from_confidence(conf)] += 1

    return {"albums": albums_by_tier, "photos": photos_by_tier}


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Index videos into sidecar CLIP frame DB and compute PhotoRanking photo-video matches."
    )
    parser.add_argument("--photos-root", type=Path, required=True, help="Root directory matching PhotoRootPath (e.g. /photos)")
    parser.add_argument("--app-db", type=Path, required=True, help="Path to PhotoRanking SQLite app.db")
    parser.add_argument("--index-db", type=Path, required=True, help="Path to sidecar video-index.db for frame embeddings")
    parser.add_argument("--model", type=Path, default=Path("src/Anduin.PhotoRanking/models/clip-visual.onnx"), help="Path to clip-visual.onnx")
    parser.add_argument("--interval", type=float, default=5.0, help="Frame sampling interval in seconds (default: 5.0)")
    parser.add_argument("--extract-mode", choices=["auto", "fps", "seek"], default="auto", help="ffmpeg frame extraction strategy")
    parser.add_argument("--seek-workers", type=int, default=4, help="Parallel ffmpeg workers for seek mode (default: 4)")
    parser.add_argument("--batch-size", type=int, default=32, help="ONNX inference batch size (default: 32)")
    parser.add_argument("--collection", type=str, default=None, help="Optional relative subdirectory under --photos-root to index")
    parser.add_argument("--limit", type=int, default=None, help="Optional max number of videos to index (for smoke testing)")
    parser.add_argument("--min-similarity", type=float, default=0.74, help="Blue-tier minimum frame cosine similarity inside selected videos (default: 0.74)")
    parser.add_argument("--min-confidence", type=float, default=0.78, help="Blue-tier minimum combined confidence (default: 0.78)")
    parser.add_argument("--album-vote-threshold", type=float, default=0.79, help="Blue-tier minimum p80 frame similarity to confirm video match (default: 0.79)")
    parser.add_argument("--album-min-avg-sim", type=float, default=0.83, help="Blue-tier minimum raw mean-vector cosine similarity (default: 0.83)")
    parser.add_argument("--min-centered-sim", type=float, default=0.57, help="Blue-tier minimum collection-centered mean-vector cosine similarity (default: 0.57)")
    parser.add_argument("--blue-only", action="store_true", help="Emit only Blue-tier matches (disable Yellow and Red fallback tiers)")
    parser.add_argument("--clip-half-window", type=float, default=15.0, help="Half window around matched timestamp in seconds (default: 15.0)")
    parser.add_argument("--max-candidates", type=int, default=2, help="Max candidate videos per photo/album (default: 2)")
    parser.add_argument("--paired-only", action="store_true", help="Only match photo albums that belong to a declared photo/video collection pair")
    parser.add_argument("--shortlist-k", type=int, default=24, help="Deprecated (kept for CLI compatibility)")
    parser.add_argument("--match-only", action="store_true", help="Skip video extraction and re-run matching from existing --index-db")
    parser.add_argument("--dry-run", action="store_true", help="Compute matches and print summary without writing to --app-db")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    args.index_db.parent.mkdir(parents=True, exist_ok=True)
    index_conn = sqlite3.connect(str(args.index_db))
    init_index_db(index_conn)

    if not args.match_only:
        if not args.model.exists():
            print(f"[error] ONNX model not found at {args.model}", file=sys.stderr)
            return 2
        embedder = OnnxClipEmbedder(args.model, batch_size=args.batch_size)
        indexed, skipped = index_videos_to_sidecar(
            photos_root=args.photos_root,
            index_conn=index_conn,
            embedder=embedder,
            interval=args.interval,
            extract_mode=args.extract_mode,
            seek_workers=args.seek_workers,
            collection_filter=args.collection,
            limit=args.limit,
        )
        print(f"Video indexing done: indexed={indexed}, skipped_unchanged={skipped}")

    videos, frames_by_video = load_indexed_videos(index_conn)
    print(f"Loaded {len(videos)} indexed videos ({sum(len(v[0]) for v in frames_by_video.values())} frames)")

    app_conn = sqlite3.connect(str(args.app_db))
    albums = load_photos_by_album(app_conn)
    total_photos = sum(len(p) for p in albums.values())
    print(f"Loaded {total_photos} vectorized photos across {len(albums)} albums")

    album_links, photo_matches = compute_matches(
        albums=albums,
        videos=videos,
        frames_by_video=frames_by_video,
        min_similarity=args.min_similarity,
        min_confidence=args.min_confidence,
        album_vote_threshold=args.album_vote_threshold,
        album_min_avg_sim=args.album_min_avg_sim,
        min_centered_sim=args.min_centered_sim,
        clip_half_window=args.clip_half_window,
        max_candidates=args.max_candidates,
        paired_only=args.paired_only,
        enable_multi_tier=not args.blue_only,
    )
    matched_photo_count = len({m.photo_id for m in photo_matches})
    tier_summary = summarize_tier_breakdown(album_links, photo_matches)
    print(
        f"Matching complete: album_links={len(album_links)} (unique_albums={sum(tier_summary['albums'].values())}: "
        f"blue={tier_summary['albums'][TIER_BLUE]}, yellow={tier_summary['albums'][TIER_YELLOW]}, red={tier_summary['albums'][TIER_RED]}), "
        f"photo_matches={len(photo_matches)} ({matched_photo_count} unique photos: "
        f"blue={tier_summary['photos'][TIER_BLUE]}, yellow={tier_summary['photos'][TIER_YELLOW]}, red={tier_summary['photos'][TIER_RED]})"
    )

    if args.dry_run:
        print("Dry-run enabled; skipping write to app.db.")
        return 0

    summary = write_results_to_app_db(
        app_conn=app_conn,
        videos=videos,
        frames_by_video=frames_by_video,
        album_links=album_links,
        photo_matches=photo_matches,
        interval=args.interval,
    )
    print(f"Wrote results to {args.app_db}: {json.dumps(summary)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
