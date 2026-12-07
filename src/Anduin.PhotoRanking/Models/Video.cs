using System.ComponentModel.DataAnnotations;
using System.ComponentModel.DataAnnotations.Schema;

namespace Anduin.PhotoRanking.Models;

public class Video
{
    [Key]
    public int Id { get; init; }

    /// <summary>
    /// 视频在 PhotoRootPath 下的相对路径（使用 / 分隔）。
    /// </summary>
    [MaxLength(1000)]
    public required string FilePath { get; set; }

    [MaxLength(300)]
    public required string FileName { get; set; }

    /// <summary>
    /// 所属目录/集合标识（如 girls/Videos/Hegre.com），用于分组与离线匹配先验。
    /// </summary>
    [MaxLength(200)]
    public string? Collection { get; set; }

    public long FileSize { get; set; }

    public DateTime LastModified { get; set; } = DateTime.UtcNow;

    public double DurationSeconds { get; set; }

    public int Width { get; set; }

    public int Height { get; set; }

    [MaxLength(64)]
    public string? VideoCodec { get; set; }

    [MaxLength(64)]
    public string? AudioCodec { get; set; }

    public bool IsBrowserPlayable { get; set; }

    public double FrameIntervalSeconds { get; set; } = 5.0;

    public int FrameCount { get; set; }

    public DateTime? IndexedAt { get; set; }

    public DateTime CreatedAt { get; init; } = DateTime.UtcNow;

    [InverseProperty(nameof(PhotoVideoMatch.Video))]
    public IEnumerable<PhotoVideoMatch> PhotoMatches { get; init; } = new List<PhotoVideoMatch>();

    [InverseProperty(nameof(AlbumVideoLink.Video))]
    public IEnumerable<AlbumVideoLink> AlbumLinks { get; init; } = new List<AlbumVideoLink>();
}
