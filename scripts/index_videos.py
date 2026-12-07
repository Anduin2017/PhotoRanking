#!/usr/bin/env python3
"""
Offline photo-to-synchronized-video indexer for PhotoRanking.

Workflow:
  1. Discover videos under --photos-root and probe metadata via ffprobe.
  2. Sample keyframes every --interval seconds (default 5s), preprocess with the
     exact CLIP ViT-B/32 normalization used by ImageAnalysisService.cs, infer
     512-dim L2-normalized embeddings via clip-visual.onnx, and persist them
     incrementally into a sidecar SQLite database (--index-db).
  3. Match existing Photo.FeatureVector rows in --app-db against indexed video
     frames using a two-stage algorithm:
       - Stage 1: Album-level voting + collection-pair priors -> AlbumVideoLinks
       - Stage 2: Per-photo top-K candidate matching + temporal smoothing -> PhotoVideoMatches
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
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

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
    vector: object  # np.ndarray (512,) float32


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


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def normalize_rel_path(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def infer_collection(rel_path: str) -> str:
    parts = rel_path.split("/")
    if len(parts) >= 3:
        return "/".join(parts[:3])
    if len(parts) == 2:
        return parts[0]
    return ""


def tokenize_name(text: str) -> set[str]:
    stem = Path(text).stem.lower()
    tokens = re.findall(r"[a-z0-9]{3,}", stem)
    stop = {"the", "and", "vid", "video", "videos", "photo", "photos", "img", "dsc", "1080p", "720p", "2160p", "4k", "mp4", "mkv", "mov", "jpg", "jpeg"}
    return {t for t in tokens if t not in stop}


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
    raw = proc.stdout
    frame_bytes = 224 * 224 * 3
    count = len(raw) // frame_bytes
    frames: List[bytes] = []
    timestamps: List[float] = []
    for idx in range(count):
        ts = min(duration, idx * interval) if duration > 0 else idx * interval
        timestamps.append(round(ts, 2))
        frames.append(raw[idx * frame_bytes : (idx + 1) * frame_bytes])
    return timestamps, frames


def _extract_single_frame_seek(disk_path: Path, ts: float) -> Tuple[float, Optional[bytes]]:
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
        proc = subprocess.run(cmd, capture_output=True, check=True, timeout=30)
        frame_bytes = 224 * 224 * 3
        if len(proc.stdout) >= frame_bytes:
            return ts, proc.stdout[:frame_bytes]
    except Exception:
        pass
    return ts, None


def extract_frames_seek(
    disk_path: Path,
    interval: float,
    duration: float,
    workers: int = 4,
) -> Tuple[List[float], List[bytes]]:
    if duration <= 0:
        return extract_frames_fps(disk_path, interval, duration)
    targets: List[float] = []
    t = 0.0
    while t < duration:
        targets.append(round(t, 2))
        t += interval
    if not targets:
        targets = [0.0]

    timestamps: List[float] = []
    frames: List[bytes] = []
    if workers <= 1:
        results = [_extract_single_frame_seek(disk_path, ts) for ts in targets]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda ts: _extract_single_frame_seek(disk_path, ts), targets))

    for ts, data in results:
        if data is not None:
            timestamps.append(ts)
            frames.append(data)
    return timestamps, frames


def extract_video_frames(
    disk_path: Path,
    interval: float,
    duration: float,
    mode: str = "auto",
    workers: int = 4,
) -> Tuple[List[float], List[bytes]]:
    chosen = mode
    if chosen == "auto":
        chosen = "fps" if duration <= 180.0 else "seek"
    if chosen == "fps":
        return extract_frames_fps(disk_path, interval, duration)
    return extract_frames_seek(disk_path, interval, duration, workers=workers)


def preprocess_rgb24_batch(raw_frames: Sequence[bytes]):
    if np is None:
        raise RuntimeError("numpy is required for CLIP preprocessing. Install scripts/requirements-video-indexer.txt.")
    arr = np.frombuffer(b"".join(raw_frames), dtype=np.uint8).reshape(len(raw_frames), 224, 224, 3)
    x = arr.astype(np.float32) / 255.0
    mean = np.array(CLIP_MEAN, dtype=np.float32).reshape(1, 1, 1, 3)
    std = np.array(CLIP_STD, dtype=np.float32).reshape(1, 1, 1, 3)
    x = (x - mean) / std
    # NHWC -> NCHW
    return np.transpose(x, (0, 3, 1, 2)).copy()


class OnnxClipEmbedder:
    def __init__(self, model_path: Path, batch_size: int = 32):
        if np is None:
            raise RuntimeError("numpy is required for ONNX CLIP inference.")
        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise RuntimeError(
                "onnxruntime is required for ONNX CLIP inference. "
                "Install with: pip install -r scripts/requirements-video-indexer.txt"
            ) from exc

        providers = ort.get_available_providers()
        preferred = [p for p in ("CUDAExecutionProvider", "CPUExecutionProvider") if p in providers]
        self.session = ort.InferenceSession(str(model_path), providers=preferred or None)
        self.input_name = self.session.get_inputs()[0].name
        self.batch_size = max(1, batch_size)

    def embed_frames(self, raw_frames: Sequence[bytes]):
        assert np is not None
        if not raw_frames:
            return np.zeros((0, CLIP_DIM), dtype=np.float32)
        outputs = []
        for i in range(0, len(raw_frames), self.batch_size):
            batch = preprocess_rgb24_batch(raw_frames[i : i + self.batch_size])
            out = self.session.run(None, {self.input_name: batch})[0]
            out = np.asarray(out, dtype=np.float32)
            norms = np.linalg.norm(out, axis=-1, keepdims=True)
            norms = np.where(norms > 1e-12, norms, 1.0)
            outputs.append(out / norms)
        return np.vstack(outputs)


def init_index_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 30000;")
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


def encode_f16_vector(vec) -> bytes:
    if np is not None:
        return np.asarray(vec, dtype=np.float16).tobytes()
    return struct.pack(f"<{len(vec)}e", *vec)


def decode_f16_matrix(blobs: Sequence[bytes]):
    if np is not None:
        if not blobs:
            return np.zeros((0, CLIP_DIM), dtype=np.float32)
        raw = b"".join(blobs)
        return np.frombuffer(raw, dtype=np.float16).reshape(len(blobs), CLIP_DIM).astype(np.float32)
    return [list(struct.unpack(f"<{len(b) // 2}e", b)) for b in blobs]


def decode_f32_vector(blob: bytes):
    if np is not None:
        vec = np.frombuffer(blob, dtype=np.float32).copy()
        norm = float(np.linalg.norm(vec))
        if norm > 1e-12:
            vec /= norm
        return vec
    vals = list(struct.unpack(f"<{len(blob) // 4}f", blob))
    norm = math.sqrt(sum(v * v for v in vals))
    return [v / norm for v in vals] if norm > 1e-12 else vals


def index_videos_to_sidecar(
    photos_root: Path,
    index_conn: sqlite3.Connection,
    embedder,
    interval: float,
    extract_mode: str = "auto",
    seek_workers: int = 4,
    collection_filter: Optional[str] = None,
    limit: Optional[int] = None,
) -> Tuple[int, int]:
    videos = discover_videos(photos_root, collection_filter)
    if limit is not None and limit > 0:
        videos = videos[:limit]

    existing = {
        row[0]: (row[1], row[2], row[3])
        for row in index_conn.execute(
            "SELECT video_path, file_size, last_modified, frame_interval FROM indexed_videos"
        ).fetchall()
    }

    indexed_count = 0
    skipped_count = 0
    seen_paths: set[str] = set()

    for idx, disk_path in enumerate(videos, start=1):
        rel_path = normalize_rel_path(photos_root, disk_path)
        seen_paths.add(rel_path)
        stat = disk_path.stat()
        prev = existing.get(rel_path)
        if (
            prev is not None
            and prev[0] == int(stat.st_size)
            and abs(prev[1] - float(stat.st_mtime)) < 1e-3
            and abs(prev[2] - interval) < 1e-6
        ):
            skipped_count += 1
            continue

        meta = probe_video(photos_root, disk_path)
        if meta is None or meta.duration_seconds <= 0:
            continue

        print(
            f"[{idx}/{len(videos)}] Extracting frames ({interval:g}s) for {rel_path} "
            f"({meta.duration_seconds:.1f}s, {meta.width}x{meta.height}, {meta.video_codec})..."
        )
        try:
            timestamps, raw_frames = extract_video_frames(
                disk_path, interval=interval, duration=meta.duration_seconds, mode=extract_mode, workers=seek_workers
            )
        except Exception as exc:
            print(f"[warn] Frame extraction failed for {rel_path}: {exc}", file=sys.stderr)
            continue

        if not raw_frames:
            continue

        vectors = embedder.embed_frames(raw_frames)
        now = utc_now_iso()

        with index_conn:
            index_conn.execute("DELETE FROM video_frames WHERE video_path = ?", (rel_path,))
            index_conn.execute(
                """
                INSERT INTO indexed_videos (
                    video_path, file_name, collection, file_size, last_modified,
                    duration_seconds, width, height, video_codec, audio_codec,
                    is_browser_playable, frame_interval, frame_count, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(video_path) DO UPDATE SET
                    file_name=excluded.file_name,
                    collection=excluded.collection,
                    file_size=excluded.file_size,
                    last_modified=excluded.last_modified,
                    duration_seconds=excluded.duration_seconds,
                    width=excluded.width,
                    height=excluded.height,
                    video_codec=excluded.video_codec,
                    audio_codec=excluded.audio_codec,
                    is_browser_playable=excluded.is_browser_playable,
                    frame_interval=excluded.frame_interval,
                    frame_count=excluded.frame_count,
                    indexed_at=excluded.indexed_at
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

    # Prune deleted videos only on unfiltered full scans (no --collection or --limit)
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


def name_overlap_bonus(album_id: str, video_rel_path: str) -> float:
    album_tokens = tokenize_name(album_id.split("/")[-1])
    video_tokens = tokenize_name(video_rel_path)
    if not album_tokens or not video_tokens:
        return 0.0
    overlap = len(album_tokens & video_tokens)
    if overlap == 0:
        return 0.0
    ratio = overlap / max(1, min(len(album_tokens), len(video_tokens)))
    return min(0.04, 0.04 * ratio)


def _cosine_matrix(photo_vecs, frame_vecs):
    if np is not None:
        p = np.asarray(photo_vecs, dtype=np.float32)
        f = np.asarray(frame_vecs, dtype=np.float32)
        return p @ f.T
    # Pure-python fallback for tiny unit test matrices
    result = []
    for pv in photo_vecs:
        row = []
        for fv in frame_vecs:
            row.append(sum(a * b for a, b in zip(pv, fv)))
        result.append(row)
    return result


def _build_coarse_pool_index(
    pool_videos: Sequence[str],
    frame_mats_np: Dict[str, object],
    max_frames_per_video: int = 32,
):
    """Build a contiguous (C, CLIP_DIM) coarse frame matrix and video-index map for BLAS shortlisting."""
    assert np is not None
    chunks = []
    vid_indices = []
    for v_idx, vp in enumerate(pool_videos):
        fmat = frame_mats_np.get(vp)
        if fmat is None or fmat.shape[0] == 0:
            continue
        n_frames = fmat.shape[0]
        if n_frames <= max_frames_per_video:
            sub = fmat
        else:
            pick = np.linspace(0, n_frames - 1, max_frames_per_video, dtype=np.int64)
            sub = fmat[pick]
        chunks.append(sub)
        vid_indices.append(np.full(sub.shape[0], v_idx, dtype=np.int32))
    if not chunks:
        return None, None
    return np.ascontiguousarray(np.vstack(chunks), dtype=np.float32), np.concatenate(vid_indices)


def compute_matches(
    albums: Dict[str, List[PhotoRecord]],
    videos: Dict[str, VideoMeta],
    frames_by_video: Dict[str, Tuple[List[float], object]],
    collection_pairs: Sequence[Tuple[str, str]] = DEFAULT_COLLECTION_PAIRS,
    min_similarity: float = 0.66,
    min_confidence: float = 0.68,
    album_vote_threshold: float = 0.66,
    album_min_avg_sim: float = 0.68,
    clip_half_window: float = 15.0,
    max_candidates: int = 3,
    paired_only: bool = False,
    shortlist_k: int = 24,
) -> Tuple[List[AlbumLinkCandidate], List[PhotoMatchCandidate]]:
    """
    Two-stage lenient matching with BLAS coarse-to-fine shortlisting:
      Stage 0: Collection-pair scoping + coarse BLAS shortlist (top-K candidate videos per album).
      Stage 1: Album-level voting to discover AlbumVideoLinks.
      Stage 2: Per-photo candidate matching + within-album temporal smoothing.
    """
    video_paths = sorted(frames_by_video.keys())
    if not video_paths or not albums:
        return [], []

    # Pre-convert video frame matrices once instead of inside every album loop
    frame_mats_np: Dict[str, object] = {}
    if np is not None:
        for vp in video_paths:
            ts_list, fmat = frames_by_video[vp]
            if ts_list:
                frame_mats_np[vp] = np.ascontiguousarray(np.asarray(fmat, dtype=np.float32))

    # Lazily cached per-pool candidate video lists and coarse BLAS matrices
    pool_videos_cache: Dict[Tuple[str, ...], List[str]] = {}
    pool_coarse_cache: Dict[Tuple[str, ...], Tuple[object, object]] = {}

    def get_pool_videos(prefixes: Tuple[str, ...]) -> List[str]:
        if prefixes not in pool_videos_cache:
            if prefixes == ("__all__",):
                pool_videos_cache[prefixes] = video_paths
            else:
                pool_videos_cache[prefixes] = [
                    vp
                    for vp in video_paths
                    if any(vp == pref or vp.startswith(pref + "/") for pref in prefixes)
                ]
        return pool_videos_cache[prefixes]

    def get_coarse_index(pool_key: Tuple[str, ...], pool_vids: Sequence[str]):
        if pool_key not in pool_coarse_cache:
            pool_coarse_cache[pool_key] = _build_coarse_pool_index(pool_vids, frame_mats_np)
        return pool_coarse_cache[pool_key]

    album_links: List[AlbumLinkCandidate] = []
    photo_matches: List[PhotoMatchCandidate] = []
    active_threshold = min(min_similarity, album_vote_threshold)
    peak_cutoff = active_threshold - 0.04
    t_start = time.monotonic()
    evaluated_albums = 0

    for album_id, photos in albums.items():
        if not photos:
            continue

        paired_prefixes = tuple(paired_video_prefixes(album_id, collection_pairs))
        if paired_prefixes:
            paired_videos = get_pool_videos(paired_prefixes)
            if not paired_videos:
                # Explicitly paired collection has no indexed videos yet; do not fall back to unrelated videos
                continue
            candidate_video_pool = paired_videos
            pool_key = paired_prefixes
            paired_set = set(paired_videos)
        else:
            if paired_only:
                continue
            candidate_video_pool = get_pool_videos(("__all__",))
            pool_key = ("__all__",)
            paired_set = set()

        evaluated_albums += 1
        n_photos = len(photos)
        photo_mat = None
        if np is not None:
            photo_mat = np.ascontiguousarray(np.asarray([p.vector for p in photos], dtype=np.float32))
            if shortlist_k > 0 and len(candidate_video_pool) > shortlist_k:
                coarse_mat, vid_idx_map = get_coarse_index(pool_key, candidate_video_pool)
                if coarse_mat is not None and vid_idx_map is not None:
                    sample_count = min(32, n_photos)
                    sample_idx = np.linspace(0, n_photos - 1, sample_count, dtype=np.int64)
                    coarse_sims = photo_mat[sample_idx] @ coarse_mat.T
                    col_max = coarse_sims.max(axis=0)
                    vid_scores = np.full(len(candidate_video_pool), -2.0, dtype=np.float32)
                    np.maximum.at(vid_scores, vid_idx_map, col_max)

                    k_pick = min(shortlist_k, len(candidate_video_pool))
                    top_idx = np.argpartition(-vid_scores, k_pick - 1)[:k_pick]
                    top_idx = top_idx[np.argsort(-vid_scores[top_idx])]
                    shortlist_indices = set(int(i) for i in top_idx if vid_scores[i] >= active_threshold - 0.14)
                    # Always keep at least top max(max_candidates, 6) so lenient borderline candidates are evaluated
                    for idx_i in top_idx[: max(max_candidates, 6)]:
                        shortlist_indices.add(int(idx_i))
                    # Always include videos with direct filename/album token overlap
                    for idx_i, vp in enumerate(candidate_video_pool):
                        if name_overlap_bonus(album_id, vp) > 0.0:
                            shortlist_indices.add(idx_i)
                    eval_videos = [candidate_video_pool[i] for i in sorted(shortlist_indices)]
                else:
                    eval_videos = candidate_video_pool
            else:
                eval_videos = candidate_video_pool
        else:
            photo_vecs = [p.vector for p in photos]
            eval_videos = candidate_video_pool

        # Store per-video similarity scores & peaks only for videos that have at least one above-threshold photo
        video_scores_per_photo: Dict[str, List[Tuple[float, float, List[Tuple[float, float]]]]] = {}

        for vp in eval_videos:
            timestamps, frame_mat = frames_by_video[vp]
            if not timestamps:
                continue
            if np is not None and photo_mat is not None:
                sim_mat = photo_mat @ frame_mats_np[vp].T
                best_indices = np.argmax(sim_mat, axis=1)
                best_sims = sim_mat[np.arange(n_photos), best_indices]
                if float(best_sims.max()) < active_threshold:
                    continue
                n_frames = len(timestamps)
                k_peaks = min(5, n_frames)
                per_photo: List[Tuple[float, float, List[Tuple[float, float]]]] = []
                for p_idx in range(n_photos):
                    b_sim = float(best_sims[p_idx])
                    b_ts = float(timestamps[int(best_indices[p_idx])])
                    if b_sim < peak_cutoff:
                        per_photo.append((b_sim, b_ts, [(b_sim, b_ts)]))
                    else:
                        row = sim_mat[p_idx]
                        if k_peaks == n_frames:
                            top_f = np.argsort(-row)
                        else:
                            part = np.argpartition(-row, k_peaks - 1)[:k_peaks]
                            top_f = part[np.argsort(-row[part])]
                        peaks = [(float(row[i]), float(timestamps[i])) for i in top_f]
                        per_photo.append((peaks[0][0], peaks[0][1], peaks))
                video_scores_per_photo[vp] = per_photo
            else:
                sim_mat = _cosine_matrix(photo_vecs, frame_mat)
                per_photo = []
                max_seen = -2.0
                for p_idx in range(n_photos):
                    row = sim_mat[p_idx]
                    indexed = sorted(enumerate(row), key=lambda x: x[1], reverse=True)[:5]
                    peaks = [(float(s), float(timestamps[i])) for i, s in indexed]
                    best_sim, best_ts = peaks[0]
                    if best_sim > max_seen:
                        max_seen = best_sim
                    per_photo.append((best_sim, best_ts, peaks))
                if max_seen >= active_threshold:
                    video_scores_per_photo[vp] = per_photo

        if not video_scores_per_photo:
            continue

        # Stage 1: Album-level voting
        votes: Dict[str, List[float]] = {vp: [] for vp in video_scores_per_photo}
        for p_idx in range(n_photos):
            best_vp = None
            best_sim = -1.0
            for vp, per_photo in video_scores_per_photo.items():
                sim = per_photo[p_idx][0]
                if sim > best_sim:
                    best_sim = sim
                    best_vp = vp
            if best_vp is not None and best_sim >= album_vote_threshold:
                votes[best_vp].append(best_sim)

        min_votes = 1 if n_photos <= 5 else max(2, int(math.ceil(n_photos * 0.08)))
        album_linked_scores: Dict[str, float] = {}
        ranked_album_links: List[AlbumLinkCandidate] = []
        token_bonus_cache = {vp: name_overlap_bonus(album_id, vp) for vp in video_scores_per_photo}

        for vp, sims in votes.items():
            if len(sims) < min_votes:
                continue
            avg_sim = sum(sims) / len(sims)
            if avg_sim < album_min_avg_sim:
                continue
            ratio = len(sims) / n_photos
            pair_bonus = 0.05 if vp in paired_set else 0.0
            token_bonus = token_bonus_cache[vp]
            confidence = min(0.99, avg_sim * 0.80 + min(1.0, ratio * 1.5) * 0.15 + pair_bonus + token_bonus)
            ranked_album_links.append(
                AlbumLinkCandidate(
                    album_id=album_id,
                    video_path=vp,
                    confidence=round(confidence, 4),
                    matched_photo_count=len(sims),
                    total_photo_count=n_photos,
                    average_similarity=round(avg_sim, 4),
                )
            )

        ranked_album_links.sort(key=lambda item: (-item.confidence, -item.matched_photo_count, item.video_path))
        ranked_album_links = ranked_album_links[:max_candidates]
        album_links.extend(ranked_album_links)
        for link in ranked_album_links:
            album_linked_scores[link.video_path] = link.confidence

        # Temporal smoothing per linked video (using filename-sorted photo order)
        smoothed_ts: Dict[Tuple[int, str], Tuple[float, float]] = {}
        for link in ranked_album_links:
            vp = link.video_path
            per_photo = video_scores_per_photo[vp]
            raw_best = [per_photo[i][1] if per_photo[i][0] >= min_similarity else None for i in range(n_photos)]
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
                    # If a close peak within +-60s of neighbors is nearly as strong, prefer it
                    for cand_sim, cand_ts in peaks:
                        if abs(cand_ts - median_t) <= 60.0 and cand_sim >= best_sim - 0.04:
                            chosen_sim, chosen_ts = cand_sim, cand_ts
                            break
                smoothed_ts[(i, vp)] = (chosen_sim, chosen_ts)

        # Stage 2: Per-photo top-K candidates
        for i, photo in enumerate(photos):
            candidates: List[Tuple[float, float, float, str]] = []  # (conf, sim, ts, vp)
            for vp, per_photo in video_scores_per_photo.items():
                if (i, vp) in smoothed_ts:
                    sim, ts = smoothed_ts[(i, vp)]
                else:
                    sim, ts, _ = per_photo[i]
                if sim < min_similarity:
                    continue
                album_bonus = 0.05 * album_linked_scores.get(vp, 0.0)
                pair_bonus = 0.03 if vp in paired_set else 0.0
                token_bonus = token_bonus_cache[vp]
                conf = min(0.99, sim + album_bonus + pair_bonus + token_bonus)
                if conf >= min_confidence:
                    candidates.append((conf, sim, ts, vp))

            candidates.sort(key=lambda c: (-c[0], -c[1], c[3]))
            for rank_idx, (conf, sim, ts, vp) in enumerate(candidates[:max_candidates], start=1):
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
                        frame_similarity=round(sim, 4),
                        confidence=round(conf, 4),
                    )
                )

    elapsed = time.monotonic() - t_start
    print(f"Evaluated {evaluated_albums}/{len(albums)} albums in {elapsed:.2f}s")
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
    app_conn.execute("PRAGMA foreign_keys = ON;")
    now = utc_now_iso()

    with app_conn:
        # 1. Upsert Videos
        video_id_map: Dict[str, int] = {}
        for rel_path, meta in videos.items():
            frame_count = len(frames_by_video[rel_path][0]) if rel_path in frames_by_video else 0
            last_mod_iso = dt.datetime.fromtimestamp(meta.last_modified, tz=dt.timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            app_conn.execute(
                """
                INSERT INTO Videos (
                    FilePath, FileName, Collection, FileSize, LastModified,
                    DurationSeconds, Width, Height, VideoCodec, AudioCodec,
                    IsBrowserPlayable, FrameIntervalSeconds, FrameCount, IndexedAt, CreatedAt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(FilePath) DO UPDATE SET
                    FileName=excluded.FileName,
                    Collection=excluded.Collection,
                    FileSize=excluded.FileSize,
                    LastModified=excluded.LastModified,
                    DurationSeconds=excluded.DurationSeconds,
                    Width=excluded.Width,
                    Height=excluded.Height,
                    VideoCodec=excluded.VideoCodec,
                    AudioCodec=excluded.AudioCodec,
                    IsBrowserPlayable=excluded.IsBrowserPlayable,
                    FrameIntervalSeconds=excluded.FrameIntervalSeconds,
                    FrameCount=excluded.FrameCount,
                    IndexedAt=excluded.IndexedAt
                """,
                (
                    meta.rel_path,
                    meta.file_name,
                    meta.collection,
                    meta.file_size,
                    last_mod_iso,
                    meta.duration_seconds,
                    meta.width,
                    meta.height,
                    meta.video_codec,
                    meta.audio_codec,
                    1 if meta.is_browser_playable else 0,
                    interval,
                    frame_count,
                    now,
                    now,
                ),
            )
            vid = app_conn.execute("SELECT Id FROM Videos WHERE FilePath = ?", (rel_path,)).fetchone()[0]
            video_id_map[rel_path] = int(vid)

        # 2. Upsert AlbumVideoLinks (preserving manual/rejected rows)
        protected_album_pairs = {
            (row[0], int(row[1]))
            for row in app_conn.execute(
                "SELECT AlbumId, VideoId FROM AlbumVideoLinks WHERE Source IN ('manual', 'rejected')"
            ).fetchall()
        }
        desired_album_pairs: set[Tuple[str, int]] = set()
        for link in album_links:
            vid = video_id_map.get(link.video_path)
            if vid is None:
                continue
            pair = (link.album_id, vid)
            desired_album_pairs.add(pair)
            if pair in protected_album_pairs:
                continue
            app_conn.execute(
                """
                INSERT INTO AlbumVideoLinks (
                    AlbumId, VideoId, Confidence, MatchedPhotoCount, TotalPhotoCount,
                    AverageSimilarity, Source, UpdatedAt
                ) VALUES (?, ?, ?, ?, ?, ?, 'auto', ?)
                ON CONFLICT(AlbumId, VideoId) DO UPDATE SET
                    Confidence=excluded.Confidence,
                    MatchedPhotoCount=excluded.MatchedPhotoCount,
                    TotalPhotoCount=excluded.TotalPhotoCount,
                    AverageSimilarity=excluded.AverageSimilarity,
                    UpdatedAt=excluded.UpdatedAt
                WHERE AlbumVideoLinks.Source = 'auto'
                """,
                (
                    link.album_id,
                    vid,
                    link.confidence,
                    link.matched_photo_count,
                    link.total_photo_count,
                    link.average_similarity,
                    now,
                ),
            )

        # Remove stale auto album links
        existing_auto_album = app_conn.execute(
            "SELECT Id, AlbumId, VideoId FROM AlbumVideoLinks WHERE Source = 'auto'"
        ).fetchall()
        stale_album_ids = [
            (int(row[0]),) for row in existing_auto_album if (row[1], int(row[2])) not in desired_album_pairs
        ]
        if stale_album_ids:
            app_conn.executemany("DELETE FROM AlbumVideoLinks WHERE Id = ?", stale_album_ids)

        # 3. Upsert PhotoVideoMatches (strictly preserving IsRejected=1 and Source='manual')
        protected_photo_pairs = {
            (int(row[0]), int(row[1]))
            for row in app_conn.execute(
                "SELECT PhotoId, VideoId FROM PhotoVideoMatches WHERE IsRejected = 1 OR Source = 'manual'"
            ).fetchall()
        }
        desired_photo_pairs: set[Tuple[int, int]] = set()
        # Re-rank per photo skipping rejected pairs so rank 1 is always active
        grouped_matches: Dict[int, List[PhotoMatchCandidate]] = {}
        for match in photo_matches:
            grouped_matches.setdefault(match.photo_id, []).append(match)

        upserted_matches = 0
        for photo_id, items in grouped_matches.items():
            active_rank = 1
            for match in items:
                vid = video_id_map.get(match.video_path)
                if vid is None:
                    continue
                pair = (photo_id, vid)
                desired_photo_pairs.add(pair)
                if pair in protected_photo_pairs:
                    continue
                app_conn.execute(
                    """
                    INSERT INTO PhotoVideoMatches (
                        PhotoId, VideoId, Rank, TimestampSeconds, ClipStartSeconds,
                        ClipEndSeconds, FrameSimilarity, Confidence, Source, IsRejected,
                        RejectedAt, UpdatedAt
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'auto', 0, NULL, ?)
                    ON CONFLICT(PhotoId, VideoId) DO UPDATE SET
                        Rank=excluded.Rank,
                        TimestampSeconds=excluded.TimestampSeconds,
                        ClipStartSeconds=excluded.ClipStartSeconds,
                        ClipEndSeconds=excluded.ClipEndSeconds,
                        FrameSimilarity=excluded.FrameSimilarity,
                        Confidence=excluded.Confidence,
                        UpdatedAt=excluded.UpdatedAt
                    WHERE PhotoVideoMatches.IsRejected = 0 AND PhotoVideoMatches.Source = 'auto'
                    """,
                    (
                        photo_id,
                        vid,
                        active_rank,
                        match.timestamp_seconds,
                        match.clip_start_seconds,
                        match.clip_end_seconds,
                        match.frame_similarity,
                        match.confidence,
                        now,
                    ),
                )
                active_rank += 1
                upserted_matches += 1

        # Remove stale non-rejected auto photo matches
        existing_auto_matches = app_conn.execute(
            "SELECT Id, PhotoId, VideoId FROM PhotoVideoMatches WHERE Source = 'auto' AND IsRejected = 0"
        ).fetchall()
        stale_match_ids = [
            (int(row[0]),) for row in existing_auto_matches if (int(row[1]), int(row[2])) not in desired_photo_pairs
        ]
        if stale_match_ids:
            app_conn.executemany("DELETE FROM PhotoVideoMatches WHERE Id = ?", stale_match_ids)

    return {
        "videos": len(video_id_map),
        "album_links": len(desired_album_pairs),
        "photo_matches": upserted_matches,
        "preserved_rejected_or_manual": len(protected_photo_pairs),
    }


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
    parser.add_argument("--min-similarity", type=float, default=0.66, help="Minimum frame cosine similarity (default: 0.66, lenient)")
    parser.add_argument("--min-confidence", type=float, default=0.68, help="Minimum combined confidence (default: 0.68, lenient)")
    parser.add_argument("--album-vote-threshold", type=float, default=0.66, help="Minimum similarity for a photo to vote for a video")
    parser.add_argument("--album-min-avg-sim", type=float, default=0.68, help="Minimum average similarity to link an album to a video")
    parser.add_argument("--clip-half-window", type=float, default=15.0, help="Half window around matched timestamp in seconds (default: 15.0)")
    parser.add_argument("--max-candidates", type=int, default=3, help="Max candidate videos per photo/album (default: 3)")
    parser.add_argument("--paired-only", action="store_true", help="Only match photo albums that belong to a declared photo/video collection pair")
    parser.add_argument("--shortlist-k", type=int, default=24, help="Coarse BLAS candidate shortlist size per album (default: 24; 0 disables shortlisting)")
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
        clip_half_window=args.clip_half_window,
        max_candidates=args.max_candidates,
        paired_only=args.paired_only,
        shortlist_k=args.shortlist_k,
    )
    matched_photo_count = len({m.photo_id for m in photo_matches})
    print(
        f"Matching complete: album_links={len(album_links)}, "
        f"photo_matches={len(photo_matches)} ({matched_photo_count} unique photos)"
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
