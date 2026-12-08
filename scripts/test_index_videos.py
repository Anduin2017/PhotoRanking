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


def make_cluster_vec(base: list[float], jitter_seed: int, noise: float = 0.15) -> list[float]:
    jitter = make_unit_vec(jitter_seed, len(base))
    raw = [(1.0 - noise) * b + noise * j for b, j in zip(base, jitter)]
    norm = math.sqrt(sum(v * v for v in raw))
    return [v / norm for v in raw]


def blend_with_cos(base: list[float], ortho_seed: int, target_cos: float) -> list[float]:
    """Construct a unit vector with exact cosine similarity `target_cos` to unit vector `base`."""
    raw_o = make_unit_vec(ortho_seed, len(base))
    proj = sum(b * o for b, o in zip(base, raw_o))
    ortho = [o - proj * b for b, o in zip(base, raw_o)]
    o_norm = math.sqrt(sum(x * x for x in ortho))
    ortho = [x / o_norm for x in ortho]
    sin_part = math.sqrt(max(0.0, 1.0 - target_cos * target_cos))
    return [target_cos * b + sin_part * o for b, o in zip(base, ortho)]


def pack_f32(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


class FakeFrameEmbedder:
    """Deterministic RGB average -> 512-dim unit vector embedder for ffmpeg pipeline tests."""

    def embed_frames(self, raw_frames):
        vectors = []
        for frame in raw_frames:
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
            try:
                iv.init_index_db(index_conn)

                album_id = "girls/LargePhotoCollections/Hegre.com-Photos/Set1"
                video_a = "girls/Videos/Hegre.com/Set1_Main.mp4"
                video_b = "girls/Videos/Hegre.com/Other.mp4"

                base_a = make_unit_vec(10)
                v_t10 = make_cluster_vec(base_a, 101, noise=0.18)
                v_t20 = make_cluster_vec(base_a, 102, noise=0.18)
                v_t30 = make_cluster_vec(base_a, 103, noise=0.18)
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
                self.assertEqual(iv.tier_from_confidence(links[0].confidence), iv.TIER_BLUE)

                self.assertEqual(len(matches), 3)
                ts_by_photo = {m.photo_id: (m.timestamp_seconds, m.clip_start_seconds, m.clip_end_seconds) for m in matches}
                self.assertEqual(ts_by_photo[1], (10.0, 0.0, 25.0))
                self.assertEqual(ts_by_photo[2], (20.0, 5.0, 35.0))
                self.assertEqual(ts_by_photo[3], (30.0, 15.0, 45.0))
                self.assertTrue(all(iv.tier_from_confidence(m.confidence) == iv.TIER_BLUE for m in matches))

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
            finally:
                app_conn.close()
                index_conn.close()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe not installed")
    def test_real_ffmpeg_probe_extract_and_incremental_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            photos_root = Path(tmp) / "photos"
            video_dir = photos_root / "girls" / "Videos" / "Hegre.com"
            video_dir.mkdir(parents=True)
            mp4_path = video_dir / "synthetic.mp4"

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
            try:
                iv.init_index_db(index_conn)
                embedder = FakeFrameEmbedder()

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

                indexed2, skipped2 = iv.index_videos_to_sidecar(
                    photos_root=photos_root,
                    index_conn=index_conn,
                    embedder=embedder,
                    interval=5.0,
                    extract_mode="fps",
                )
                self.assertEqual((indexed2, skipped2), (0, 1))
            finally:
                index_conn.close()

    def test_declared_pair_does_not_fallback_and_paired_only_filters(self):
        base_vec = make_unit_vec(7)
        v1 = make_cluster_vec(base_vec, 71, noise=0.10)
        v2 = make_cluster_vec(base_vec, 72, noise=0.10)
        hegre_album = "girls/LargePhotoCollections/Hegre.com-Photos/SetNoVideoYet"
        wechat_album = "girls/Photos/Wechat/ConsistentShoot"
        bilibili_video = "girls/Videos/Bilibili/ConsistentShoot.mp4"

        albums = {
            hegre_album: [iv.PhotoRecord(1, f"{hegre_album}/01.jpg", hegre_album, v1)],
            wechat_album: [iv.PhotoRecord(2, f"{wechat_album}/01.jpg", wechat_album, v1)],
        }
        videos = {
            bilibili_video: iv.VideoMeta(
                rel_path=bilibili_video,
                file_name="ConsistentShoot.mp4",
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
            bilibili_video: ([10.0, 20.0], [v1, v2]),
        }

        links_all, matches_all = iv.compute_matches(albums, videos, frames_by_video, paired_only=False)
        self.assertEqual([l.album_id for l in links_all], [wechat_album])
        self.assertEqual([m.photo_id for m in matches_all], [2])

        links_po, matches_po = iv.compute_matches(albums, videos, frames_by_video, paired_only=True)
        self.assertEqual(links_po, [])
        self.assertEqual(matches_po, [])

    def test_mean_vector_top2_rejects_accidental_single_frame_noise_and_unmatched_albums(self):
        """
        Verifies key properties of calibrated mean-vector Top-2 matching:
          1. An album whose shoot is genuinely in Clip_27 matches Clip_27 even if Clip_05
             contains one accidental single frame with slightly higher similarity (single-frame noise).
          2. An album whose shoot has NO corresponding video in the pool gets 0 matches
             (never force-matched to unrelated videos).
          3. Duplicate .avi / .mp4 twin encodes prefer browser-playable .mp4 and cap at <= 2 videos.
        """
        target_base = make_unit_vec(42)
        p1 = make_cluster_vec(target_base, 4201, noise=0.15)
        p2 = make_cluster_vec(target_base, 4202, noise=0.15)
        p3 = make_cluster_vec(target_base, 4203, noise=0.15)

        unmatched_base = make_unit_vec(777)
        u1 = make_cluster_vec(unmatched_base, 7701, noise=0.15)
        u2 = make_cluster_vec(unmatched_base, 7702, noise=0.15)
        u3 = make_cluster_vec(unmatched_base, 7703, noise=0.15)

        pos_album = "girls/LargePhotoCollections/FantasticBodies/807"
        neg_album = "girls/LargePhotoCollections/FantasticBodies/999"
        albums = {
            pos_album: [
                iv.PhotoRecord(10, f"{pos_album}/01.jpg", pos_album, p1),
                iv.PhotoRecord(11, f"{pos_album}/02.jpg", pos_album, p2),
                iv.PhotoRecord(12, f"{pos_album}/03.jpg", pos_album, p3),
            ],
            neg_album: [
                iv.PhotoRecord(20, f"{neg_album}/01.jpg", neg_album, u1),
                iv.PhotoRecord(21, f"{neg_album}/02.jpg", neg_album, u2),
                iv.PhotoRecord(22, f"{neg_album}/03.jpg", neg_album, u3),
            ],
        }
        # Populate additional background albums so centering activates (>= 5 albums & >= 5 videos)
        for bg in range(5):
            bg_base = make_unit_vec(900 + bg)
            aid = f"girls/LargePhotoCollections/FantasticBodies/{100 + bg}"
            albums[aid] = [
                iv.PhotoRecord(100 + bg * 3 + k, f"{aid}/{k}.jpg", aid, make_cluster_vec(bg_base, 9500 + bg * 10 + k, 0.15))
                for k in range(3)
            ]

        videos = {}
        frames_by_video = {}
        target_mp4 = "girls/Videos/FantasticBodies/Sorted-Level-A/FantasticBodies-5f53a51b3d7c6.mp4"
        target_avi_dup = "girls/Videos/FantasticBodies/Sorted-Level-A/FantasticBodies-5f53a51b3d7c6.avi"
        decoy_single_frame_vp = "girls/Videos/FantasticBodies/Sorted-Level-A/FantasticBodies-5f53b139e05ac.mp4"

        for i in range(20):
            if i == 17:
                vp = target_mp4
            elif i == 5:
                vp = decoy_single_frame_vp
            else:
                vp = f"girls/Videos/FantasticBodies/Sorted-Level-B/FantasticBodies-{i:012x}.mp4"
            videos[vp] = iv.VideoMeta(
                rel_path=vp,
                file_name=Path(vp).name,
                collection="girls/Videos/FantasticBodies",
                file_size=1000,
                last_modified=1700000000.0,
                duration_seconds=200.0,
                width=1920,
                height=1080,
                video_codec="h264",
                audio_codec="aac",
                is_browser_playable=True,
            )
            if vp == target_mp4:
                frames = [make_cluster_vec(target_base, 5000 + j, noise=0.15) for j in range(40)]
                frames[20] = p1  # timestamp = 100.0s
                frames_by_video[vp] = ([float(j * 5) for j in range(40)], frames)
            else:
                other_base = make_unit_vec(200 + i)
                frames = [make_cluster_vec(other_base, 8000 + i * 50 + j, noise=0.15) for j in range(40)]
                if vp == decoy_single_frame_vp:
                    frames[3] = p1  # Single accidental frame match in an unrelated video
                frames_by_video[vp] = ([float(j * 5) for j in range(40)], frames)

        videos[target_avi_dup] = iv.VideoMeta(
            rel_path=target_avi_dup,
            file_name=Path(target_avi_dup).name,
            collection="girls/Videos/FantasticBodies",
            file_size=900,
            last_modified=1700000000.0,
            duration_seconds=200.0,
            width=1280,
            height=720,
            video_codec="mpeg4",
            audio_codec="mp3",
            is_browser_playable=False,
        )
        frames_by_video[target_avi_dup] = frames_by_video[target_mp4]

        links, matches = iv.compute_matches(albums, videos, frames_by_video, paired_only=True)

        self.assertEqual([l.album_id for l in links], [pos_album])
        self.assertEqual([l.video_path for l in links], [target_mp4])
        self.assertTrue(all(m.video_path == target_mp4 for m in matches))
        self.assertEqual({m.photo_id for m in matches}, {10, 11, 12})
        p10_match = next(m for m in matches if m.photo_id == 10)
        self.assertEqual(p10_match.timestamp_seconds, 100.0)

    def test_name_affinity_and_multiscene_segment_mean(self):
        # 1. Verify name affinity stem/date bonus & cross-slug penalty
        self.assertEqual(
            iv.name_affinity_from_features(
                iv.extract_name_features("CLB/ludaP30"),
                iv.extract_name_features("Sorted-Level-D/ludaP-22_parsed_265.mp4"),
            ),
            (0.06, 0.02),
        )
        self.assertEqual(
            iv.name_affinity_from_features(
                iv.extract_name_features("CLB/sashaM1"),
                iv.extract_name_features("sashaM/sashaM-1_parsed_265.mp4"),
            ),
            (0.08, 0.03),
        )
        self.assertEqual(
            iv.name_affinity_from_features(
                iv.extract_name_features("Stunning_2017-06-09_PRESENTING-NIMFA"),
                iv.extract_name_features("Sorted-Level-B/Stunning-18-2017-06-09-Nimfa-1080.mp4"),
            ),
            (0.08, 0.03),
        )
        self.assertEqual(
            iv.name_affinity_from_features(
                iv.extract_name_features("CLB/monika6"),
                iv.extract_name_features("priora/priora-14-HD_parsed_265.mp4"),
            ),
            (-0.05, 0.0),
        )
        self.assertEqual(
            iv.name_affinity_from_features(
                iv.extract_name_features("CLS/elizabeth14"),
                iv.extract_name_features("Sorted-Level-C/v-10-1-HD_parsed_265.mp4"),
            ),
            (0.0, 0.0),
        )

        # 2. Verify a 90-frame (7.5 min) multi-scene video matches when only a 36-frame scene matches the album
        scene_target = make_unit_vec(55)
        scene_intro = make_unit_vec(56)
        scene_outro = make_unit_vec(57)

        album_id = "girls/LargePhotoCollections/FantasticBodies/500"
        albums = {
            album_id: [
                iv.PhotoRecord(1, f"{album_id}/1.jpg", album_id, make_cluster_vec(scene_target, 551, 0.12)),
                iv.PhotoRecord(2, f"{album_id}/2.jpg", album_id, make_cluster_vec(scene_target, 552, 0.12)),
                iv.PhotoRecord(3, f"{album_id}/3.jpg", album_id, make_cluster_vec(scene_target, 553, 0.12)),
            ]
        }
        vp = "girls/Videos/FantasticBodies/Sorted-Level-A/FantasticBodies-5f53b6e66237c.mp4"
        frames = (
            [make_cluster_vec(scene_intro, 600 + j, 0.10) for j in range(27)]
            + [make_cluster_vec(scene_target, 700 + j, 0.12) for j in range(36)]
            + [make_cluster_vec(scene_outro, 800 + j, 0.10) for j in range(27)]
        )
        videos = {
            vp: iv.VideoMeta(
                rel_path=vp,
                file_name=Path(vp).name,
                collection="girls/Videos/FantasticBodies",
                file_size=1000,
                last_modified=1700000000.0,
                duration_seconds=450.0,
                width=1920,
                height=1080,
                video_codec="h264",
                audio_codec="aac",
                is_browser_playable=True,
            )
        }
        frames_by_video = {vp: ([float(j * 5) for j in range(90)], frames)}

        links, matches = iv.compute_matches(albums, videos, frames_by_video, paired_only=True)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].video_path, vp)
        self.assertEqual(len(matches), 3)
        # All matched timestamps must land inside the middle target scene [135s..310s]
        for m in matches:
            self.assertGreaterEqual(m.timestamp_seconds, 135.0)
            self.assertLessEqual(m.timestamp_seconds, 310.0)

    def test_four_tier_blue_yellow_red_and_hidden_classification(self):
        """
        Verifies the 4-tier confidence bands:
          - Blue   [0.80, 0.99]: perfect match (exact v2 baseline)
          - Yellow [0.60, 0.79]: imperfect / medium match (or medium-frame photo in Blue album)
          - Red    [0.40, 0.59]: weak / long-shot match (or weak-frame photo in Blue/Yellow album)
          - Hidden (0 rows)    : worse than Red -> omitted so UI displays no button
        """
        v_blue_base = make_unit_vec(310)
        v_yellow_base = make_unit_vec(320)
        v_red_base = make_unit_vec(330)
        v_hidden_base = make_unit_vec(340)

        vp_blue = "girls/Videos/Hegre.com/01.mp4"
        vp_yellow = "girls/Videos/Hegre.com/02.mp4"
        vp_red = "girls/Videos/Hegre.com/03.mp4"

        videos = {}
        for vp in (vp_blue, vp_yellow, vp_red):
            videos[vp] = iv.VideoMeta(
                rel_path=vp,
                file_name=Path(vp).name,
                collection="girls/Videos/Hegre.com",
                file_size=1000,
                last_modified=1700000000.0,
                duration_seconds=60.0,
                width=1920,
                height=1080,
                video_codec="h264",
                audio_codec="aac",
                is_browser_playable=True,
            )

        frames_by_video = {
            vp_blue: ([10.0, 20.0, 30.0], [v_blue_base, v_blue_base, v_blue_base]),
            vp_yellow: ([10.0, 20.0, 30.0], [v_yellow_base, v_yellow_base, v_yellow_base]),
            vp_red: ([10.0, 20.0, 30.0], [v_red_base, v_red_base, v_red_base]),
        }

        alb_blue = "girls/LargePhotoCollections/Hegre.com-Photos/101"
        alb_yellow = "girls/LargePhotoCollections/Hegre.com-Photos/102"
        alb_red = "girls/LargePhotoCollections/Hegre.com-Photos/103"
        alb_hidden = "girls/LargePhotoCollections/Hegre.com-Photos/104"

        albums = {
            # Blue album containing: 3 Blue photos (0.92), 1 Yellow photo (0.70), 1 Red photo (0.64), 1 Hidden photo (0.50)
            alb_blue: [
                iv.PhotoRecord(1, f"{alb_blue}/1.jpg", alb_blue, blend_with_cos(v_blue_base, 1001, 0.92)),
                iv.PhotoRecord(2, f"{alb_blue}/2.jpg", alb_blue, blend_with_cos(v_blue_base, 1002, 0.92)),
                iv.PhotoRecord(3, f"{alb_blue}/3.jpg", alb_blue, blend_with_cos(v_blue_base, 1003, 0.92)),
                iv.PhotoRecord(4, f"{alb_blue}/4.jpg", alb_blue, blend_with_cos(v_blue_base, 1004, 0.70)),
                iv.PhotoRecord(5, f"{alb_blue}/5.jpg", alb_blue, blend_with_cos(v_blue_base, 1005, 0.64)),
                iv.PhotoRecord(6, f"{alb_blue}/6.jpg", alb_blue, blend_with_cos(v_blue_base, 1006, 0.50)),
            ],
            # Yellow album: cosine ~0.76 -> r_sim >= 0.78 (< 0.83), p80 = 0.76 (>= 0.74, < 0.79)
            alb_yellow: [
                iv.PhotoRecord(11, f"{alb_yellow}/1.jpg", alb_yellow, blend_with_cos(v_yellow_base, 2001, 0.76)),
                iv.PhotoRecord(12, f"{alb_yellow}/2.jpg", alb_yellow, blend_with_cos(v_yellow_base, 2002, 0.76)),
                iv.PhotoRecord(13, f"{alb_yellow}/3.jpg", alb_yellow, blend_with_cos(v_yellow_base, 2003, 0.76)),
            ],
            # Red album: cosine ~0.70 -> r_sim >= 0.73 (< 0.78), p80 = 0.70 (>= 0.69, < 0.74)
            alb_red: [
                iv.PhotoRecord(21, f"{alb_red}/1.jpg", alb_red, blend_with_cos(v_red_base, 3001, 0.70)),
                iv.PhotoRecord(22, f"{alb_red}/2.jpg", alb_red, blend_with_cos(v_red_base, 3002, 0.70)),
                iv.PhotoRecord(23, f"{alb_red}/3.jpg", alb_red, blend_with_cos(v_red_base, 3003, 0.70)),
            ],
            # Worse-than-Red album -> must get 0 links and 0 photo matches
            alb_hidden: [
                iv.PhotoRecord(31, f"{alb_hidden}/1.jpg", alb_hidden, blend_with_cos(v_hidden_base, 4001, 0.85)),
                iv.PhotoRecord(32, f"{alb_hidden}/2.jpg", alb_hidden, blend_with_cos(v_hidden_base, 4002, 0.85)),
                iv.PhotoRecord(33, f"{alb_hidden}/3.jpg", alb_hidden, blend_with_cos(v_hidden_base, 4003, 0.85)),
            ],
        }

        links, matches = iv.compute_matches(albums, videos, frames_by_video, paired_only=True)
        link_tiers = {l.album_id: iv.tier_from_confidence(l.confidence) for l in links}
        self.assertEqual(
            link_tiers,
            {
                alb_blue: iv.TIER_BLUE,
                alb_yellow: iv.TIER_YELLOW,
                alb_red: iv.TIER_RED,
            },
        )

        photo_tiers = {m.photo_id: iv.tier_from_confidence(m.confidence) for m in matches}
        self.assertEqual(photo_tiers[1], iv.TIER_BLUE)
        self.assertEqual(photo_tiers[2], iv.TIER_BLUE)
        self.assertEqual(photo_tiers[3], iv.TIER_BLUE)
        self.assertEqual(photo_tiers[4], iv.TIER_YELLOW)
        self.assertEqual(photo_tiers[5], iv.TIER_RED)
        self.assertNotIn(6, photo_tiers)  # Hidden (< Red)

        self.assertEqual(photo_tiers[11], iv.TIER_YELLOW)
        self.assertEqual(photo_tiers[21], iv.TIER_RED)
        self.assertNotIn(31, photo_tiers)  # Unmatched album -> hidden

        # Verify --blue-only mode emits strictly Blue matches
        blue_links, blue_matches = iv.compute_matches(
            albums, videos, frames_by_video, paired_only=True, enable_multi_tier=False
        )
        self.assertEqual([l.album_id for l in blue_links], [alb_blue])
        self.assertEqual({m.photo_id for m in blue_matches}, {1, 2, 3})


if __name__ == "__main__":
    unittest.main()
