using Anduin.PhotoRanking.Data;
using Anduin.PhotoRanking.Models;
using EFCoreSecondLevelCacheInterceptor;
using Microsoft.EntityFrameworkCore;

namespace Anduin.PhotoRanking.Services;

public record VideoStreamFile(string FullPath, string ContentType, long FileSize);

public class VideoMatchService(
    AppDbContext context,
    IConfiguration configuration,
    ILogger<VideoMatchService> logger)
{
    public const int MaxBatchSize = 200;

    public async Task<PhotoVideosResponse?> GetPhotoVideosAsync(int photoId, CancellationToken ct = default)
    {
        var exists = await context.Photos
            .AsNoTracking()
            .NotCacheable()
            .AnyAsync(p => p.Id == photoId, ct);

        if (!exists)
        {
            return null;
        }

        return await BuildPhotoVideosResponseAsync(photoId, ct);
    }

    public async Task<PhotoVideoBatchResponse> GetPhotoVideoBatchAsync(IEnumerable<int> photoIds, CancellationToken ct = default)
    {
        var distinctIds = photoIds
            .Where(id => id > 0)
            .Distinct()
            .Take(MaxBatchSize)
            .ToList();

        if (distinctIds.Count == 0)
        {
            return new PhotoVideoBatchResponse();
        }

        var activeRows = await context.PhotoVideoMatches
            .AsNoTracking()
            .NotCacheable()
            .Where(m => distinctIds.Contains(m.PhotoId) && !m.IsRejected)
            .Select(m => new { m.PhotoId, m.Rank, m.Confidence, m.Id })
            .ToListAsync(ct);

        var idsWithVideo = new List<int>();
        var tiers = new Dictionary<int, string>();
        foreach (var group in activeRows.GroupBy(r => r.PhotoId))
        {
            var primary = group
                .OrderBy(r => r.Rank)
                .ThenByDescending(r => r.Confidence)
                .ThenBy(r => r.Id)
                .First();
            idsWithVideo.Add(group.Key);
            tiers[group.Key] = VideoMatchTiers.FromConfidence(primary.Confidence);
        }

        return new PhotoVideoBatchResponse
        {
            PhotoIdsWithVideo = idsWithVideo,
            PhotoVideoTiers = tiers
        };
    }

    public async Task<List<int>> GetPhotoIdsWithVideoAsync(IEnumerable<int> photoIds, CancellationToken ct = default)
    {
        var batch = await GetPhotoVideoBatchAsync(photoIds, ct);
        return batch.PhotoIdsWithVideo;
    }

    public async Task<List<AlbumVideoLinkDto>?> GetAlbumVideosAsync(string albumId, CancellationToken ct = default)
    {
        var exists = await context.Albums
            .AsNoTracking()
            .NotCacheable()
            .AnyAsync(a => a.AlbumId == albumId, ct);

        if (!exists)
        {
            return null;
        }

        var rows = await context.AlbumVideoLinks
            .AsNoTracking()
            .NotCacheable()
            .Include(l => l.Video)
            .Where(l => l.AlbumId == albumId && l.Source != "rejected")
            .OrderByDescending(l => l.Confidence)
            .ThenBy(l => l.VideoId)
            .ToListAsync(ct);

        return rows.Select(l => new AlbumVideoLinkDto
        {
            LinkId = l.Id,
            AlbumId = l.AlbumId,
            VideoId = l.VideoId,
            FileName = l.Video.FileName,
            FilePath = l.Video.FilePath,
            DurationSeconds = l.Video.DurationSeconds,
            Width = l.Video.Width,
            Height = l.Video.Height,
            IsBrowserPlayable = l.Video.IsBrowserPlayable,
            Confidence = l.Confidence,
            MatchTier = VideoMatchTiers.FromConfidence(l.Confidence),
            MatchedPhotoCount = l.MatchedPhotoCount,
            TotalPhotoCount = l.TotalPhotoCount,
            AverageSimilarity = l.AverageSimilarity,
            Source = l.Source,
            StreamUrl = $"/api/videos/{l.VideoId}/stream"
        }).ToList();
    }

    public async Task<PhotoVideosResponse?> RejectMatchAsync(int matchId, CancellationToken ct = default)
    {
        var match = await context.PhotoVideoMatches
            .FirstOrDefaultAsync(m => m.Id == matchId, ct);

        if (match == null)
        {
            return null;
        }

        if (!match.IsRejected)
        {
            var now = DateTime.UtcNow;
            match.IsRejected = true;
            match.RejectedAt = now;
            match.UpdatedAt = now;
            await context.SaveChangesAsync(ct);
        }

        return await BuildPhotoVideosResponseAsync(match.PhotoId, ct);
    }

    public async Task<(VideoStreamFile? File, int? ErrorStatusCode, string? ErrorMessage)> ResolveVideoStreamFileAsync(
        int videoId,
        CancellationToken ct = default)
    {
        var photoRootPath = configuration["PhotoRootPath"];
        if (string.IsNullOrWhiteSpace(photoRootPath))
        {
            return (null, 500, "PhotoRootPath not configured");
        }

        var video = await context.Videos
            .AsNoTracking()
            .NotCacheable()
            .FirstOrDefaultAsync(v => v.Id == videoId, ct);

        if (video == null)
        {
            return (null, 404, "Video not found");
        }

        if (string.IsNullOrWhiteSpace(video.FilePath) || Path.IsPathRooted(video.FilePath))
        {
            logger.LogWarning("Rejected invalid video path for video {VideoId}: {FilePath}", videoId, video.FilePath);
            return (null, 400, "Invalid video file path");
        }

        var normalizedRelative = video.FilePath.Replace('/', Path.DirectorySeparatorChar);
        var fullRoot = Path.GetFullPath(photoRootPath);
        var fullCandidate = Path.GetFullPath(Path.Combine(fullRoot, normalizedRelative));

        if (!IsWithinRoot(fullRoot, fullCandidate))
        {
            logger.LogWarning("Rejected out-of-root video path for video {VideoId}: {FilePath}", videoId, video.FilePath);
            return (null, 400, "Invalid video file path");
        }

        if (!File.Exists(fullCandidate))
        {
            logger.LogWarning("Video file not found on disk for video {VideoId}: {Path}", videoId, fullCandidate);
            return (null, 404, "Video file not found");
        }

        var fileInfo = new FileInfo(fullCandidate);
        var contentType = ResolveVideoContentType(fullCandidate);
        return (new VideoStreamFile(fullCandidate, contentType, fileInfo.Length), null, null);
    }

    public static string ResolveVideoContentType(string filePath)
    {
        var extension = Path.GetExtension(filePath).ToLowerInvariant();
        return extension switch
        {
            ".mp4" or ".m4v" => "video/mp4",
            ".webm" => "video/webm",
            ".mov" => "video/quicktime",
            ".mkv" => "video/x-matroska",
            ".avi" => "video/x-msvideo",
            ".wmv" => "video/x-ms-wmv",
            ".ts" or ".m2ts" => "video/mp2t",
            _ => "application/octet-stream"
        };
    }

    private async Task<PhotoVideosResponse> BuildPhotoVideosResponseAsync(int photoId, CancellationToken ct)
    {
        var matches = await context.PhotoVideoMatches
            .AsNoTracking()
            .NotCacheable()
            .Include(m => m.Video)
            .Where(m => m.PhotoId == photoId && !m.IsRejected)
            .OrderBy(m => m.Rank)
            .ThenByDescending(m => m.Confidence)
            .ThenBy(m => m.Id)
            .ToListAsync(ct);

        var items = matches.Select(m => new PhotoVideoMatchDto
        {
            MatchId = m.Id,
            VideoId = m.VideoId,
            FileName = m.Video.FileName,
            FilePath = m.Video.FilePath,
            DurationSeconds = m.Video.DurationSeconds,
            Width = m.Video.Width,
            Height = m.Video.Height,
            VideoCodec = m.Video.VideoCodec,
            AudioCodec = m.Video.AudioCodec,
            IsBrowserPlayable = m.Video.IsBrowserPlayable,
            Rank = m.Rank,
            TimestampSeconds = m.TimestampSeconds,
            ClipStartSeconds = m.ClipStartSeconds,
            ClipEndSeconds = m.ClipEndSeconds,
            FrameSimilarity = m.FrameSimilarity,
            Confidence = m.Confidence,
            MatchTier = VideoMatchTiers.FromConfidence(m.Confidence),
            Source = m.Source,
            StreamUrl = $"/api/videos/{m.VideoId}/stream"
        }).ToList();

        return new PhotoVideosResponse
        {
            PhotoId = photoId,
            HasVideo = items.Count > 0,
            Matches = items
        };
    }

    private static bool IsWithinRoot(string rootFullPath, string candidateFullPath)
    {
        var relative = Path.GetRelativePath(rootFullPath, candidateFullPath);
        if (string.IsNullOrEmpty(relative) || string.Equals(relative, ".", StringComparison.Ordinal))
        {
            return false;
        }

        if (Path.IsPathRooted(relative))
        {
            return false;
        }

        return !string.Equals(relative, "..", StringComparison.Ordinal) &&
               !relative.StartsWith(".." + Path.DirectorySeparatorChar, StringComparison.Ordinal) &&
               !relative.StartsWith(".." + Path.AltDirectorySeparatorChar, StringComparison.Ordinal);
    }
}
