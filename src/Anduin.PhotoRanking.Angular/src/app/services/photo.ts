import { Injectable } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { EMPTY, forkJoin, Observable, expand, map, of, retry, Subject, switchMap, takeWhile, tap, throwError, timer } from 'rxjs';

export type VideoMatchTier = 'blue' | 'yellow' | 'red';

export function resolveVideoMatchTier(tier?: string | null, confidence?: number | null): VideoMatchTier {
  if (tier === 'blue' || tier === 'yellow' || tier === 'red') {
    return tier;
  }
  const c = confidence ?? 0.8;
  if (c >= 0.8) return 'blue';
  if (c >= 0.6) return 'yellow';
  return 'red';
}

export function videoMatchTierLabel(tier: VideoMatchTier): string {
  switch (tier) {
    case 'blue':
      return '完美匹配';
    case 'yellow':
      return '不太完美匹配';
    case 'red':
      return '匹配非常差';
  }
}

export interface SpeechJob {
  id: string;
  status: 'queued' | 'running' | 'completed' | 'failed' | 'expired';
  queue_position?: number | null;
  completed_segments: number;
  total_segments: number;
}

export interface Album {
  albumId: string;
  name: string;
  albumScore: number;
  ratedRate: number;
  ratedPhotoCount: number;
  averageManualScore?: number;
  standardDeviation: number;
  photoCount: number;
  thumbnailPath?: string;
  highestScore?: number;
  createdAt: string;
  updatedAt: string;
}

export interface GuessScoreResult {
  predictedScore: number;
  uncertainty?: number | null;
  novelty?: number | null;
  modelVersion?: string;
  votes: { [score: number]: number };
}

export interface Photo {
  id: number;
  filePath: string;
  albumId: string;
  album?: Album;
  manualScore?: number | null;
  // Legacy wire fields remain optional while old containers/clients roll forward.
  overallScore?: number;
  independentScore?: number | null;
  knownness?: number;
  ratingCount?: number;
  viewCount: number;
  similarity?: number;
  estimatedScore?: number | null;
  predictedScore?: number | null;
  displayScore?: number | null;
  estimatedScoreModelVersion?: string;
  predictionUncertainty?: number | null;
  predictionNovelty?: number | null;
  feedRank?: number | null;
  createdAt: string;
}

export interface AlbumDetails {
  album: Album;
  photos: Photo[];
}

export interface PhotoVideoMatch {
  matchId: number;
  videoId: number;
  fileName: string;
  filePath: string;
  durationSeconds: number;
  width: number;
  height: number;
  videoCodec?: string | null;
  audioCodec?: string | null;
  isBrowserPlayable: boolean;
  rank: number;
  timestampSeconds: number;
  clipStartSeconds: number;
  clipEndSeconds: number;
  frameSimilarity: number;
  confidence: number;
  matchTier?: VideoMatchTier;
  source: string;
  streamUrl: string;
}

export interface PhotoVideosResponse {
  photoId: number;
  hasVideo: boolean;
  matches: PhotoVideoMatch[];
}

export interface PhotoVideoBatchResponse {
  photoIdsWithVideo: number[];
  photoVideoTiers?: { [photoId: string]: VideoMatchTier };
}

export interface AlbumVideoLink {
  linkId: number;
  albumId: string;
  videoId: number;
  fileName: string;
  filePath: string;
  durationSeconds: number;
  width: number;
  height: number;
  isBrowserPlayable: boolean;
  confidence: number;
  matchTier?: VideoMatchTier;
  matchedPhotoCount: number;
  totalPhotoCount: number;
  averageSimilarity: number;
  source: string;
  streamUrl: string;
}

export interface SummaryResponses {
  summary: string | null;
  response1?: string | null;
  response2?: string | null;
}

export interface SummarySettings {
  prompt1: string;
  prompt2: string;
  prompt3: string;
  topPercent: number;
  promptsModifiedAt?: string;
  configured?: boolean;
  targetCount?: number;
  completedCount?: number;
  examples?: Photo[];
  generation?: SummaryGenerationStatus;
}

export interface SummaryGenerationStatus {
  photoId: number | null;
  round: number;
  completedRounds: number;
  phase: 'idle' | 'waiting' | 'generating' | 'saved' | 'completed' | 'retrying';
  waitingSeconds: number;
  generatingSeconds: number;
  nextRetryAt: string | null;
  error: string | null;
}

