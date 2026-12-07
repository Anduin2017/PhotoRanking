namespace Anduin.PhotoRanking.Models;

public class PhotoVideoMatchDto
{
    public int MatchId { get; init; }
    public int VideoId { get; init; }
    public required string FileName { get; init; }
    public required string FilePath { get; init; }
    public double DurationSeconds { get; init; }
    public int Width { get; init; }
    public int Height { get; init; }
    public string? VideoCodec { get; init; }
    public string? AudioCodec { get; init; }
    public bool IsBrowserPlayable { get; init; }
    public int Rank { get; init; }
    public double TimestampSeconds { get; init; }
    public double ClipStartSeconds { get; init; }
    public double ClipEndSeconds { get; init; }
    public double FrameSimilarity { get; init; }
    public double Confidence { get; init; }
    public required string Source { get; init; }
    public required string StreamUrl { get; init; }
}

public class PhotoVideosResponse
{
    public int PhotoId { get; init; }
    public bool HasVideo { get; init; }
    public List<PhotoVideoMatchDto> Matches { get; init; } = [];
}

public class PhotoVideoBatchRequest
{
    public List<int>? PhotoIds { get; set; }
}

public class PhotoVideoBatchResponse
{
    public List<int> PhotoIdsWithVideo { get; init; } = [];
}

public class AlbumVideoLinkDto
{
    public int LinkId { get; init; }
    public required string AlbumId { get; init; }
    public int VideoId { get; init; }
    public required string FileName { get; init; }
    public required string FilePath { get; init; }
    public double DurationSeconds { get; init; }
    public int Width { get; init; }
    public int Height { get; init; }
    public bool IsBrowserPlayable { get; init; }
    public double Confidence { get; init; }
    public int MatchedPhotoCount { get; init; }
    public int TotalPhotoCount { get; init; }
    public double AverageSimilarity { get; init; }
    public required string Source { get; init; }
    public required string StreamUrl { get; init; }
}
