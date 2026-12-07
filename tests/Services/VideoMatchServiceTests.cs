using Aiursoft.DbTools.Sqlite;
using Anduin.PhotoRanking.Data;
using Anduin.PhotoRanking.Models;
using Anduin.PhotoRanking.Services;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;

namespace Anduin.PhotoRanking.Tests.Services;

[TestClass]
public class VideoMatchServiceTests
{
    private string _tempDir = string.Empty;

    [TestInitialize]
    public void Setup()
    {
        _tempDir = Path.Combine(Path.GetTempPath(), "photoranking-video-tests-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(_tempDir);
    }

    [TestCleanup]
    public void Cleanup()
    {
        if (Directory.Exists(_tempDir))
        {
            try
            {
                Directory.Delete(_tempDir, recursive: true);
            }
            catch
            {
                // Ignore cleanup errors
            }
        }
    }

    [TestMethod]
    public async Task ExternalSqliteWritesAreImmediatelyVisibleEvenWhenSecondLevelCacheIsEnabled()
    {
        var dbPath = Path.Combine(_tempDir, "cached.db");
        var connectionString = $"DataSource={dbPath}";
        var services = new ServiceCollection();
        services.AddLogging();
        services.AddMemoryCache();
        services.AddSingleton<IConfiguration>(new ConfigurationBuilder()
            .AddInMemoryCollection(new Dictionary<string, string?> { ["PhotoRootPath"] = _tempDir })
            .Build());
        services.AddAiurSqliteWithCache<AppDbContext>(
            connectionString: connectionString,
            splitQuery: false,
            allowCache: true);
        services.AddScoped<VideoMatchService>();

        await using var provider = services.BuildServiceProvider();

        using (var initScope = provider.CreateScope())
        {
            var db = initScope.ServiceProvider.GetRequiredService<AppDbContext>();
            await db.Database.MigrateAsync();
            db.Albums.Add(new Album { AlbumId = "girls/Photos/SetA", Name = "SetA", PhotoCount = 1 });
            db.Photos.Add(new Photo { Id = 101, FilePath = "girls/Photos/SetA/001.jpg", AlbumId = "girls/Photos/SetA" });
            await db.SaveChangesAsync();
        }

        // Prime cache when there are no matches yet
        using (var primeScope = provider.CreateScope())
        {
            var svc = primeScope.ServiceProvider.GetRequiredService<VideoMatchService>();
            var before = await svc.GetPhotoVideosAsync(101);
            Assert.IsNotNull(before);
            Assert.IsFalse(before.HasVideo);
            Assert.AreEqual(0, (await svc.GetPhotoIdsWithVideoAsync([101])).Count);
            Assert.AreEqual(0, (await svc.GetAlbumVideosAsync("girls/Photos/SetA"))!.Count);
        }

        // Simulate external Python indexer writing directly to SQLite (bypasses EF Core cache invalidation)
        await using (var rawConn = new SqliteConnection(connectionString))
        {
            await rawConn.OpenAsync();
            await using var cmd = rawConn.CreateCommand();
            cmd.CommandText = """
                INSERT INTO Videos
                    (Id, FilePath, FileName, Collection, FileSize, LastModified, DurationSeconds, Width, Height,
                     VideoCodec, AudioCodec, IsBrowserPlayable, FrameIntervalSeconds, FrameCount, IndexedAt, CreatedAt)
                VALUES
                    (5, 'girls/Videos/SetA/clip.mp4', 'clip.mp4', 'girls/Videos/SetA', 1024, '2026-12-07T00:00:00Z',
                     120.0, 1920, 1080, 'h264', 'aac', 1, 5.0, 24, '2026-12-07T00:00:00Z', '2026-12-07T00:00:00Z');

                INSERT INTO AlbumVideoLinks
                    (AlbumId, VideoId, Confidence, MatchedPhotoCount, TotalPhotoCount, AverageSimilarity, Source, UpdatedAt)
                VALUES
                    ('girls/Photos/SetA', 5, 0.85, 1, 1, 0.88, 'auto', '2026-12-07T00:00:00Z');

                INSERT INTO PhotoVideoMatches
                    (PhotoId, VideoId, Rank, TimestampSeconds, ClipStartSeconds, ClipEndSeconds, FrameSimilarity,
                     Confidence, Source, IsRejected, UpdatedAt)
                VALUES
                    (101, 5, 1, 45.0, 30.0, 60.0, 0.88, 0.85, 'auto', 0, '2026-12-07T00:00:00Z');
                """;
            await cmd.ExecuteNonQueryAsync();
        }

        // Subsequent reads MUST see the newly inserted rows immediately despite AllowCache=true
        using (var readScope = provider.CreateScope())
        {
            var svc = readScope.ServiceProvider.GetRequiredService<VideoMatchService>();
            var after = await svc.GetPhotoVideosAsync(101);
            Assert.IsNotNull(after);
            Assert.IsTrue(after.HasVideo);
            Assert.AreEqual(1, after.Matches.Count);
            Assert.AreEqual(45.0, after.Matches[0].TimestampSeconds);
            Assert.AreEqual("/api/videos/5/stream", after.Matches[0].StreamUrl);

            var batch = await svc.GetPhotoIdsWithVideoAsync([101, 999]);
            CollectionAssert.AreEqual(new[] { 101 }, batch);

            var albumVideos = await svc.GetAlbumVideosAsync("girls/Photos/SetA");
            Assert.IsNotNull(albumVideos);
            Assert.AreEqual(1, albumVideos.Count);
            Assert.AreEqual("clip.mp4", albumVideos[0].FileName);
        }
    }

    [TestMethod]
    public async Task ResolveVideoStreamFileBlocksTraversalAndSiblingPrefixEscape()
    {
        var photosRoot = Path.Combine(_tempDir, "photos");
        var siblingDir = Path.Combine(_tempDir, "photos2");
        Directory.CreateDirectory(Path.Combine(photosRoot, "girls"));
        Directory.CreateDirectory(siblingDir);

        var validFile = Path.Combine(photosRoot, "girls", "ok.mp4");
        var siblingFile = Path.Combine(siblingDir, "secret.mp4");
        await File.WriteAllBytesAsync(validFile, [1, 2, 3, 4]);
        await File.WriteAllBytesAsync(siblingFile, [9, 9, 9, 9]);

        await using var connection = new SqliteConnection("DataSource=:memory:");
        await connection.OpenAsync();
        await using var context = new AppDbContext(new DbContextOptionsBuilder<AppDbContext>().UseSqlite(connection).Options);
        await context.Database.MigrateAsync();

        context.Videos.AddRange(
            new Video { Id = 1, FilePath = "girls/ok.mp4", FileName = "ok.mp4", IsBrowserPlayable = true },
            new Video { Id = 2, FilePath = "../photos2/secret.mp4", FileName = "secret.mp4", IsBrowserPlayable = true },
            new Video { Id = 3, FilePath = siblingFile, FileName = "abs.mp4", IsBrowserPlayable = true },
            new Video { Id = 4, FilePath = "girls/missing.mp4", FileName = "missing.mp4", IsBrowserPlayable = true });
        await context.SaveChangesAsync();

        var config = new ConfigurationBuilder()
            .AddInMemoryCollection(new Dictionary<string, string?> { ["PhotoRootPath"] = photosRoot })
            .Build();
        var service = new VideoMatchService(context, config, LoggerFactory.Create(_ => { }).CreateLogger<VideoMatchService>());

        var ok = await service.ResolveVideoStreamFileAsync(1);
        Assert.IsNotNull(ok.File);
        Assert.AreEqual("video/mp4", ok.File.ContentType);
        Assert.AreEqual(4L, ok.File.FileSize);

        var sibling = await service.ResolveVideoStreamFileAsync(2);
        Assert.IsNull(sibling.File);
        Assert.AreEqual(400, sibling.ErrorStatusCode);

        var absolute = await service.ResolveVideoStreamFileAsync(3);
        Assert.IsNull(absolute.File);
        Assert.AreEqual(400, absolute.ErrorStatusCode);

        var missing = await service.ResolveVideoStreamFileAsync(4);
        Assert.IsNull(missing.File);
        Assert.AreEqual(404, missing.ErrorStatusCode);
    }
}