export interface GlobalStats {
  waitingCount: number;
  ratedCount: number;
  fullyUnknownAlbumCount: number;
  fullyKnownAlbumCount: number;
  fullyUnratedAlbumCount: number;
  fullyRatedAlbumCount: number;
  scoreDistribution: { [key: number]: number };
  averagePhotosPerAlbum: number;
  overallAverageScore: number;
  manualAverageScore: number;
  averageAlbumRatedRate: number;
  indexedPhotoCount: number;
  totalPhotoCount: number;
  predictionEvaluationCount: number;
  predictionMeanAbsoluteError?: number;
  predictionWithinOneRate?: number;
  activePredictionModelVersion?: string;
  activePredictionModelTrainedAt?: string;
  activePredictionModelRatingWatermark?: string;
  activePredictionModelTrainingPhotoCount?: number;
  activePredictionCoverageTrainingPhotoCount?: number;
  activePredictionModelValidationMae?: number;
  activePredictionModelEnsembleSize?: number;
  predictionReadyCount: number;
  activeLearningReadyCount: number;
  averagePredictionUncertainty?: number;
  averagePredictionNovelty?: number;
  activePredictionCoverageCentroidCount?: number;
}

@Injectable({
  providedIn: 'root',
})
export class PhotoService {
  private apiBase = '/api';

  public ratingChanged$ = new Subject<void>();
  public photoVideoCleared$ = new Subject<number>();
  public photoVideoTierChanged$ = new Subject<{ photoId: number; tier: VideoMatchTier | null }>();

  constructor(private http: HttpClient) { }

  getSummarySettings(): Observable<SummarySettings> {
    return this.http.get<SummarySettings>(`${this.apiBase}/summary/settings`);
  }

  saveSummarySettings(settings: SummarySettings): Observable<SummarySettings> {
    return this.http.put<SummarySettings>(`${this.apiBase}/summary/settings`, {
      prompt1: settings.prompt1, prompt2: settings.prompt2,
      prompt3: settings.prompt3, topPercent: settings.topPercent
    });
  }

  getSummarySpeech(photoId: number, summary: string): Observable<SpeechJob | Blob> {
    const base = `/api/summary/photos/${photoId}/speech/jobs`;
    return this.http.post<SpeechJob>(base, { summary }).pipe(
      expand(job => job.status === 'queued' || job.status === 'running'
        ? timer(1500).pipe(switchMap(() => this.http.post<SpeechJob>(`${base}/${job.id}`, { summary })))
        : EMPTY),
      switchMap(job => {
        if (job.status === 'completed') {
          return this.http.post(`${base}/${job.id}/audio`, { summary }, { responseType: 'blob' });
        }
        if (job.status === 'failed' || job.status === 'expired') {
          return throwError(() => ({ status: job.status === 'expired' ? 410 : 502 }));
        }
        return of(job);
      }),
      // Retention expiry and a rotated signing key can invalidate a job handle. Resubmission is deduplicated.
      retry({ count: 1, delay: error => error.status === 404 || error.status === 410
        ? of(null) : throwError(() => error) }),
      takeWhile(value => !(value instanceof Blob), true)
    );
  }

  getSummary(photoId: number): Observable<SummaryResponses> {
    return this.http.get<SummaryResponses>(`${this.apiBase}/summary/photos/${photoId}`);
  }

  getPhotoVideos(photoId: number): Observable<PhotoVideosResponse> {
    return this.http.get<PhotoVideosResponse>(`${this.apiBase}/videos/photos/${photoId}`);
  }

  getPhotoVideoBatch(photoIds: number[]): Observable<PhotoVideoBatchResponse> {
    const unique = Array.from(new Set(photoIds.filter(id => id > 0)));
    if (unique.length === 0) {
      return of({ photoIdsWithVideo: [], photoVideoTiers: {} });
    }
    const chunkSize = 200;
    if (unique.length <= chunkSize) {
      return this.http.post<PhotoVideoBatchResponse>(`${this.apiBase}/videos/photos/batch`, { photoIds: unique });
    }
    const requests: Observable<PhotoVideoBatchResponse>[] = [];
    for (let i = 0; i < unique.length; i += chunkSize) {
      requests.push(
        this.http.post<PhotoVideoBatchResponse>(`${this.apiBase}/videos/photos/batch`, {
          photoIds: unique.slice(i, i + chunkSize)
        })
      );
    }
    return forkJoin(requests).pipe(
      map(responses => {
        const mergedTiers: { [photoId: string]: VideoMatchTier } = {};
        for (const res of responses) {
          if (res.photoVideoTiers) {
            for (const [key, value] of Object.entries(res.photoVideoTiers)) {
              mergedTiers[key] = resolveVideoMatchTier(value);
            }
          }
        }
        return {
          photoIdsWithVideo: Array.from(new Set(responses.flatMap(r => r.photoIdsWithVideo))),
          photoVideoTiers: mergedTiers,
        };
      })
    );
  }

  getAlbumVideos(albumId: string): Observable<AlbumVideoLink[]> {
    return this.http.get<AlbumVideoLink[]>(`${this.apiBase}/videos/albums/${encodeURIComponent(albumId)}`);
  }

