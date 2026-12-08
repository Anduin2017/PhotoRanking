import { Component, OnDestroy, OnInit, HostListener } from '@angular/core';
import { CommonModule } from '@angular/common';
import { ActivatedRoute } from '@angular/router';
import { Subscription } from 'rxjs';
import { Photo, PhotoService, resolveVideoMatchTier, VideoMatchTier, videoMatchTierLabel } from '../../services/photo';
import { PhotoViewerComponent } from '../photo-viewer/photo-viewer';

@Component({
  selector: 'app-similar',
  standalone: true,
  imports: [CommonModule, PhotoViewerComponent],
  templateUrl: './similar.html',
  styleUrl: './similar.css',
})
export class SimilarComponent implements OnInit, OnDestroy {
  targetId: number = 0;
  targetPhoto: Photo | null = null;
  photos: Photo[] = [];
  videoPhotoIds = new Set<number>();
  videoPhotoTiers = new Map<number, VideoMatchTier>();
  isLoading = true;
  isLoadingMore = false;
  hasMore = true;
  skip = 0;
  readonly take = 20;
  private videoClearedSub: Subscription | null = null;
  private videoTierChangedSub: Subscription | null = null;

  viewerOpen = false;
  initialPhotoId: number | null = null;

  constructor(private route: ActivatedRoute, public photoService: PhotoService) { }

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

    this.route.params.subscribe(params => {
      this.targetId = +params['id'];
      if (this.targetId) {
        this.resetAndLoad();
      }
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

  resetAndLoad() {
    this.photos = [];
    this.videoPhotoIds.clear();
    this.videoPhotoTiers.clear();
    this.skip = 0;
    this.hasMore = true;
    this.isLoading = true;
    this.loadTargetPhoto();
    this.loadMore();
  }

  loadTargetPhoto() {
    this.photoService.getPhoto(this.targetId).subscribe({
      next: (photo) => {
        this.targetPhoto = photo;
        this.loadVideoBadges([photo]);
      },
      error: (err) => {
        console.error('Error loading target photo', err);
      }
    });
  }

  loadMore() {
    if (this.isLoadingMore || !this.hasMore || !this.targetId) return;

    this.isLoadingMore = true;
    this.photoService.getSimilarPhotos(this.targetId, this.skip, this.take).subscribe({
      next: (newPhotos) => {
        if (newPhotos.length < this.take) {
          this.hasMore = false;
        }
        this.photos = [...this.photos, ...newPhotos];
        this.loadVideoBadges(newPhotos);
        this.skip += newPhotos.length;
        this.isLoading = false;
        this.isLoadingMore = false;
      },
      error: (err) => {
        console.error('Error loading similar photos', err);
        this.isLoading = false;
        this.isLoadingMore = false;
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

  @HostListener('window:scroll', [])
  onScroll(): void {
    if ((window.innerHeight + window.scrollY) >= document.body.offsetHeight - 500) {
      this.loadMore();
    }
  }

  openViewer(photoId: number) {
    this.initialPhotoId = photoId;
    this.viewerOpen = true;
  }

  closeViewer() {
    this.viewerOpen = false;
    this.initialPhotoId = null;
  }

  get viewerPhotos(): Photo[] {
    if (this.targetPhoto) {
      const exists = this.photos.some(p => p.id === this.targetPhoto!.id);
      if (!exists) {
        return [this.targetPhoto, ...this.photos];
      }
    }
    return this.photos;
  }
}
