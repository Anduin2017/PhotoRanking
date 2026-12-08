using System.Net;
using System.Net.Http.Headers;
using System.Text;
using Aiursoft.DbTools;
using Anduin.PhotoRanking.Data;
using Anduin.PhotoRanking.Models;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using static Aiursoft.WebTools.Extends;

namespace Anduin.PhotoRanking.Tests.IntegrationTests;

[TestClass]
public class VideosControllerTests
{
    private readonly int _port;
    private readonly HttpClient _http;
    private readonly string _photoRoot;
    private IHost? _server;

    public VideosControllerTests()
    {
        _port = TestPortAllocator.GetAvailablePort();
        _http = new HttpClient
        {
            BaseAddress = new Uri($"http://localhost:{_port}")
        };
        _photoRoot = Path.Combine(Path.GetTempPath(), "photoranking-video-ctrl-" + Guid.NewGuid().ToString("N"));
    }

    [TestInitialize]
    public async Task CreateServer()
    {
        Directory.CreateDirectory(Path.Combine(_photoRoot, "girls", "Videos", "Hegre.com"));
        _server = await AppAsync<TestStartup>([$"--PhotoRootPath={_photoRoot}"], port: _port);
        await _server.UpdateDbAsync<AppDbContext>();
        await _server.StartAsync();
    }

    [TestCleanup]
    public async Task CleanServer()
    {
        if (_server != null)
        {
            await _server.StopAsync();
            _server.Dispose();
        }

        if (Directory.Exists(_photoRoot))
        {
            try
            {
                Directory.Delete(_photoRoot, recursive: true);
            }
            catch
            {
                // Ignore cleanup errors
            }
        }

        var testDbFiles = Directory.GetFiles(".", "test-db-*.db*");
        foreach (var file in testDbFiles)
        {
            try
            {
                File.Delete(file);
            }
            catch
            {
                // Ignore cleanup errors
            }
        }
    }

