import {
  ChangeDetectorRef,
  Component,
  ElementRef,
  EventEmitter,
  Input,
  OnChanges,
  OnDestroy,
  Output,
  SimpleChanges,
  ViewChild,
} from '@angular/core';
import { CommonModule } from '@angular/common';
import { PhotoVideoMatch, resolveVideoMatchTier, VideoMatchTier, videoMatchTierLabel } from '../../services/photo';

@Component({
  selector: 'app-photo-video-overlay',
  standalone: true,
  imports: [CommonModule],
  templateUrl: './photo-video-overlay.html',
  styleUrl: './photo-video-overlay.css',
})
export class PhotoVideoOverlayComponent implements OnChanges, OnDestroy {
  @Input() matches: PhotoVideoMatch[] = [];
  @Input() posterUrl: string | null = null;
  @Input() flipped = false;
  @Input() initialFullMode = false;
  @Input() showReject = true;
  @Input() rejecting = false;
  @Output() close = new EventEmitter<void>();
  @Output() rejectMatch = new EventEmitter<PhotoVideoMatch>();

  @ViewChild('videoPlayer') videoPlayer?: ElementRef<HTMLVideoElement>;

  selectedIndex = 0;
  playbackMode: 'clip' | 'full' = 'clip';
  autoplayBlocked = false;
  playbackError: string | null = null;
  currentTime = 0;
  duration = 0;

  private pendingInitialSeek = true;
  private destroyed = false;

  constructor(private cdr: ChangeDetectorRef) { }

  get activeMatch(): PhotoVideoMatch | null {
    return this.matches[this.selectedIndex] ?? null;
  }

  matchTier(match: PhotoVideoMatch): VideoMatchTier {
    return resolveVideoMatchTier(match.matchTier, match.confidence);
  }

  matchTierText(match: PhotoVideoMatch): string {
    return videoMatchTierLabel(this.matchTier(match));
  }

  get effectiveDuration(): number {
    const matchDuration = this.activeMatch?.durationSeconds ?? 0;
    return this.duration > 0 ? this.duration : matchDuration;
  }

  get clipStartPercent(): number {
    const total = this.effectiveDuration;
    if (!this.activeMatch || total <= 0) return 0;
    return this.clampPercent((this.activeMatch.clipStartSeconds / total) * 100);
  }

  get clipWidthPercent(): number {
    const total = this.effectiveDuration;
    if (!this.activeMatch || total <= 0) return 0;
    const width = ((this.activeMatch.clipEndSeconds - this.activeMatch.clipStartSeconds) / total) * 100;
    return this.clampPercent(Math.max(1.5, width));
  }

  get anchorPercent(): number {
    const total = this.effectiveDuration;
    if (!this.activeMatch || total <= 0) return 0;
    return this.clampPercent((this.activeMatch.timestampSeconds / total) * 100);
  }

  get playheadPercent(): number {
    const total = this.effectiveDuration;
    if (total <= 0) return 0;
    return this.clampPercent((this.currentTime / total) * 100);
  }

  ngOnChanges(changes: SimpleChanges) {
    if (changes['initialFullMode']) {
      this.playbackMode = this.initialFullMode ? 'full' : 'clip';
    }
    if (changes['matches']) {
      if (this.selectedIndex >= this.matches.length) {
        this.selectedIndex = 0;
      }
      this.resetPlayerState();
    }
  }

  ngOnDestroy() {
    this.destroyed = true;
    this.teardownVideo();
  }

  selectCandidate(index: number) {
    if (index < 0 || index >= this.matches.length || index === this.selectedIndex) {
      return;
    }
    this.teardownVideo();
    this.selectedIndex = index;
    this.playbackMode = this.initialFullMode ? 'full' : 'clip';
    this.resetPlayerState();
    this.cdr.detectChanges();
    const video = this.videoPlayer?.nativeElement;
    if (video && this.activeMatch) {
      video.src = this.activeMatch.streamUrl;
      video.load();
    }
  }

  setMode(mode: 'clip' | 'full') {
    this.playbackMode = mode;
    const video = this.videoPlayer?.nativeElement;
    const match = this.activeMatch;
    if (!video || !match) return;

    if (mode === 'clip') {
      if (video.currentTime < match.clipStartSeconds || video.currentTime > match.clipEndSeconds) {
        video.currentTime = match.clipStartSeconds;
      }
    }
    void this.tryPlay(video);
  }

  seekBy(deltaSeconds: number) {
    const video = this.videoPlayer?.nativeElement;
    if (!video) return;
    const total = this.effectiveDuration;
    const next = Math.max(0, total > 0 ? Math.min(total, video.currentTime + deltaSeconds) : video.currentTime + deltaSeconds);
    video.currentTime = next;
    this.currentTime = next;
    if (this.activeMatch && this.playbackMode === 'clip') {
      if (next < this.activeMatch.clipStartSeconds - 0.5 || next > this.activeMatch.clipEndSeconds + 0.5) {
        this.playbackMode = 'full';
      }
    }
  }

