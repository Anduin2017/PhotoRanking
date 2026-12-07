import { ComponentFixture, TestBed } from '@angular/core/testing';
import { vi } from 'vitest';
import { PhotoVideoOverlayComponent } from './photo-video-overlay';
import { PhotoVideoMatch } from '../../services/photo';

describe('PhotoVideoOverlayComponent', () => {
  let fixture: ComponentFixture<PhotoVideoOverlayComponent>;
  let component: PhotoVideoOverlayComponent;

  const sampleMatches: PhotoVideoMatch[] = [
    {
      matchId: 10,
      videoId: 1,
      fileName: 'ModelA_Main.mp4',
      filePath: 'girls/Videos/Hegre.com/ModelA_Main.mp4',
      durationSeconds: 300,
      width: 1920,
      height: 1080,
      videoCodec: 'h264',
      audioCodec: 'aac',
      isBrowserPlayable: true,
      rank: 1,
      timestampSeconds: 100,
      clipStartSeconds: 85,
      clipEndSeconds: 115,
      frameSimilarity: 0.88,
      confidence: 0.85,
      source: 'auto',
      streamUrl: '/api/videos/1/stream',
    },
    {
      matchId: 11,
      videoId: 2,
      fileName: 'ModelA_Alt.mp4',
      filePath: 'girls/Videos/Hegre.com/ModelA_Alt.mp4',
      durationSeconds: 180,
      width: 1280,
      height: 720,
      videoCodec: 'hevc',
      audioCodec: 'aac',
      isBrowserPlayable: false,
      rank: 2,
      timestampSeconds: 40,
      clipStartSeconds: 25,
      clipEndSeconds: 55,
      frameSimilarity: 0.77,
      confidence: 0.72,
      source: 'auto',
      streamUrl: '/api/videos/2/stream',
    },
  ];

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [PhotoVideoOverlayComponent],
    }).compileComponents();

    fixture = TestBed.createComponent(PhotoVideoOverlayComponent);
    component = fixture.componentInstance;
    component.matches = sampleMatches;
    fixture.detectChanges();
  });

  afterEach(() => vi.restoreAllMocks());

  it('seeks to clip start on metadata load and loops at clip end', () => {
    const video = component.videoPlayer!.nativeElement;
    vi.spyOn(video, 'play').mockResolvedValue(undefined);
    Object.defineProperty(video, 'duration', { configurable: true, value: 300 });

    component.onLoadedMetadata();
    expect(video.currentTime).toBe(85);
    expect(component.playbackMode).toBe('clip');

    video.currentTime = 115;
    component.onTimeUpdate();
    expect(video.currentTime).toBe(85);
  });

  it('switches to full mode automatically if user scrubs far outside the clip range', () => {
    const video = component.videoPlayer!.nativeElement;
    vi.spyOn(video, 'play').mockResolvedValue(undefined);

    video.currentTime = 210;
    component.onTimeUpdate();

    expect(component.playbackMode).toBe('full');
  });

  it('shows autoplay prompt when browser blocks playback', async () => {
    const video = component.videoPlayer!.nativeElement;
    vi.spyOn(video, 'play').mockRejectedValueOnce(new DOMException('Blocked', 'NotAllowedError'));

    component.onLoadedMetadata();
    await Promise.resolve();

    expect(component.autoplayBlocked).toBe(true);
  });

  it('switches candidates and emits rejectMatch for active match', () => {
    const video = component.videoPlayer!.nativeElement;
    vi.spyOn(video, 'load').mockImplementation(() => {});
    vi.spyOn(video, 'pause').mockImplementation(() => {});

    let rejected: PhotoVideoMatch | undefined;
    component.rejectMatch.subscribe(m => (rejected = m));

    component.selectCandidate(1);
    expect(component.selectedIndex).toBe(1);
    expect(component.activeMatch?.videoId).toBe(2);

    component.onRejectCurrent();
    expect(rejected?.matchId).toBe(11);
  });

  it('formats timestamps with minutes and hours', () => {
    expect(component.formatTime(85)).toBe('01:25');
    expect(component.formatTime(3665)).toBe('1:01:05');
  });
});