    [TestMethod]
    public async Task PhotoVideosBatchAlbumAndRejectWorkflowWorksEndToEnd()
    {
        var albumId = "girls/LargePhotoCollections/Hegre.com-Photos/ModelA";
        using (var scope = _server!.Services.CreateScope())
        {
            var db = scope.ServiceProvider.GetRequiredService<AppDbContext>();
            db.Albums.Add(new Album { AlbumId = albumId, Name = "ModelA", PhotoCount = 3 });
            db.Photos.AddRange(
                new Photo { Id = 10, FilePath = $"{albumId}/001.jpg", AlbumId = albumId },
                new Photo { Id = 11, FilePath = $"{albumId}/002.jpg", AlbumId = albumId },
                new Photo { Id = 12, FilePath = $"{albumId}/003.jpg", AlbumId = albumId });
            db.Videos.AddRange(
                new Video
                {
                    Id = 1,
                    FilePath = "girls/Videos/Hegre.com/ModelA_Main.mp4",
                    FileName = "ModelA_Main.mp4",
                    Collection = "girls/Videos/Hegre.com",
                    DurationSeconds = 300,
                    Width = 1920,
                    Height = 1080,
                    VideoCodec = "h264",
                    AudioCodec = "aac",
                    IsBrowserPlayable = true
                },
                new Video
                {
                    Id = 2,
                    FilePath = "girls/Videos/Hegre.com/ModelA_Alt.mp4",
                    FileName = "ModelA_Alt.mp4",
                    Collection = "girls/Videos/Hegre.com",
                    DurationSeconds = 180,
                    Width = 1280,
                    Height = 720,
                    VideoCodec = "h264",
                    AudioCodec = "aac",
                    IsBrowserPlayable = true
                });
            db.AlbumVideoLinks.AddRange(
                new AlbumVideoLink
                {
                    AlbumId = albumId,
                    VideoId = 1,
                    Confidence = 0.89,
                    MatchedPhotoCount = 15,
                    TotalPhotoCount = 20,
                    AverageSimilarity = 0.87,
                    Source = "auto"
                },
                new AlbumVideoLink
                {
                    AlbumId = albumId,
                    VideoId = 2,
                    Confidence = 0.50,
                    MatchedPhotoCount = 2,
                    TotalPhotoCount = 20,
                    AverageSimilarity = 0.70,
                    Source = "rejected"
                });
            db.PhotoVideoMatches.AddRange(
                new PhotoVideoMatch
                {
                    Id = 100,
                    PhotoId = 10,
                    VideoId = 1,
                    Rank = 1,
                    TimestampSeconds = 75,
                    ClipStartSeconds = 60,
                    ClipEndSeconds = 90,
                    FrameSimilarity = 0.89,
                    Confidence = 0.86,
                    Source = "auto"
                },
                new PhotoVideoMatch
                {
                    Id = 101,
                    PhotoId = 10,
                    VideoId = 2,
                    Rank = 2,
                    TimestampSeconds = 20,
                    ClipStartSeconds = 5,
                    ClipEndSeconds = 35,
                    FrameSimilarity = 0.78,
                    Confidence = 0.72,
                    Source = "auto"
                },
                new PhotoVideoMatch
                {
                    Id = 102,
                    PhotoId = 12,
                    VideoId = 2,
                    Rank = 1,
                    TimestampSeconds = 15,
                    ClipStartSeconds = 0,
                    ClipEndSeconds = 30,
                    FrameSimilarity = 0.65,
                    Confidence = 0.48,
                    Source = "auto"
                });
            await db.SaveChangesAsync();
        }

        // Single photo matches (Rank 1 = blue, Rank 2 = yellow)
        var singleRes = await _http.GetAsync("/api/videos/photos/10");
        Assert.AreEqual(HttpStatusCode.OK, singleRes.StatusCode);
        var singleJson = JObject.Parse(await singleRes.Content.ReadAsStringAsync());
        Assert.IsTrue(singleJson["hasVideo"]!.Value<bool>());
        Assert.AreEqual(2, singleJson["matches"]!.Count());
        Assert.AreEqual(100, singleJson["matches"]![0]!["matchId"]!.Value<int>());
        Assert.AreEqual("blue", singleJson["matches"]![0]!["matchTier"]!.Value<string>());
        Assert.AreEqual("yellow", singleJson["matches"]![1]!["matchTier"]!.Value<string>());
        Assert.AreEqual("/api/videos/1/stream", singleJson["matches"]![0]!["streamUrl"]!.Value<string>());

        // Weak match photo -> red
        var weakRes = await _http.GetAsync("/api/videos/photos/12");
        Assert.AreEqual(HttpStatusCode.OK, weakRes.StatusCode);
        var weakJson = JObject.Parse(await weakRes.Content.ReadAsStringAsync());
        Assert.AreEqual("red", weakJson["matches"]![0]!["matchTier"]!.Value<string>());

        // Nonexistent photo -> 404
        var missingPhotoRes = await _http.GetAsync("/api/videos/photos/9999");
        Assert.AreEqual(HttpStatusCode.NotFound, missingPhotoRes.StatusCode);

        // Batch endpoint returns both photoIdsWithVideo and photoVideoTiers
        var batchBody = new StringContent(
            JsonConvert.SerializeObject(new { photoIds = new[] { 10, 11, 12, 10 } }),
            Encoding.UTF8,
            "application/json");
        var batchRes = await _http.PostAsync("/api/videos/photos/batch", batchBody);
        Assert.AreEqual(HttpStatusCode.OK, batchRes.StatusCode);
        var batchJson = JObject.Parse(await batchRes.Content.ReadAsStringAsync());
        var ids = batchJson["photoIdsWithVideo"]!.Select(x => x.Value<int>()).OrderBy(x => x).ToList();
        CollectionAssert.AreEqual(new[] { 10, 12 }, ids);
        Assert.AreEqual("blue", batchJson["photoVideoTiers"]!["10"]!.Value<string>());
        Assert.AreEqual("red", batchJson["photoVideoTiers"]!["12"]!.Value<string>());

        // Batch limit enforcement
        var tooManyBody = new StringContent(
            JsonConvert.SerializeObject(new { photoIds = Enumerable.Range(1, 201).ToArray() }),
            Encoding.UTF8,
            "application/json");
        var tooManyRes = await _http.PostAsync("/api/videos/photos/batch", tooManyBody);
        Assert.AreEqual(HttpStatusCode.BadRequest, tooManyRes.StatusCode);

        // Album linked videos (excludes rejected, includes matchTier)
        var albumRes = await _http.GetAsync($"/api/videos/albums/{Uri.EscapeDataString(albumId)}");
        Assert.AreEqual(HttpStatusCode.OK, albumRes.StatusCode);
        var albumJson = JArray.Parse(await albumRes.Content.ReadAsStringAsync());
        Assert.AreEqual(1, albumJson.Count);
        Assert.AreEqual("ModelA_Main.mp4", albumJson[0]["fileName"]!.Value<string>());
        Assert.AreEqual("blue", albumJson[0]["matchTier"]!.Value<string>());

        // Reject rank 1 (blue) match -> rank 2 (yellow) becomes primary in both single and batch APIs!
        var reject1 = await _http.PostAsync("/api/videos/matches/100/reject", null);
        Assert.AreEqual(HttpStatusCode.OK, reject1.StatusCode);
        var afterReject1 = JObject.Parse(await reject1.Content.ReadAsStringAsync());
        Assert.IsTrue(afterReject1["hasVideo"]!.Value<bool>());
        Assert.AreEqual(1, afterReject1["matches"]!.Count());
        Assert.AreEqual(101, afterReject1["matches"]![0]!["matchId"]!.Value<int>());
        Assert.AreEqual("yellow", afterReject1["matches"]![0]!["matchTier"]!.Value<string>());

        var batchMidBody = new StringContent(
            JsonConvert.SerializeObject(new { photoIds = new[] { 10 } }),
            Encoding.UTF8,
            "application/json");
        var batchMidRes = await _http.PostAsync("/api/videos/photos/batch", batchMidBody);
        var batchMidJson = JObject.Parse(await batchMidRes.Content.ReadAsStringAsync());
        Assert.AreEqual("yellow", batchMidJson["photoVideoTiers"]!["10"]!.Value<string>());

        // Reject rank 2 match -> photo 10 now has no video in both single and batch APIs
        var reject2 = await _http.PostAsync("/api/videos/matches/101/reject", null);
        Assert.AreEqual(HttpStatusCode.OK, reject2.StatusCode);
        var afterReject2 = JObject.Parse(await reject2.Content.ReadAsStringAsync());
        Assert.IsFalse(afterReject2["hasVideo"]!.Value<bool>());
        Assert.AreEqual(0, afterReject2["matches"]!.Count());

        var batchAfterBody = new StringContent(
            JsonConvert.SerializeObject(new { photoIds = new[] { 10, 11 } }),
            Encoding.UTF8,
            "application/json");
        var batchAfterRes = await _http.PostAsync("/api/videos/photos/batch", batchAfterBody);
        var batchAfterJson = JObject.Parse(await batchAfterRes.Content.ReadAsStringAsync());
        Assert.AreEqual(0, batchAfterJson["photoIdsWithVideo"]!.Count());
    }

