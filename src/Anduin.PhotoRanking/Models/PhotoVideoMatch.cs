using System.ComponentModel.DataAnnotations;
using System.ComponentModel.DataAnnotations.Schema;
using System.Diagnostics.CodeAnalysis;
using Newtonsoft.Json;

namespace Anduin.PhotoRanking.Models;

public class PhotoVideoMatch
{
    [Key]
    public int Id { get; init; }

    public int PhotoId { get; set; }

    [JsonIgnore]
    [ForeignKey(nameof(PhotoId))]
    [NotNull]
    public Photo? Photo { get; init; }

    public int VideoId { get; set; }

    [JsonIgnore]
    [ForeignKey(nameof(VideoId))]
    [NotNull]
    public Video? Video { get; init; }

    /// <summary>
    /// 候选排序（1 为主匹配，2/3 为备选候选）。
    /// </summary>
    public int Rank { get; set; } = 1;

    /// <summary>
    /// 最接近照片的视频时间点（秒）。
    /// </summary>
    public double TimestampSeconds { get; set; }

    /// <summary>
    /// 推荐片段起点（默认 max(0, TimestampSeconds - 15)）。
    /// </summary>
    public double ClipStartSeconds { get; set; }

    /// <summary>
    /// 推荐片段终点（默认 min(DurationSeconds, TimestampSeconds + 15)）。
    /// </summary>
    public double ClipEndSeconds { get; set; }

    /// <summary>
    /// 关键帧与照片的原始 CLIP 余弦相似度。
    /// </summary>
    public double FrameSimilarity { get; set; }

    /// <summary>
    /// 综合置信度（结合帧相似度、相册级投票先验与时序平滑）。
    /// </summary>
    public double Confidence { get; set; }

    /// <summary>
    /// 匹配来源：auto / manual。
    /// </summary>
    [MaxLength(32)]
    public string Source { get; set; } = "auto";

    /// <summary>
    /// 用户标记为「匹配有误」后保持隐藏，且离线重跑索引时保留此标记不覆盖。
    /// </summary>
    public bool IsRejected { get; set; }

    public DateTime? RejectedAt { get; set; }

    public DateTime UpdatedAt { get; set; } = DateTime.UtcNow;
}
