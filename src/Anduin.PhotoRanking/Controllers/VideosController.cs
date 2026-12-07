using Anduin.PhotoRanking.Models;
using Anduin.PhotoRanking.Services;
using Microsoft.AspNetCore.Mvc;

namespace Anduin.PhotoRanking.Controllers;

[ApiController]
[Route("api/videos")]
public class VideosController(VideoMatchService videoMatchService) : ControllerBase
{
    [HttpGet("photos/{photoId:int}")]
    [ResponseCache(NoStore = true, Location = ResponseCacheLocation.None)]
    public async Task<ActionResult<PhotoVideosResponse>> GetPhotoVideos(int photoId, CancellationToken ct)
    {
        var result = await videoMatchService.GetPhotoVideosAsync(photoId, ct);
        if (result == null)
        {
            return NotFound();
        }

        return Ok(result);
    }

    [HttpPost("photos/batch")]
    [ResponseCache(NoStore = true, Location = ResponseCacheLocation.None)]
    public async Task<ActionResult<PhotoVideoBatchResponse>> GetPhotoVideosBatch(
        [FromBody] PhotoVideoBatchRequest? request,
        CancellationToken ct)
    {
        if (request?.PhotoIds == null)
        {
            return BadRequest(new { error = "photoIds is required." });
        }

        if (request.PhotoIds.Count > VideoMatchService.MaxBatchSize)
        {
            return BadRequest(new { error = $"At most {VideoMatchService.MaxBatchSize} photoIds are allowed per request." });
        }

        var idsWithVideo = await videoMatchService.GetPhotoIdsWithVideoAsync(request.PhotoIds, ct);
        return Ok(new PhotoVideoBatchResponse
        {
            PhotoIdsWithVideo = idsWithVideo
        });
    }

    [HttpGet("albums/{*albumId}")]
    [ResponseCache(NoStore = true, Location = ResponseCacheLocation.None)]
    public async Task<ActionResult<List<AlbumVideoLinkDto>>> GetAlbumVideos(string albumId, CancellationToken ct)
    {
        var decodedAlbumId = Uri.UnescapeDataString(albumId);
        var links = await videoMatchService.GetAlbumVideosAsync(decodedAlbumId, ct);
        if (links == null)
        {
            return NotFound();
        }

        return Ok(links);
    }

    [HttpPost("matches/{matchId:int}/reject")]
    [ResponseCache(NoStore = true, Location = ResponseCacheLocation.None)]
    public async Task<ActionResult<PhotoVideosResponse>> RejectMatch(int matchId, CancellationToken ct)
    {
        var updated = await videoMatchService.RejectMatchAsync(matchId, ct);
        if (updated == null)
        {
            return NotFound();
        }

        return Ok(updated);
    }

    [HttpGet("{videoId:int}/stream")]
    public async Task<IActionResult> StreamVideo(int videoId, CancellationToken ct)
    {
        var (file, errorStatusCode, errorMessage) = await videoMatchService.ResolveVideoStreamFileAsync(videoId, ct);
        if (file == null)
        {
            return StatusCode(errorStatusCode ?? 404, new { error = errorMessage ?? "Video unavailable." });
        }

        return PhysicalFile(file.FullPath, file.ContentType, enableRangeProcessing: true);
    }
}
