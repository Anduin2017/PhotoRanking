#!/usr/bin/env python3
"""Unit and ffmpeg integration tests for scripts/index_videos.py."""

from __future__ import annotations

import math
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import index_videos as iv


def make_unit_vec(seed: int, dim: int = iv.CLIP_DIM) -> list[float]:
    raw = [math.sin((seed + 1) * (i + 1) * 0.13) for i in range(dim)]
    norm = math.sqrt(sum(v * v for v in raw))
    return [v / norm for v in raw]


def pack_f32(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


class FakeFrameEmbedder:
    """Deterministic RGB average -> 512-dim unit vector embedder for ffmpeg pipeline tests."""

    def embed_frames(self, raw_frames):
        vectors = []
        for frame in raw_frames:
            # Sample RGB bytes deterministically to distinguish colored segments
            r = frame[0] / 255.0
            g = frame[1] / 255.0
            b = frame[2] / 255.0
            vec = [0.0] * iv.CLIP_DIM
            vec[0] = r + 0.05
            vec[1] = g + 0.05
            vec[2] = b + 0.05
            norm = math.sqrt(sum(v * v for v in vec))
            vectors.append([v / norm for v in vec])
        return vectors


def create_minimal_app_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE Albums (
            AlbumId TEXT PRIMARY KEY,
            Name TEXT NOT NULL
        );
        CREATE TABLE Photos (
            Id INTEGER PRIMARY KEY,
            FilePath TEXT NOT NULL,
            AlbumId TEXT NOT NULL,
            FeatureVector BLOB
        );
        CREATE TABLE Videos (
            Id INTEGER PRIMARY KEY AUTOINCREMENT,
            FilePath TEXT NOT NULL UNIQUE,
            FileName TEXT NOT NULL,
            Collection TEXT,
            FileSize INTEGER NOT NULL,
            LastModified TEXT NOT NULL,
            DurationSeconds REAL NOT NULL,
            Width INTEGER NOT NULL,
            Height INTEGER NOT NULL,
            VideoCodec TEXT,
            AudioCodec TEXT,
            IsBrowserPlayable INTEGER NOT NULL,
            FrameIntervalSeconds REAL NOT NULL,
            FrameCount INTEGER NOT NULL,
            IndexedAt TEXT,
            CreatedAt TEXT NOT NULL
        );
        CREATE TABLE AlbumVideoLinks (
            Id INTEGER PRIMARY KEY AUTOINCREMENT,
            AlbumId TEXT NOT NULL,
            VideoId INTEGER NOT NULL,
            Confidence REAL NOT NULL,
            MatchedPhotoCount INTEGER NOT NULL,
            TotalPhotoCount INTEGER NOT NULL,
            AverageSimilarity REAL NOT NULL,
            Source TEXT NOT NULL,
            UpdatedAt TEXT NOT NULL,
            UNIQUE(AlbumId, VideoId)
        );
        CREATE TABLE PhotoVideoMatches (
            Id INTEGER PRIMARY KEY AUTOINCREMENT,
            PhotoId INTEGER NOT NULL,
            VideoId INTEGER NOT NULL,
            Rank INTEGER NOT NULL,
            TimestampSeconds REAL NOT NULL,
            ClipStartSeconds REAL NOT NULL,
            ClipEndSeconds REAL NOT NULL,
            FrameSimilarity REAL NOT NULL,
            Confidence REAL NOT NULL,
            Source TEXT NOT NULL,
            IsRejected INTEGER NOT NULL,
            RejectedAt TEXT,
            UpdatedAt TEXT NOT NULL,
            UNIQUE(PhotoId, VideoId)
        );
        """
    )
    conn.commit()
    return conn


class IndexVideosTests(unittest.TestCase):
    def test_matching_temporal_smoothing_and_reject_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_db = root / "app.db"
            index_db = root / "video-index.db"

            app_conn = create_minimal_app_db(app_db)
            index_conn = sqlite3.connect(str(index_db))
            iv.init_index_db(index_conn)

            album_id = "girls/LargePhotoCollections/Hegre.com-Photos/Set1"
            video_a = "girls/Videos/Hegre.com/Set1_Main.mp4"
            video_b = "girls/Videos/Hegre.com/Other.mp4"

            v_t10 = make_unit_vec(1)
            v_t20 = make_unit_vec(2)
            v_t30 = make_unit_vec(3)
            v_noise = make_unit_vec(99)

            app_conn.execute("INSERT INTO Albums VALUES (?, ?)", (album_id, "Set1"))
            app_conn.execute("INSERT INTO Photos VALUES (1, ?, ?, ?)", (f"{album_id}/001.jpg", album_id, pack_f32(v_t10)))
            app_conn.execute("INSERT INTO Photos VALUES (2, ?, ?, ?)", (f"{album_id}/002.jpg", album_id, pack_f32(v_t20)))
            app_conn.execute("INSERT INTO Photos VALUES (3, ?, ?, ?)", (f"{album_id}/003.jpg", album_id, pack_f32(v_t30)))
            app_conn.commit()

            with index_conn:
                for vp in (video_a, video_b):
                    index_conn.execute(
                        """
                        INSERT INTO indexed_videos VALUES (?, ?, 'girls/Videos/Hegre.com', 1000, 1700000000,
                            120.0, 1920, 1080, 'h264', 'aac', 1, 5.0, 3, '2026-12-07 00:00:00')
                        """,
                        (vp, Path(vp).name),
                    )
                index_conn.executemany(
                    "INSERT INTO video_frames VALUES (?, ?, ?, ?)",
                    [
                        (video_a, 0, 10.0, iv.encode_f16_vector(v_t10)),
                        (video_a, 1, 20.0, iv.encode_f16_vector(v_t20)),
                        (video_a, 2, 30.0, iv.encode_f16_vector(v_t30)),
                        (video_b, 0, 5.0, iv.encode_f16_vector(v_noise)),
                        (video_b, 1, 15.0, iv.encode_f16_vector(v_noise)),
                        (video_b, 2, 25.0, iv.encode_f16_vector(v_noise)),
                    ],
                )

            videos, frames_by_video = iv.load_indexed_videos(index_conn)
            albums = iv.load_photos_by_album(app_conn)
            links, matches = iv.compute_matches(albums, videos, frames_by_video)

            self.assertEqual(len(links), 1)
            self.assertEqual(links[0].video_path, video_a)
            self.assertEqual(links[0].matched_photo_count, 3)

            self.assertEqual(len(matches), 3)
            ts_by_photo = {m.photo_id: (m.timestamp_seconds, m.clip_start_seconds, m.clip_end_seconds) for m in matches}
            self.assertEqual(ts_by_photo[1], (10.0, 0.0, 25.0))
            self.assertEqual(ts_by_photo[2], (20.0, 5.0, 35.0))
            self.assertEqual(ts_by_photo[3], (30.0, 15.0, 45.0))

            # First write to app.db
            iv.write_results_to_app_db(app_conn, videos, frames_by_video, links, matches, 5.0)
            rows = app_conn.execute(
                "SELECT PhotoId, TimestampSeconds, IsRejected FROM PhotoVideoMatches ORDER BY PhotoId"
            ).fetchall()
            self.assertEqual(rows, [(1, 10.0, 0), (2, 20.0, 0), (3, 30.0, 0)])

            # Simulate user rejecting photo #2 match
            app_conn.execute("UPDATE PhotoVideoMatches SET IsRejected = 1, RejectedAt = '2026-12-07 01:00:00' WHERE PhotoId = 2")
            app_conn.commit()

            # Re-run write -> photo #2 MUST remain rejected!
            summary = iv.write_results_to_app_db(app_conn, videos, frames_by_video, links, matches, 5.0)
            self.assertEqual(summary["preserved_rejected_or_manual"], 1)
            rows_after = app_conn.execute(
                "SELECT PhotoId, IsRejected FROM PhotoVideoMatches ORDER BY PhotoId"
            ).fetchall()
            self.assertEqual(rows_after, [(1, 0), (2, 1), (3, 0)])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe not installed")
    def test_real_ffmpeg_probe_extract_and_incremental_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            photos_root = Path(tmp) / "photos"
            video_dir = photos_root / "girls" / "Videos" / "Hegre.com"
            video_dir.mkdir(parents=True)
            mp4_path = video_dir / "synthetic.mp4"

            # Synthesize a real 12-second H.264/AAC MP4 video using ffmpeg
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=red:s=320x240:d=12",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=44100:cl=stereo",
                    "-t",
                    "12",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-movflags",
                    "+faststart",
                    str(mp4_path),
                ],
                check=True,
                timeout=60,
            )

            index_conn = sqlite3.connect(str(Path(tmp) / "video-index.db"))
            iv.init_index_db(index_conn)
            embedder = FakeFrameEmbedder()

            # First run indexes the synthetic MP4
            indexed, skipped = iv.index_videos_to_sidecar(
                photos_root=photos_root,
                index_conn=index_conn,
                embedder=embedder,
                interval=5.0,
                extract_mode="fps",
            )
            self.assertEqual((indexed, skipped), (1, 0))

            meta_row = index_conn.execute(
                "SELECT width, height, video_codec, is_browser_playable, frame_count FROM indexed_videos"
            ).fetchone()
            self.assertEqual(meta_row[0], 320)
            self.assertEqual(meta_row[1], 240)
            self.assertEqual(meta_row[2], "h264")
            self.assertEqual(meta_row[3], 1)
            self.assertGreaterEqual(meta_row[4], 2)

            # Second run must skip unchanged video incrementally
            indexed2, skipped2 = iv.index_videos_to_sidecar(
                photos_root=photos_root,
                index_conn=index_conn,
                embedder=embedder,
                interval=5.0,
                extract_mode="fps",
            )
            self.assertEqual((indexed2, skipped2), (0, 1))


    def test_declared_pair_does_not_fallback_and_paired_only_filters(self):
        v_shared = make_unit_vec(7)
        hegre_album = "girls/LargePhotoCollections/Hegre.com-Photos/SetNoVideoYet"
        wechat_album = "girls/Photos/Wechat/RandomAlbum"
        bilibili_video = "girls/Videos/Bilibili/LongOpera.mp4"

        albums = {
            hegre_album: [iv.PhotoRecord(1, f"{hegre_album}/01.jpg", hegre_album, v_shared)],
            wechat_album: [iv.PhotoRecord(2, f"{wechat_album}/01.jpg", wechat_album, v_shared)],
        }
        videos = {
            bilibili_video: iv.VideoMeta(
                rel_path=bilibili_video,
                file_name="LongOpera.mp4",
                collection="girls/Videos/Bilibili",
                file_size=1000,
                last_modified=1700000000.0,
                duration_seconds=3600.0,
                width=1920,
                height=1080,
                video_codec="h264",
                audio_codec="aac",
                is_browser_playable=True,
            )
        }
        frames_by_video = {
            bilibili_video: ([10.0, 20.0], [v_shared, make_unit_vec(8)]),
        }

        # Without paired_only: Hegre (declared pair) MUST NOT fall back to Bilibili; Wechat (unpaired) still can match.
        links_all, matches_all = iv.compute_matches(albums, videos, frames_by_video, paired_only=False)
        self.assertEqual([l.album_id for l in links_all], [wechat_album])
        self.assertEqual([m.photo_id for m in matches_all], [2])

        # With paired_only=True: unpaired Wechat album is also skipped.
        links_po, matches_po = iv.compute_matches(albums, videos, frames_by_video, paired_only=True)
        self.assertEqual(links_po, [])
        self.assertEqual(matches_po, [])

    def test_shortlist_k_finds_exact_target_among_many_videos(self):
        album_id = "girls/LargePhotoCollections/Hegre.com-Photos/TargetSet"
        target_vec = make_unit_vec(42)
        albums = {
            album_id: [
                iv.PhotoRecord(10, f"{album_id}/01.jpg", album_id, target_vec),
                iv.PhotoRecord(11, f"{album_id}/02.jpg", album_id, target_vec),
            ]
        }
        videos = {}
        frames_by_video = {}
        target_vp = "girls/Videos/Hegre.com/Clip_27.mp4"
        for i in range(40):
            vp = f"girls/Videos/Hegre.com/Clip_{i:02d}.mp4"
            videos[vp] = iv.VideoMeta(
                rel_path=vp,
                file_name=Path(vp).name,
                collection="girls/Videos/Hegre.com",
                file_size=1000,
                last_modified=1700000000.0,
                duration_seconds=300.0,
                width=1920,
                height=1080,
                video_codec="h264",
                audio_codec="aac",
                is_browser_playable=True,
            )
            if vp == target_vp:
                frames = [make_unit_vec(100 + j) for j in range(40)]
                frames[20] = target_vec
                frames_by_video[vp] = ([float(j * 5) for j in range(40)], frames)
            else:
                frames = [make_unit_vec(1000 + i * 50 + j) for j in range(40)]
                frames_by_video[vp] = ([float(j * 5) for j in range(40)], frames)

        links, matches = iv.compute_matches(albums, videos, frames_by_video, shortlist_k=5, paired_only=True)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].video_path, target_vp)
        self.assertEqual(len(matches), 2)
        self.assertEqual(matches[0].timestamp_seconds, 100.0)


if __name__ == "__main__":
    unittest.main()
