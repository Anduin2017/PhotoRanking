using Aiursoft.DbTools;
using Anduin.PhotoRanking.Models;
using Microsoft.EntityFrameworkCore;

namespace Anduin.PhotoRanking.Data;

public class  AppDbContext(DbContextOptions options) : DbContext(options), ICanMigrate
{
    public DbSet<Photo> Photos => Set<Photo>();
    public DbSet<Album> Albums => Set<Album>();
    public DbSet<RatingLog> RatingLogs => Set<RatingLog>();
    public DbSet<SystemState> SystemStates => Set<SystemState>();
    public DbSet<PredictionModel> PredictionModels => Set<PredictionModel>();
    public DbSet<Video> Videos => Set<Video>();
    public DbSet<AlbumVideoLink> AlbumVideoLinks => Set<AlbumVideoLink>();
    public DbSet<PhotoVideoMatch> PhotoVideoMatches => Set<PhotoVideoMatch>();

    protected override void OnModelCreating(ModelBuilder modelBuilder)
    {
        base.OnModelCreating(modelBuilder);
        modelBuilder.Entity<Photo>().HasIndex(p => p.EstimatedScore);
        modelBuilder.Entity<Photo>().HasIndex(p => p.IndependentScore);
        modelBuilder.Entity<Photo>().HasIndex(p => p.PredictionUncertainty);
        modelBuilder.Entity<Photo>().HasIndex(p => p.PredictionNovelty);

        modelBuilder.Entity<Video>().HasIndex(v => v.FilePath).IsUnique();
        modelBuilder.Entity<Video>().HasIndex(v => v.Collection);

        modelBuilder.Entity<AlbumVideoLink>().HasIndex(l => new { l.AlbumId, l.VideoId }).IsUnique();
        modelBuilder.Entity<AlbumVideoLink>().HasIndex(l => l.AlbumId);

        modelBuilder.Entity<PhotoVideoMatch>().HasIndex(m => new { m.PhotoId, m.VideoId }).IsUnique();
        modelBuilder.Entity<PhotoVideoMatch>().HasIndex(m => new { m.PhotoId, m.IsRejected, m.Rank });
    }

    public Task MigrateAsync(CancellationToken cancellationToken)
    {
        return Database.MigrateAsync(cancellationToken);
    }

    public Task<bool> CanConnectAsync()
    {
        return Task.FromResult(true);
    }
}
