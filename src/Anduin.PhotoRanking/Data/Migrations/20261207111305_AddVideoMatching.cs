using System;
using Microsoft.EntityFrameworkCore.Migrations;

#nullable disable

namespace Anduin.PhotoRanking.Data.Migrations
{
    /// <inheritdoc />
    public partial class AddVideoMatching : Migration
    {
        /// <inheritdoc />
        protected override void Up(MigrationBuilder migrationBuilder)
        {
            migrationBuilder.CreateTable(
                name: "Videos",
                columns: table => new
                {
                    Id = table.Column<int>(type: "INTEGER", nullable: false)
                        .Annotation("Sqlite:Autoincrement", true),
                    FilePath = table.Column<string>(type: "TEXT", maxLength: 1000, nullable: false),
                    FileName = table.Column<string>(type: "TEXT", maxLength: 300, nullable: false),
                    Collection = table.Column<string>(type: "TEXT", maxLength: 200, nullable: true),
                    FileSize = table.Column<long>(type: "INTEGER", nullable: false),
                    LastModified = table.Column<DateTime>(type: "TEXT", nullable: false),
                    DurationSeconds = table.Column<double>(type: "REAL", nullable: false),
                    Width = table.Column<int>(type: "INTEGER", nullable: false),
                    Height = table.Column<int>(type: "INTEGER", nullable: false),
                    VideoCodec = table.Column<string>(type: "TEXT", maxLength: 64, nullable: true),
                    AudioCodec = table.Column<string>(type: "TEXT", maxLength: 64, nullable: true),
                    IsBrowserPlayable = table.Column<bool>(type: "INTEGER", nullable: false),
                    FrameIntervalSeconds = table.Column<double>(type: "REAL", nullable: false),
                    FrameCount = table.Column<int>(type: "INTEGER", nullable: false),
                    IndexedAt = table.Column<DateTime>(type: "TEXT", nullable: true),
                    CreatedAt = table.Column<DateTime>(type: "TEXT", nullable: false)
                },
                constraints: table =>
                {
                    table.PrimaryKey("PK_Videos", x => x.Id);
                });

            migrationBuilder.CreateTable(
                name: "AlbumVideoLinks",
                columns: table => new
                {
                    Id = table.Column<int>(type: "INTEGER", nullable: false)
                        .Annotation("Sqlite:Autoincrement", true),
                    AlbumId = table.Column<string>(type: "TEXT", maxLength: 500, nullable: false),
                    VideoId = table.Column<int>(type: "INTEGER", nullable: false),
                    Confidence = table.Column<double>(type: "REAL", nullable: false),
                    MatchedPhotoCount = table.Column<int>(type: "INTEGER", nullable: false),
                    TotalPhotoCount = table.Column<int>(type: "INTEGER", nullable: false),
                    AverageSimilarity = table.Column<double>(type: "REAL", nullable: false),
                    Source = table.Column<string>(type: "TEXT", maxLength: 32, nullable: false),
                    UpdatedAt = table.Column<DateTime>(type: "TEXT", nullable: false)
                },
                constraints: table =>
                {
                    table.PrimaryKey("PK_AlbumVideoLinks", x => x.Id);
                    table.ForeignKey(
                        name: "FK_AlbumVideoLinks_Albums_AlbumId",
                        column: x => x.AlbumId,
                        principalTable: "Albums",
                        principalColumn: "AlbumId",
                        onDelete: ReferentialAction.Cascade);
                    table.ForeignKey(
                        name: "FK_AlbumVideoLinks_Videos_VideoId",
                        column: x => x.VideoId,
                        principalTable: "Videos",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Cascade);
                });

            migrationBuilder.CreateTable(
                name: "PhotoVideoMatches",
                columns: table => new
                {
                    Id = table.Column<int>(type: "INTEGER", nullable: false)
                        .Annotation("Sqlite:Autoincrement", true),
                    PhotoId = table.Column<int>(type: "INTEGER", nullable: false),
                    VideoId = table.Column<int>(type: "INTEGER", nullable: false),
                    Rank = table.Column<int>(type: "INTEGER", nullable: false),
                    TimestampSeconds = table.Column<double>(type: "REAL", nullable: false),
                    ClipStartSeconds = table.Column<double>(type: "REAL", nullable: false),
                    ClipEndSeconds = table.Column<double>(type: "REAL", nullable: false),
                    FrameSimilarity = table.Column<double>(type: "REAL", nullable: false),
                    Confidence = table.Column<double>(type: "REAL", nullable: false),
                    Source = table.Column<string>(type: "TEXT", maxLength: 32, nullable: false),
                    IsRejected = table.Column<bool>(type: "INTEGER", nullable: false),
                    RejectedAt = table.Column<DateTime>(type: "TEXT", nullable: true),
                    UpdatedAt = table.Column<DateTime>(type: "TEXT", nullable: false)
                },
                constraints: table =>
                {
                    table.PrimaryKey("PK_PhotoVideoMatches", x => x.Id);
                    table.ForeignKey(
                        name: "FK_PhotoVideoMatches_Photos_PhotoId",
                        column: x => x.PhotoId,
                        principalTable: "Photos",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Cascade);
                    table.ForeignKey(
                        name: "FK_PhotoVideoMatches_Videos_VideoId",
                        column: x => x.VideoId,
                        principalTable: "Videos",
                        principalColumn: "Id",
                        onDelete: ReferentialAction.Cascade);
                });

            migrationBuilder.CreateIndex(
                name: "IX_AlbumVideoLinks_AlbumId",
                table: "AlbumVideoLinks",
                column: "AlbumId");

            migrationBuilder.CreateIndex(
                name: "IX_AlbumVideoLinks_AlbumId_VideoId",
                table: "AlbumVideoLinks",
                columns: new[] { "AlbumId", "VideoId" },
                unique: true);

            migrationBuilder.CreateIndex(
                name: "IX_AlbumVideoLinks_VideoId",
                table: "AlbumVideoLinks",
                column: "VideoId");

            migrationBuilder.CreateIndex(
                name: "IX_PhotoVideoMatches_PhotoId_IsRejected_Rank",
                table: "PhotoVideoMatches",
                columns: new[] { "PhotoId", "IsRejected", "Rank" });

            migrationBuilder.CreateIndex(
                name: "IX_PhotoVideoMatches_PhotoId_VideoId",
                table: "PhotoVideoMatches",
                columns: new[] { "PhotoId", "VideoId" },
                unique: true);

            migrationBuilder.CreateIndex(
                name: "IX_PhotoVideoMatches_VideoId",
                table: "PhotoVideoMatches",
                column: "VideoId");

            migrationBuilder.CreateIndex(
                name: "IX_Videos_Collection",
                table: "Videos",
                column: "Collection");

            migrationBuilder.CreateIndex(
                name: "IX_Videos_FilePath",
                table: "Videos",
                column: "FilePath",
                unique: true);
        }

        /// <inheritdoc />
        protected override void Down(MigrationBuilder migrationBuilder)
        {
            migrationBuilder.DropTable(
                name: "AlbumVideoLinks");

            migrationBuilder.DropTable(
                name: "PhotoVideoMatches");

            migrationBuilder.DropTable(
                name: "Videos");
        }
    }
}
