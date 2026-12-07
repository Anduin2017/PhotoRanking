import { Component, OnDestroy, OnInit } from '@angular/core';
import { CommonModule } from '@angular/common';
import { ActivatedRoute, Router } from '@angular/router';
import { FormsModule } from '@angular/forms';
import { Subscription } from 'rxjs';
import { Album, AlbumVideoLink, Photo, PhotoService, PhotoVideoMatch } from '../../services/photo';
import { PhotoViewerComponent } from '../photo-viewer/photo-viewer';
import { PhotoVideoOverlayComponent } from '../photo-video-overlay/photo-video-overlay';

@Component({
  selector: 'app-album',
  standalone: true,
  imports: [CommonModule, FormsModule, PhotoViewerComponent, PhotoVideoOverlayComponent],
  templateUrl: './album.html',
  styleUrl: './album.css',
})
export class AlbumComponent implements OnInit, OnDestroy {
  albumId: string = '';
  album: Album | null = null;
  photos: Photo[] = [];
  videoPhotoIds = new Set<number>();
  albumVideos: AlbumVideoLink[] = [];
  activeAlbumVideoMatches: PhotoVideoMatch[] = [];
  isLoading = true;
  sortBy: string = 'filename';

  viewerOpen = false;
  initialPhotoId: number | null = null;
  dedupSimilarity: number = 93;
  private videoClearedSub: Subscription | null = null;

  constructor(private route: ActivatedRoute, public photoService: PhotoService, private router: Router) { }

  ngOnInit() {
    this.videoClearedSub = this.photoService.photoVideoCleared$?.subscribe(photoId => {
      this.videoPhotoIds.delete(photoId);
    }) ?? null;

    this.route.params.subscribe(params => {
      this.albumId = params['id']; // We need to ensure route config has :id
      if (this.albumId) {
        this.loadAlbum(this.albumId);
      }
    });
  }

  ngOnDestroy() {
    this.videoClearedSub?.unsubscribe();
  }

  loadAlbum(id: string) {
    this.isLoading = true;
    this.videoPhotoIds.clear();
    this.albumVideos = [];
    this.photoService.getAlbum(id, this.sortBy).subscribe({
      next: (details) => {
        this.album = details.album;
        this.photos = details.photos;
        this.isLoading = false;
        this.loadVideoBadges(details.photos);
        this.loadAlbumVideos(id);
      },
      error: (err) => {
        console.error('Error loading album', err);
        this.isLoading = false;
      }
    });
  }

  private loadVideoBadges(photos: Photo[]) {
    if (photos.length === 0 || typeof this.photoService.getPhotoVideoBatch !== 'function') return;
    this.photoService.getPhotoVideoBatch(photos.map(p => p.id)).subscribe({
      next: res => {
        for (const id of res.photoIdsWithVideo ?? []) {
          this.videoPhotoIds.add(id);
        }
      },
      error: () => { /* Ignore badge lookup errors */ }
    });
  }

  private loadAlbumVideos(albumId: string) {
    if (typeof this.photoService.getAlbumVideos !== 'function') return;
    this.photoService.getAlbumVideos(albumId).subscribe({
      next: links => {
        if (this.albumId === albumId) {
          this.albumVideos = links ?? [];
        }
      },
      error: () => { /* Ignore album video lookup errors */ }
    });
  }

  openAlbumVideo(link: AlbumVideoLink) {
    this.activeAlbumVideoMatches = [{
      matchId: 0,
      videoId: link.videoId,
      fileName: link.fileName,
      filePath: link.filePath,
      durationSeconds: link.durationSeconds,
      width: link.width,
      height: link.height,
      isBrowserPlayable: link.isBrowserPlayable,
      rank: 1,
      timestampSeconds: 0,
      clipStartSeconds: 0,
      clipEndSeconds: Math.min(30, link.durationSeconds || 30),
      frameSimilarity: link.averageSimilarity,
      confidence: link.confidence,
      source: link.source,
      streamUrl: link.streamUrl,
    }];
  }

  closeAlbumVideo() {
    this.activeAlbumVideoMatches = [];
  }

  onSortChange(newSort: string) {
    this.sortBy = newSort;
    this.loadAlbum(this.albumId);
  }

  openViewer(photoId: number) {
    this.initialPhotoId = photoId;
    this.viewerOpen = true;
  }

  closeViewer() {
    this.viewerOpen = false;
    this.initialPhotoId = null;
  }

  goToDedup() {
    this.router.navigate(['/album', this.albumId, 'dedup'], {
      queryParams: { similarity: this.dedupSimilarity }
    });
  }
}
