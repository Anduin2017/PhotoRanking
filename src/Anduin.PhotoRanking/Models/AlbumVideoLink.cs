using System.ComponentModel.DataAnnotations;
using System.ComponentModel.DataAnnotations.Schema;
using System.Diagnostics.CodeAnalysis;
using Newtonsoft.Json;

namespace Anduin.PhotoRanking.Models;

public class AlbumVideoLink
{
    [Key]
    public int Id { get; init; }

    [MaxLength(500)]
    public required string AlbumId { get; set; }

    [JsonIgnore]
    [ForeignKey(nameof(AlbumId))]
    [NotNull]
    public Album? Album { get; init; }

    public int VideoId { get; set; }

    [JsonIgnore]
    [ForeignKey(nameof(VideoId))]
    [NotNull]
    public Video? Video { get; init; }

    public double Confidence { get; set; }

    public int MatchedPhotoCount { get; set; }

    public int TotalPhotoCount { get; set; }

    public double AverageSimilarity { get; set; }

    /// <summary>
    /// 关联来源：auto / manual / rejected。
    /// </summary>
    [MaxLength(32)]
    public string Source { get; set; } = "auto";

    public DateTime UpdatedAt { get; set; } = DateTime.UtcNow;
}