  rejectVideoMatch(matchId: number): Observable<PhotoVideosResponse> {
    return this.http.post<PhotoVideosResponse>(`${this.apiBase}/videos/matches/${matchId}/reject`, {}).pipe(
      tap(response => {
        if (!response.hasVideo || !response.matches?.length) {
          this.photoVideoCleared$.next(response.photoId);
          this.photoVideoTierChanged$.next({ photoId: response.photoId, tier: null });
        } else {
          const primary = response.matches[0];
          this.photoVideoTierChanged$.next({
            photoId: response.photoId,
            tier: resolveVideoMatchTier(primary.matchTier, primary.confidence),
          });
        }
      })
    );
  }

  getImageUrl(filePath: string): string {
    return `${this.apiBase}/images/${encodeURI(filePath)}`;
  }

  getFeed(
    size: number = 20,
    beforeScore?: number,
    beforeId?: number,
    seed?: number,
    beforeRank?: number): Observable<Photo[]> {
    let url = `${this.apiBase}/photos/feed?size=${size}`;
    if (beforeId !== undefined) {
      url += `&beforeId=${beforeId}`;
    }
    if (beforeScore !== undefined) {
      url += `&beforeScore=${beforeScore}`;
    }
    if (seed !== undefined) {
      url += `&seed=${seed}`;
    }
    if (beforeRank !== undefined) {
      url += `&beforeRank=${beforeRank}`;
    }
    return this.http.get<Photo[]>(url);
  }

  getPhoto(id: number): Observable<Photo> {
    return this.http.get<Photo>(`${this.apiBase}/photos/${id}`);
  }

  ratePhoto(id: number, score: number): Observable<Photo> {
    return this.http.post<Photo>(`${this.apiBase}/photos/${id}/rate`, { score }).pipe(
      tap(() => this.ratingChanged$.next())
    );
  }

  viewPhoto(id: number): Observable<void> {
    return this.http.post<void>(`${this.apiBase}/photos/${id}/view`, {});
  }

  getAlbums(): Observable<Album[]> {
    return this.http.get<Album[]>(`${this.apiBase}/albums`);
  }

  getAlbum(albumId: string, sortBy: string = 'filename'): Observable<AlbumDetails> {
    // Handling encoded albumId if necessary, angular HttpParams usually handles this but manual encoding might be needed for path params
    return this.http.get<AlbumDetails>(`${this.apiBase}/albums/${encodeURIComponent(albumId)}?sortBy=${sortBy}`);
  }

  getDiscoverPhotos(
    mode: string,
    page: number,
    pageSize: number,
    minScore?: number,
    maxScore?: number,
    sort?: string,
    shuffleSeed?: number): Observable<Photo[]> {
    let url = `${this.apiBase}/photos/discover?mode=${mode}&page=${page}&pageSize=${pageSize}`;
    if (minScore !== undefined && minScore !== null) {
      url += `&minScore=${minScore}`;
    }
    if (maxScore !== undefined && maxScore !== null) {
      url += `&maxScore=${maxScore}`;
    }
    if (sort) {
      url += `&sort=${sort}`;
    }
    if (shuffleSeed !== undefined) {
      url += `&shuffleSeed=${shuffleSeed}`;
    }
    return this.http.get<Photo[]>(url);
  }

  getGlobalStats(): Observable<GlobalStats> {
    return this.http.get<GlobalStats>(`${this.apiBase}/admin/global-stats`);
  }

  getTopStats(): Observable<any> {
    return this.http.get<any>(`${this.apiBase}/photos/stats/top`);
  }

  getMoreStats(endpoint: string): Observable<any[]> {
    return this.http.get<any[]>(`${this.apiBase}/${endpoint}`);
  }

  getSimilarPhotos(id: number, skip: number = 0, take: number = 20): Observable<Photo[]> {
    return this.http.get<Photo[]>(`${this.apiBase}/photos/${id}/similar?skip=${skip}&take=${take}`);
  }

  guessScore(id: number): Observable<GuessScoreResult> {
    return this.http.get<GuessScoreResult>(`${this.apiBase}/photos/${id}/guess-score`);
  }

  getDedupPreview(albumId: string, similarity: number = 93.0): Observable<any[]> {
    return this.http.get<any[]>(`${this.apiBase}/albums/dedup-preview/${encodeURIComponent(albumId)}?similarity=${similarity}`);
  }

  deletePhoto(id: number): Observable<any> {
    return this.http.delete<any>(`${this.apiBase}/photos/${id}`).pipe(
      tap(() => this.ratingChanged$.next())
    );
  }

  bulkDelete(photoIds: number[]): Observable<any> {
    return this.http.post<any>(`${this.apiBase}/photos/bulk-delete`, photoIds);
  }

  searchByImage(file: File, take: number = 20): Observable<Photo[]> {
    const formData = new FormData();
    formData.append('file', file);
    return this.http.post<Photo[]>(`${this.apiBase}/photos/search-by-image?take=${take}`, formData);
  }
}
