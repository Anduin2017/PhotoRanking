import { Component, HostListener, OnDestroy, OnInit } from '@angular/core';
import { CommonModule } from '@angular/common';
import { Subscription } from 'rxjs';
import { PhotoService, Photo, resolveVideoMatchTier, VideoMatchTier, videoMatchTierLabel } from '../../services/photo';
import { PhotoViewerComponent } from '../photo-viewer/photo-viewer';
import { RouterModule, ActivatedRoute } from '@angular/router';

@Component({
  selector: 'app-feed',
  standalone: true,
  imports: [CommonModule, PhotoViewerComponent, RouterModule],
  templateUrl: './feed.html',
  styleUrl: './feed.css',
})
export class FeedComponent implements OnInit, OnDestroy {
  readonly scoreOptions = [0, 1, 2, 3, 4, 5, 6];
  photos: Photo[] = [];
  videoPhotoIds = new Set<number>();
  videoPhotoTiers = new Map<number, VideoMatchTier>();
  isLoading = false;
  hasMore = true;
  pageSize = 20;
  private readonly feedSeed = Math.floor(Math.random() * 2_147_483_647);
  private cursorScore: number | undefined;
  private cursorRank: number | undefined;
  private cursorId: number | undefined;
  private videoClearedSub: Subscription | null = null;
  private videoTierChangedSub: Subscription | null = null;

  viewerOpen = false;
  initialPhotoId: number | null = null;
  viewerContext = 'feed'; // 'feed' context for now

  // For passing to viewer
  get photoIds(): number[] {
    return this.photos.map(p => p.id);
  }

  constructor(public photoService: PhotoService, private route: ActivatedRoute) { }

  ngOnInit() {
    this.videoClearedSub = this.photoService.photoVideoCleared$?.subscribe(photoId => {
      this.videoPhotoIds.delete(photoId);
      this.videoPhotoTiers.delete(photoId);
    }) ?? null;

    this.videoTierChangedSub = this.photoService.photoVideoTierChanged$?.subscribe(({ photoId, tier }) => {
      if (tier === null) {
        this.videoPhotoIds.delete(photoId);
        this.videoPhotoTiers.delete(photoId);
      } else {
        this.videoPhotoIds.add(photoId);
        this.videoPhotoTiers.set(photoId, tier);
      }
    }) ?? null;

    this.loadMore();

    // Check URL for photo ID
    this.route.queryParams.subscribe(() => {
      // Simple check, robust routing will be implemented later
    });
  }

  ngOnDestroy() {
    this.videoClearedSub?.unsubscribe();
    this.videoTierChangedSub?.unsubscribe();
  }

  getVideoBadgeTier(photoId: number): VideoMatchTier {
    return this.videoPhotoTiers.get(photoId) ?? 'blue';
  }

  getVideoBadgeTitle(photoId: number): string {
    return `有同步视频（${videoMatchTierLabel(this.getVideoBadgeTier(photoId))}）`;
  }

  loadMore() {
    if (this.isLoading || !this.hasMore) return;

    this.isLoading = true;
    this.photoService.getFeed(
      this.pageSize,
      this.cursorScore,
      this.cursorId,
      this.feedSeed,
      this.cursorRank).subscribe({
      next: (newPhotos) => {
        if (newPhotos.length === 0) {
          this.hasMore = false;
        } else {
          const existingIds = new Set(this.photos.map(p => p.id));
          const uniquePhotos = newPhotos.filter(p => !existingIds.has(p.id));
          this.photos = [...this.photos, ...uniquePhotos];
          this.loadVideoBadges(uniquePhotos);

          const last = newPhotos[newPhotos.length - 1];
          this.cursorScore = last.predictedScore ?? last.estimatedScore ?? undefined;
          this.cursorRank = last.feedRank ?? undefined;
          this.cursorId = last.id;
          if (uniquePhotos.length === 0) {
            this.hasMore = false;
          }
        }
        this.isLoading = false;
      },
      error: (err) => {
        console.error('Error loading feed', err);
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
          const rawTier = res.photoVideoTiers?.[String(id)];
          this.videoPhotoTiers.set(id, resolveVideoMatchTier(rawTier));
        }
      },
      error: () => { /* Ignore badge lookup errors */ }
    });
  }

  openViewer(photoId: number) {
    this.initialPhotoId = photoId;
    this.viewerOpen = true;
  }

  closeViewer() {
    this.viewerOpen = false;
    this.initialPhotoId = null;
  }

  onRate(photo: Photo, score: number, event: Event) {
    event.stopPropagation();
    this.photoService.ratePhoto(photo.id, score).subscribe({
      next: (updatedPhoto) => {
        this.revealRatedPhoto(updatedPhoto);
      },
      error: (err) => console.error(err)
    });
  }

  onViewerRated(updatedPhoto: Photo) {
    this.revealRatedPhoto(updatedPhoto);
  }

  private revealRatedPhoto(updatedPhoto: Photo) {
    this.photos = this.photos.map(photo => photo.id === updatedPhoto.id
      ? {
          ...photo,
          ...updatedPhoto,
          album: updatedPhoto.album ?? photo.album,
          manualScore: updatedPhoto.manualScore ?? updatedPhoto.independentScore ?? photo.manualScore,
          predictedScore: updatedPhoto.predictedScore ?? updatedPhoto.estimatedScore ??
            photo.predictedScore ?? photo.estimatedScore
        }
      : photo);
  }

  @HostListener('window:scroll')
  onScroll() {
    if ((window.innerHeight + window.scrollY) >= document.body.offsetHeight - 500) {
      this.loadMore();
    }
  }
}
