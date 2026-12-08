import { TestBed } from '@angular/core/testing';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { PhotoService, SpeechJob, VideoMatchTier } from './photo';

describe('PhotoService', () => {
  let service: PhotoService;
  let http: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        PhotoService,
        provideHttpClient(),
        provideHttpClientTesting()
      ]
    });
    service = TestBed.inject(PhotoService);
    http = TestBed.inject(HttpTestingController);
  });

  it('should be created', () => {
    expect(service).toBeTruthy();
  });
  afterEach(() => { http.verify({ ignoreCancelled: true }); vi.useRealTimers(); });

  const base = '/api/summary/photos/1/speech/jobs';
  const queued: SpeechJob = { id: 'bound-job', status: 'queued', queue_position: 2, completed_segments: 0, total_segments: 0 };

  it('submits once, reports queue and segment progress, then downloads completed audio', () => {
    vi.useFakeTimers();
    const values: (SpeechJob | Blob)[] = [];
    service.getSummarySpeech(1, 'final').subscribe(value => values.push(value));
    http.expectOne(base).flush(queued);
    expect(values).toEqual([queued]);
    vi.advanceTimersByTime(1500);
    const status = http.expectOne(base + '/bound-job');
    expect(status.request.body).toEqual({ summary: 'final' });
    status.flush({ ...queued, status: 'running', completed_segments: 1, total_segments: 3 });
    expect((values[1] as SpeechJob).completed_segments).toBe(1);
    vi.advanceTimersByTime(1500);
    http.expectOne(base + '/bound-job').flush({ ...queued, status: 'completed' });
    const audio = new Blob(['wav']);
    http.expectOne(base + '/bound-job/audio').flush(audio);
    expect(values.at(-1)).toBe(audio);
    vi.advanceTimersByTime(10000);http.expectNone(base);
  });

  it('stops status polling when the viewer unsubscribes', () => {
    vi.useFakeTimers();
    const subscription = service.getSummarySpeech(1, 'final').subscribe();
    http.expectOne(base).flush(queued);
    subscription.unsubscribe();vi.advanceTimersByTime(10000);
    http.expectNone(base + '/bound-job');
  });

  it('resubmits an expired handle once and reuses the server job protocol', () => {
    vi.useFakeTimers();
    const values: (SpeechJob | Blob)[] = [];
    service.getSummarySpeech(1, 'final').subscribe(value => values.push(value));
    http.expectOne(base).flush(queued);
    vi.advanceTimersByTime(1500);
    http.expectOne(base + '/bound-job').flush({ ...queued, status: 'expired' });
    http.expectOne(base).flush({ ...queued, id: 'fresh-bound-job', status: 'completed' });
    http.expectOne(base + '/fresh-bound-job/audio').flush(new Blob(['wav']));
    expect(values.at(-1) instanceof Blob).toBe(true);
  });

  it('leaves a full queue retry to the user instead of repeatedly submitting', () => {
    const error = vi.fn();
    service.getSummarySpeech(1, 'final').subscribe({ error });
    http.expectOne(base).flush({}, { status: 429, statusText: 'Queue full' });
    expect(error.mock.calls[0][0].status).toBe(429);
    http.expectNone(base);
  });

  it('chunks batch video badge requests, merges tiers, and emits tier fallback & clear events on rejection', () => {
    const ids = Array.from({ length: 205 }, (_, i) => i + 1);
    let merged: number[] = [];
    let mergedTiers: { [photoId: string]: VideoMatchTier } | undefined;
    service.getPhotoVideoBatch(ids).subscribe(res => {
      merged = res.photoIdsWithVideo;
      mergedTiers = res.photoVideoTiers;
    });

    const reqs = http.match('/api/videos/photos/batch');
    expect(reqs).toHaveLength(2);
    expect(reqs[0].request.body.photoIds).toHaveLength(200);
    expect(reqs[1].request.body.photoIds).toHaveLength(5);
    reqs[0].flush({ photoIdsWithVideo: [1, 42], photoVideoTiers: { '1': 'blue', '42': 'yellow' } });
    reqs[1].flush({ photoIdsWithVideo: [204], photoVideoTiers: { '204': 'red' } });
    expect(merged).toEqual([1, 42, 204]);
    expect(mergedTiers).toEqual({ '1': 'blue', '42': 'yellow', '204': 'red' });

    const cleared: number[] = [];
    const tierChanges: Array<{ photoId: number; tier: VideoMatchTier | null }> = [];
    service.photoVideoCleared$.subscribe(id => cleared.push(id));
    service.photoVideoTierChanged$.subscribe(ev => tierChanges.push(ev));

    // Reject Rank 1 (blue) when Rank 2 (yellow) remains
    service.rejectVideoMatch(8).subscribe();
    http.expectOne('/api/videos/matches/8/reject').flush({
      photoId: 42,
      hasVideo: true,
      matches: [{
        matchId: 9,
        videoId: 2,
        fileName: 'fallback.mp4',
        filePath: 'girls/Videos/fallback.mp4',
        durationSeconds: 60,
        width: 1920,
        height: 1080,
        isBrowserPlayable: true,
        rank: 2,
        timestampSeconds: 12,
        clipStartSeconds: 0,
        clipEndSeconds: 27,
        frameSimilarity: 0.71,
        confidence: 0.72,
        matchTier: 'yellow',
        source: 'auto',
        streamUrl: '/api/videos/2/stream',
      }]
    });
    expect(cleared).toEqual([]);
    expect(tierChanges).toEqual([{ photoId: 42, tier: 'yellow' }]);

    // Reject last remaining match -> clears completely
    service.rejectVideoMatch(9).subscribe();
    http.expectOne('/api/videos/matches/9/reject').flush({ photoId: 42, hasVideo: false, matches: [] });
    expect(cleared).toEqual([42]);
    expect(tierChanges).toEqual([
      { photoId: 42, tier: 'yellow' },
      { photoId: 42, tier: null },
    ]);
  });
});