    [TestMethod]
    public async Task StreamVideoSupportsHttpRange206PartialContentAndRejectsTraversal()
    {
        var videoRelPath = "girls/Videos/Hegre.com/sample.mp4";
        var videoDiskPath = Path.Combine(_photoRoot, videoRelPath);
        var payload = new byte[4096];
        for (var i = 0; i < payload.Length; i++)
        {
            payload[i] = (byte)(i % 251);
        }
        await File.WriteAllBytesAsync(videoDiskPath, payload);

        using (var scope = _server!.Services.CreateScope())
        {
            var db = scope.ServiceProvider.GetRequiredService<AppDbContext>();
            db.Videos.AddRange(
                new Video
                {
                    Id = 50,
                    FilePath = videoRelPath,
                    FileName = "sample.mp4",
                    FileSize = payload.Length,
                    DurationSeconds = 60,
                    IsBrowserPlayable = true
                },
                new Video
                {
                    Id = 51,
                    FilePath = "../../etc/passwd",
                    FileName = "passwd",
                    IsBrowserPlayable = false
                });
            await db.SaveChangesAsync();
        }

        // Full GET
        var fullRes = await _http.GetAsync("/api/videos/50/stream");
        Assert.AreEqual(HttpStatusCode.OK, fullRes.StatusCode);
        Assert.AreEqual("video/mp4", fullRes.Content.Headers.ContentType?.MediaType);
        Assert.IsTrue(fullRes.Headers.AcceptRanges.Contains("bytes"));
        var fullBytes = await fullRes.Content.ReadAsByteArrayAsync();
        CollectionAssert.AreEqual(payload, fullBytes);

        // HTTP Range request -> 206 Partial Content
        using var rangeReq = new HttpRequestMessage(HttpMethod.Get, "/api/videos/50/stream");
        rangeReq.Headers.Range = new RangeHeaderValue(100, 1123);
        var rangeRes = await _http.SendAsync(rangeReq);
        Assert.AreEqual(HttpStatusCode.PartialContent, rangeRes.StatusCode);
        Assert.AreEqual("video/mp4", rangeRes.Content.Headers.ContentType?.MediaType);
        Assert.AreEqual(1024L, rangeRes.Content.Headers.ContentLength);
        Assert.AreEqual(100L, rangeRes.Content.Headers.ContentRange?.From);
        Assert.AreEqual(1123L, rangeRes.Content.Headers.ContentRange?.To);
        Assert.AreEqual(4096L, rangeRes.Content.Headers.ContentRange?.Length);
        var sliceBytes = await rangeRes.Content.ReadAsByteArrayAsync();
        CollectionAssert.AreEqual(payload[100..1124], sliceBytes);

        // Traversal blocked with 400
        var evilRes = await _http.GetAsync("/api/videos/51/stream");
        Assert.AreEqual(HttpStatusCode.BadRequest, evilRes.StatusCode);

        // Missing video -> 404
        var missingRes = await _http.GetAsync("/api/videos/99999/stream");
        Assert.AreEqual(HttpStatusCode.NotFound, missingRes.StatusCode);
    }
}
