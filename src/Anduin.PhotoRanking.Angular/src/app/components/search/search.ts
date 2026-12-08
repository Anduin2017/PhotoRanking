import { Component, OnDestroy, OnInit } from '@angular/core';
import { CommonModule } from '@angular/common';
import { Subscription } from 'rxjs';
import { Photo, PhotoService, resolveVideoMatchTier, VideoMatchTier, videoMatchTierLabel } from '../../services/photo';
import { PhotoViewerComponent } from '../photo-viewer/photo-viewer';

@Component({
  selector: 'app-search',
  standalone: true,
  imports: [CommonModule, PhotoViewerComponent],
  templateUrl: './search.html',
  styleUrl: './search.css',
})
export class SearchComponent implements OnInit, OnDestroy {
  photos: Photo[] = [];
  videoPhotoIds = new Set<number>();
  videoPhotoTiers = new Map<number, VideoMatchTier>();

  queryImageUrl: string | null = null;
  isLoading = false;
  hasSearched = false;
  dragOver = false;

  viewerOpen = false;
  initialPhotoId: number | null = null;

  private objectUrl: string | null = null;
  private videoClearedSub: Subscription | null = null;
  private videoTierChangedSub: Subscription | null = null;

  constructor(public photoService: PhotoService) { }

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
  }

  ngOnDestroy() {
    this.videoClearedSub?.unsubscribe();
    this.videoTierChangedSub?.unsubscribe();
    this.revokeObjectUrl();
  }

  getVideoBadgeTier(photoId: number): VideoMatchTier {
    return this.videoPhotoTiers.get(photoId) ?? 'blue';
  }

  getVideoBadgeTitle(photoId: number): string {
    return `有同步视频（${videoMatchTierLabel(this.getVideoBadgeTier(photoId))}）`;
  }

  private revokeObjectUrl() {
    if (this.objectUrl) {
      URL.revokeObjectURL(this.objectUrl);
      this.objectUrl = null;
    }
  }

  onDragOver(event: DragEvent) {
    event.preventDefault();
    event.stopPropagation();
    this.dragOver = true;
  }

  onDragLeave(event: DragEvent) {
    event.preventDefault();
    event.stopPropagation();
    this.dragOver = false;
  }

  onDrop(event: DragEvent) {
    event.preventDefault();
    event.stopPropagation();
    this.dragOver = false;

    const files = event.dataTransfer?.files;
    if (files?.length) {
      this.handleFile(files[0]);
    }
  }

  onFileInputChange(event: Event) {
    const input = event.target as HTMLInputElement;
    const files = input.files;
    if (files?.length) {
      this.handleFile(files[0]);
    }
    input.value = '';
  }

  private handleFile(file: File) {
    if (!file.type.startsWith('image/')) return;

    this.revokeObjectUrl();
    this.objectUrl = URL.createObjectURL(file);
    this.queryImageUrl = this.objectUrl;

    this.isLoading = true;
    this.hasSearched = true;
    this.photos = [];
    this.videoPhotoIds.clear();
    this.videoPhotoTiers.clear();

    this.photoService.searchByImage(file).subscribe({
      next: (results) => {
        this.photos = results;
        this.loadVideoBadges(results);
        this.isLoading = false;
      },
      error: (err) => {
        console.error('Search failed', err);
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
}