  jumpToMatch() {
    const video = this.videoPlayer?.nativeElement;
    const match = this.activeMatch;
    if (!video || !match) return;
    video.currentTime = match.timestampSeconds;
    this.currentTime = match.timestampSeconds;
    void this.tryPlay(video);
  }

  seekOnTimeline(event: MouseEvent) {
    const target = event.currentTarget as HTMLElement;
    const rect = target.getBoundingClientRect();
    const total = this.effectiveDuration;
    const video = this.videoPlayer?.nativeElement;
    if (!video || total <= 0 || rect.width <= 0) return;
    const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
    const targetTime = ratio * total;
    video.currentTime = targetTime;
    this.currentTime = targetTime;
    if (this.activeMatch && this.playbackMode === 'clip') {
      if (targetTime < this.activeMatch.clipStartSeconds - 1 || targetTime > this.activeMatch.clipEndSeconds + 1) {
        this.playbackMode = 'full';
      }
    }
    void this.tryPlay(video);
  }

  onLoadedMetadata() {
    const video = this.videoPlayer?.nativeElement;
    const match = this.activeMatch;
    if (!video || !match) return;
    this.playbackError = null;
    if (Number.isFinite(video.duration) && video.duration > 0) {
      this.duration = video.duration;
    }
    if (this.pendingInitialSeek) {
      this.pendingInitialSeek = false;
      const startAt = this.playbackMode === 'clip'
        ? match.clipStartSeconds
        : (this.initialFullMode ? 0 : match.timestampSeconds);
      const boundedStart = this.effectiveDuration > 0
        ? Math.min(Math.max(0, startAt), Math.max(0, this.effectiveDuration - 0.25))
        : Math.max(0, startAt);
      video.currentTime = boundedStart;
      this.currentTime = boundedStart;
    }
    void this.tryPlay(video);
  }

  onTimeUpdate() {
    const video = this.videoPlayer?.nativeElement;
    const match = this.activeMatch;
    if (!video || !match) return;
    this.currentTime = video.currentTime;

    if (this.playbackMode === 'clip' && match.clipEndSeconds > match.clipStartSeconds) {
      if (video.currentTime >= match.clipEndSeconds - 0.08 && video.currentTime <= match.clipEndSeconds + 1.5) {
        video.currentTime = match.clipStartSeconds;
        this.currentTime = match.clipStartSeconds;
        if (video.paused) {
          void this.tryPlay(video);
        }
      } else if (video.currentTime < match.clipStartSeconds - 1.5 || video.currentTime > match.clipEndSeconds + 1.5) {
        // User scrubbed outside the clip window; let them watch freely without snapping back.
        this.playbackMode = 'full';
      }
    }
  }

  onVideoError() {
    this.autoplayBlocked = false;
    this.playbackError = '浏览器无法直接解码此视频格式，可点击下方链接下载原画播放。';
    this.cdr.detectChanges();
  }

  onManualPlay() {
    const video = this.videoPlayer?.nativeElement;
    if (!video) return;
    void this.tryPlay(video);
  }

  onRejectCurrent() {
    if (!this.activeMatch || this.rejecting) return;
    this.rejectMatch.emit(this.activeMatch);
  }

  onClose() {
    this.teardownVideo();
    this.close.emit();
  }

  formatTime(seconds: number): string {
    if (!Number.isFinite(seconds) || seconds < 0) return '00:00';
    const total = Math.floor(seconds);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const mm = minutes.toString().padStart(2, '0');
    const ss = secs.toString().padStart(2, '0');
    return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
  }

  private resetPlayerState() {
    this.pendingInitialSeek = true;
    this.autoplayBlocked = false;
    this.playbackError = null;
    this.duration = this.activeMatch?.durationSeconds ?? 0;
    this.currentTime = this.activeMatch?.clipStartSeconds ?? 0;
  }

  private async tryPlay(video: HTMLVideoElement) {
    try {
      const result = video.play();
      if (result && typeof result.then === 'function') {
        await result;
      }
      if (!this.destroyed) {
        this.autoplayBlocked = false;
        this.cdr.detectChanges();
      }
    } catch (err: any) {
      if (this.destroyed) return;
      if (err?.name === 'NotAllowedError') {
        this.autoplayBlocked = true;
        this.cdr.detectChanges();
      }
    }
  }

  private teardownVideo() {
    const video = this.videoPlayer?.nativeElement;
    if (!video) return;
    try {
      video.pause();
      video.removeAttribute('src');
      video.load();
    } catch {
      // Ignore browser teardown edge cases in tests/detached DOM.
    }
  }

  private clampPercent(value: number): number {
    return Math.min(100, Math.max(0, value));
  }
}
