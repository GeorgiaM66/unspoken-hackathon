import { useKiroweenPlayback } from './KiroweenPlayback';
import { FilmRefinement } from './FilmRefinement';
import { fileSize } from './mediaFormat';
import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { MemoryWall } from './MemoryWall';
import { NarrationReview } from './NarrationReview';
import { ReferenceReview, type ReferenceCapability } from './ReferenceReview';
import { MusicReview } from './MusicReview';
import { MixedMedia, FilmHistory, type Collection, type DurationLimit, type Editing } from './MixedMedia';

function CreativeSettings({ projectId, revision, onSaved, review, excerptStart, filmSeconds, onExcerpt, excerptDisabled, durationStatus }: {
  projectId: string; revision: number; onSaved?: () => void;
  durationStatus?: string; excerptDisabled?: boolean; excerptStart?: number; filmSeconds?: number; onExcerpt?: (start?: number, soundtrackChanged?: boolean) => void;
  review?: (settings: {track: string; reference: string; rhythm: string; referenceProcessing: boolean}) => React.ReactNode;
}) {
  const [referenceProcessing, setReferenceProcessing] = useState(false);
  const [reference, setReference] = useState<ReferenceCapability>('none');
  const [referenceName, setReferenceName] = useState<string | null>();
  const [soundtrack, setSoundtrack] = useState<'none' | 'music' | 'sync'>('none');
  const [track, setTrack] = useState<{name: string; authorized: boolean} | null>();
  const rhythm = [
    reference === 'rhythm' || reference === 'both' ? 'Reference-guided pacing' : 'Follow the story',
    soundtrack === 'sync' ? 'Match cuts to the music when possible' : '',
  ].filter(Boolean).join(' · ');
  return <>
    <section className="studio-creative-settings studio-functional" aria-labelledby="studio-creative-title">
      <h3 className="studio-section-title" id="studio-creative-title">Creative settings</h3>
      <ReferenceReview projectId={projectId} revision={revision} request={request}
        onRhythmChange={setReference} onReferenceName={setReferenceName} onSaved={onSaved}
        onProcessingChange={setReferenceProcessing} />
      <MusicReview projectId={projectId} revision={revision} request={request}
        referenceProcessing={referenceProcessing} onMusicChange={setSoundtrack} onTrackChange={setTrack} onSaved={onSaved} excerptStart={excerptStart} filmSeconds={filmSeconds} excerptDisabled={excerptDisabled} onExcerpt={onExcerpt} durationStatus={durationStatus} />
    </section>
    {review?.({
      track: track === undefined ? 'Loading soundtrack' : track ? track.name + (track.authorized ? '' : ' · confirm usage rights') : 'No soundtrack',
      reference: referenceName === undefined ? 'Loading reference' : referenceName
        ? referenceName + ' · ' + ({ none: 'not applied', rhythm: 'editing rhythm', title: 'title cadence', both: 'rhythm and title cadence' }[reference])
        : 'No reference',
      rhythm, referenceProcessing,
    })}
  </>;
}

type Scene = { scene_id: string; caption: string };
type Photo = { asset_id: string; name: string };
const MAX_PHOTO_BYTES = 8 * 1024 * 1024;

function photoIssue(file: File) {
  if (!/\.(?:jpe?g|png)$/i.test(file.name)) return 'Choose a JPG or PNG.';
  if (!file.size) return 'This file is empty.';
  if (file.size > MAX_PHOTO_BYTES) return `This photo exceeds ${fileSize(MAX_PHOTO_BYTES)}.`;
  return '';
}

function LocalPhotoPreview({ file }: { file: File }) {
  const [url, setURL] = useState('');
  useEffect(() => {
    if (typeof URL.createObjectURL !== 'function') return;
    const preview = URL.createObjectURL(file);
    setURL(preview);
    return () => URL.revokeObjectURL(preview);
  }, [file]);
  return url ? <img className="studio-local-preview" src={url} alt="" /> : null;
}
type StoryProject = {
  project_id: string;
  revision: number;
  story: string;
  title?: string | null;
  plan: { scenes: Scene[] } | null;
  approval: { scope: 'story_only' } | null;
  assets?: Photo[];
  binding?: { assignments: Record<string, string> } | null;
  media_approval?: { scope: 'media_bound' } | null;
  intelligence_origin?: { proposal: { working_title: { text: string } | null } };
};
type PhotoContext = { description?: string; city?: string };
type AIState = {
  reference_enabled?: boolean;
  speech_enabled?: boolean;
  voice_previews_available?: boolean;
  local_render_enabled?: boolean;
  speech_recording_available?: boolean;
  speech_candidate_available?: boolean;
  mixed_media_enabled?: boolean;
  narration_enabled?: boolean;
  pacing_enabled?: boolean;
  revision: number; context_generation: number; story_provider: string | null; vision_provider: string | null; provider_preview_only?: boolean; hosted_vision_batches?: boolean;
  analysed_asset_ids: string[]; photo_context: Record<string, PhotoContext>; assignment_conflicts: string[];
};
type Candidate = {
  asset_id: string; classification: 'direct' | 'contextual' | 'atmospheric' | 'editorial';
  location_status?: string; relationships?: { term: string }[]; editorial_basis?: { term: string }[];
  verified_evidence?: { matched: string[] };
};
type Recommendations = {
  project_id: string; revision: number; context_generation: number;
  scenes: { scene_id: string; candidates: Candidate[] }[];
  assets_without_any_recommendation: string[];
};
const recommendationLabels = {
  direct: 'Direct visual match', contextual: 'Contextual fit', atmospheric: 'Atmospheric fit', editorial: 'Editorial option',
};
const recommendationLimits = {
  direct: 'Visible details match the scene. Review before using.',
  contextual: 'Related subject matter may support the scene.',
  atmospheric: 'May suit the mood without depicting the scene.',
  editorial: 'May suit the sequence as a creative choice.',
};
class RevisionConflict extends Error {}
class StoryServiceError extends Error {
  constructor(message: string, readonly status: number) { super(message); }
}

function encodePhoto(file: File) {
  return new Promise<{ name: string; data: string }>((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('Could not read a selected photo.'));
    reader.onload = () => resolve({ name: file.name, data: String(reader.result).split(',', 2)[1] });
    reader.readAsDataURL(file);
  });
}

async function request<T>(path: string, body?: object, uploadHeaders?: Record<string, string>): Promise<T> {
  const referenceUpload = !!uploadHeaders && path.endsWith('/reference/upload');
  const renderStatus = body === undefined && /\/render(?:\?|$)/.test(path);
  let response: Response;
  try {
    response = await fetch(`/api/story-projects${path}`, body === undefined ? (renderStatus ? {cache: 'no-store', signal: AbortSignal.timeout(10000)} : /\/music$/.test(path) ? {signal: AbortSignal.timeout(8000)} : undefined) : {
      method: 'POST',
      headers: uploadHeaders ? { ...uploadHeaders, 'Content-Type': 'application/octet-stream' } : { 'Content-Type': 'application/json' },
      body: body instanceof File ? body : JSON.stringify(body),
      signal: uploadHeaders ? AbortSignal.timeout(path.endsWith('/mixed/upload') ? 340000 : referenceUpload ? 195000 : 140000) : path.endsWith('/photos') ? AbortSignal.timeout(120000) : path.includes('/music/') ? AbortSignal.timeout(20000) : undefined,
    });
  } catch (error) {
    if (error instanceof Error && error.name === 'TimeoutError') {
      if (referenceUpload) throw new Error('The reference upload timed out. Check whether the video was saved before trying again.');
      if (renderStatus) throw new Error('Checking film status timed out.');
      if (path.includes('/music') && !uploadHeaders) throw new Error('The music request timed out. Check the saved settings before trying again.');
      throw new Error('The upload timed out. Reopen the project to check whether it finished before retrying.');
    }
    if (referenceUpload) throw new Error('The reference connection was interrupted. Check whether the video was saved before trying again.');
    throw new Error('The local story service is unavailable. Check that it is running and try again.');
  }
  if (renderStatus && [401, 403, 404].includes(response.status)) {
    throw new StoryServiceError('Film access is unavailable. Sign in again or reopen this project.', response.status);
  }
  if (!response.headers.get('content-type')?.includes('application/json')) {
    if (referenceUpload && response.status === 413) throw new Error('This reference is too large for the upload service.');
    if (referenceUpload && [408, 504].includes(response.status)) throw new Error('The reference upload timed out. Try a smaller copy or a faster connection.');
    if (referenceUpload) throw new Error('The upload service could not confirm the reference. Check whether it was saved before trying again.');
    throw new Error('The local story service is unavailable.');
  }
  const result = await response.json();
  if (!response.ok) {
    const message = result.error === 'Action not found.'
      ? 'Restart the local story service and try again.'
      : (typeof result.error === 'string' ? result.error : '').replace(/(\d+(?:\.\d+)?)\s*(KiB|MiB|GiB)\b/g, (_match: string, size: string, unit: string) =>
          fileSize(Number(size) * 1024 ** ({ KiB: 1, MiB: 2, GiB: 3 }[unit] ?? 0))) || 'The story action failed.';
    if (result.code === 'STALE_REVISION') throw new RevisionConflict(message);
    throw new StoryServiceError(message, response.status);
  }
  return result;
}

export const storyRequest = (path = '', body?: object) => request<StoryProject>(path, body);
type RenderJob = { job_id: string; state: 'queued' | 'running' | 'verifying' | 'succeeded' | 'failed'; error: string | null };
type RenderStatus = { enabled: boolean; revision: number; job: RenderJob | null; assignment_conflicts?: string[] };
const activeJob = (job?: RenderJob | null) =>
  job?.state === 'queued' || job?.state === 'running' || job?.state === 'verifying';

const filmProgress: Partial<Record<RenderJob['state'], string>> = {
  queued: 'Your film is queued.',
  running: 'Bringing your scenes together…',
  verifying: 'Checking your film before playback…',
};

function FilmPlayback({ src, onPlaybackChange, onEdit, onError, showStories = true, surpriseEligible = false }: {
  src: string; onPlaybackChange?: (playing: boolean) => void; onEdit?: () => void;
  onError?: () => void; showStories?: boolean; surpriseEligible?: boolean;
}) {
  const film = useRef<HTMLVideoElement>(null);
  const surprise = useKiroweenPlayback(film, surpriseEligible);
  return <div className="film-result">
    <div className={surprise.phase ? `film-playback film-playback--${surprise.phase}` : 'film-playback'}>
    <video ref={film} key={src} controls playsInline preload="metadata" aria-label="Verified project film" src={src}
      onPlay={() => { if (!surprise.onPlay()) onPlaybackChange?.(true); }} onPause={() => onPlaybackChange?.(false)}
      onEnded={() => onPlaybackChange?.(false)} onError={onError} />
    {surprise.overlay}
    </div>
    <div className="film-details">
      {surprise.showEditionNotice && <small>Kiroween Edition includes a brief spooky audiovisual surprise.</small>}
      <a className="button primary" href={`${src}/download`}>Download film</a>
      {onEdit && <button type="button" className="button quiet" onClick={onEdit}>Edit film</button>}
      {showStories && <a className="button quiet" href="#stories">My stories</a>}
    </div>
  </div>;
}

export function FilmRender({ projectId, revision, approved, timing, composition, summary, onPlaybackChange, onEdit, onEditShot, initialRenderStatus, hidePlayer, onCompleted }: {
  projectId: string; revision: number; approved: boolean; timing?: string; composition?: string; summary?: string;
  onPlaybackChange?: (playing: boolean) => void;
  onEdit?: () => void;
  onEditShot?: (job: string) => void;
  hidePlayer?: boolean;
  onCompleted?: (job: string) => void;
  initialRenderStatus?: RenderStatus;
}) {
  const route = `/${projectId}/render`;
  const [status, setStatus] = useState<RenderStatus | undefined>(initialRenderStatus);
  const [completedJob, setCompletedJob] = useState<string>();
  const observedJob = useRef<RenderJob | null>(initialRenderStatus?.job ?? null);
  const submissionSeen = useRef(initialRenderStatus);
  const scope = `${route}:${revision}:${composition ?? timing ?? ''}`;
  const observedScope = useRef(scope);
  const [starting, setStarting] = useState(false);
  const inFlight = useRef(false);
  const [error, setError] = useState('');
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const [statusCheck, setStatusCheck] = useState(0);
  const polling = activeJob(status?.job);
  const jobId = status?.job?.job_id;
  const blocked = !!status?.assignment_conflicts?.length;

  function acceptStatus(result: RenderStatus) {
    const job = result.revision === revision && !result.assignment_conflicts?.length ? result.job : null;
    const previous = observedJob.current;
    if (job && previous?.job_id === job.job_id && !activeJob(previous) && activeJob(job)) return;
    if (job?.state === 'succeeded' && activeJob(previous) && previous?.job_id === job.job_id) {
      setCompletedJob(job.job_id);
    }
    observedJob.current = job;
    setStatus(result);
  }

  useEffect(() => {
    if (!approved) return;
    let current = true;
    let timer: ReturnType<typeof setTimeout>;
    if (observedScope.current !== scope) {
      observedScope.current = scope;
      observedJob.current = null;
      setStatus(undefined);
    }
    if (submissionSeen.current !== initialRenderStatus) {
      submissionSeen.current = initialRenderStatus;
      if (initialRenderStatus?.job && initialRenderStatus.revision === revision) {
        acceptStatus(initialRenderStatus);
      }
    }
    const deadline = Date.now() + 15 * 60_000;
    let interruptions = 0;
    async function refresh() {
      const tracked = observedJob.current;
      try {
        const query = timing ? `?timing=${timing}` : composition
          ? `?composition=${composition}${tracked ? `&job=${tracked.job_id}` : ''}` : '';
        const result = await request<RenderStatus>(route + query);
        if (!current) return;
        if (tracked && observedJob.current?.job_id !== tracked.job_id) return;
        if (result.revision === revision && tracked && result.job?.job_id !== tracked.job_id &&
            !result.assignment_conflicts?.length && result.enabled) {
          throw new Error('The submitted film is not yet visible.');
        }
        acceptStatus(result);
        interruptions = 0;
        setError('');
        setNeedsRefresh(false);
        if (result.revision === revision && activeJob(result.job)) {
          if (Date.now() < deadline) timer = setTimeout(() => void refresh(), 1000);
          else throw new Error('Film status monitoring paused. Check the saved job to continue.');
        }
      } catch (failure) {
        if (!current) return;
        const denied = failure instanceof StoryServiceError && [401, 403, 404].includes(failure.status);
        if (!denied && Date.now() < deadline && ++interruptions <= 6) {
          setError('Reconnecting to check film status…');
          timer = setTimeout(() => void refresh(), Math.min(1000 * 2 ** (interruptions - 1), 5000));
          return;
        }
        setNeedsRefresh(true);
        setError(failure instanceof Error ? failure.message : 'Film status is unavailable.');
      }
    }
    void refresh();
    return () => { current = false; clearTimeout(timer); };
  }, [route, revision, approved, jobId, timing, composition, statusCheck, initialRenderStatus, scope]);
  useEffect(() => () => onPlaybackChange?.(false), [onPlaybackChange]);

  async function start() {
    if (!approved || blocked || !status?.enabled || status.revision !== revision || status.job?.state === 'succeeded'
        || needsRefresh || polling || inFlight.current) return;
    inFlight.current = true;
    setStarting(true);
    setError('');
    try {
      acceptStatus(await request<RenderStatus>(route, { revision, confirmed: true, ...(timing ? { timing_sha256: timing } : composition ? {voiceover: "mixed_no_voice", composition_sha256: composition} : {}) }));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Film generation could not start.');
      setNeedsRefresh(true);
    } finally {
      inFlight.current = false;
      setStarting(false);
    }
  }

  const job = approved && !blocked && status?.revision === revision ? status.job : null;
  const successfulJob = job?.state === 'succeeded' ? job.job_id : undefined;
  useEffect(() => { if (successfulJob) onCompleted?.(successfulJob); }, [successfulJob, onCompleted]);
  const artifact = job?.state === 'succeeded' ? `/api/story-projects/${projectId}/artifacts/${job.job_id}` : '';
  const heading = timing ? 'pacing-film-heading' : 'film-heading';
  const progress = starting ? 'Starting your film…' : !needsRefresh && job && filmProgress[job.state];
  return <section className="edit-panel keep-film" aria-labelledby={heading}>
    <h3 id={heading} className={artifact && !timing ? 'keep-ready-title' : undefined}>
      {timing ? 'Reference-timed film' : artifact ? 'Your film is ready' : job?.state === 'failed' ? 'Your film couldn’t be created' : progress ? 'Creating your film' : composition ? 'Your film will appear here' : 'Make it a film'}
      {artifact && !timing && <svg className={`keep-completion${completedJob === job?.job_id ? ' keep-completion--fresh' : ''}`}
        viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <circle cx="12" cy="12" r="11" fill="currentColor" />
        <path d="m7 12 3.3 3.4L17 9" pathLength="1" fill="none" stroke="var(--base)"
          strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
      </svg>}
    </h3>
    {!artifact && approved && !composition && <>
      {summary && <p>{summary}</p>}
      <p>{composition ? "720 × 1280 · 30 fps · MP4" : "Five scenes · 30 seconds · 720 × 1280 · 30 fps · Silent MP4"}</p>
    </>}
    {!artifact && !progress && !needsRefresh && (!composition || job?.state === 'failed') && <button className="button primary"
      disabled={!approved || blocked || !status?.enabled || status.revision !== revision}
      onClick={() => void start()}>{job?.state === 'failed' ? (composition ? 'Retry' : 'Try again') : timing ? 'Generate with approved timing' : 'Create your film'}</button>}
    {composition && !job && !progress && <button type="button" className="button quiet" onClick={onEdit}>Back to Discover &amp; Shape</button>}
    {approved && status && !status.enabled && !artifact && (composition && job?.state === 'failed'
      ? <button type="button" className="button quiet" onClick={() => setStatusCheck(value => value + 1)}>Check whether you can retry</button>
      : <p>Film creation is disabled in the local service.</p>)}
    {approved && status && status.revision !== revision && <p role="alert">The project changed. Reopen it to review the current approvals.</p>}
    {blocked && <p role="alert">Review the conflicting photo assignment before generating a film.</p>}
    {progress && <div className="keep-progress" role="status"><p>{progress}</p><progress aria-label={progress} /></div>}
    {job?.error && <p role="alert">{job.error} Your approved story and photo choices are still saved.</p>}
    {error && <p role="alert">{error}</p>}
    {needsRefresh && <button className="button quiet" onClick={() => {
      setError('');
      setNeedsRefresh(false);
      setStatusCheck(value => value + 1);
    }}>Check film status</button>}
    {artifact && !hidePlayer && <FilmPlayback key={artifact} src={artifact} surpriseEligible={!!composition} onPlaybackChange={onPlaybackChange}
      onEdit={(onEditShot || onEdit) ? () => job && onEditShot ? onEditShot(job.job_id) : onEdit?.() : undefined}
      onError={() => setError('This film is unavailable. Reopen the project to refresh its status.')}
      showStories={!timing} />}
  </section>;
}

type PacingProposal = { status: string; reason?: string; baseline_frames?: number[];
  scenes: { scene_id: string; frames: number; minimum_frames: number; words: number }[];
  target: { readability: { words_per_minute: number; caption_padding_ms: number; minimum_hold_ms: number } };
  applied_traits?: string[]; unsatisfied_traits?: string[]; limitations?: string[] };
type PacingState = { catalog: { id: string; title: string; profile_sha256: string; source_sha256: string;
  strength_percent: number; traits: string[]; deferred: string[] }; proposal?: PacingProposal;
  proposal_sha256?: string; approval?: { proposal_sha256: string } };

export function PacingReview({ projectId, revision, canRender, renderTarget, onDirtyChange }: {
  projectId: string; revision: number; canRender: boolean;
  renderTarget?: HTMLElement | null; onDirtyChange?: (dirty: boolean) => void;
}) {
  const [state, setState] = useState<PacingState>();
  const [selected, setSelected] = useState(false);
  const [frames, setFrames] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const inFlight = useRef(false);
  const path = `/${projectId}/pacing`;
  function apply(saved: PacingState) {
    setState(saved);
    setFrames(saved.proposal?.scenes.map(row => String(row.frames)) ?? []);
  }
  useEffect(() => {
    let active = true;
    request<PacingState>(path).then(saved => {
      if (active) { apply(saved); setSelected(!!saved.proposal); }
    }).catch((failure: Error) => { if (active) setError(failure.message); });
    return () => { active = false; };
  }, [path, revision]);
  const proposal = state?.proposal;
  const dirty = proposal?.scenes.some((row, i) => String(row.frames) !== frames[i]);
  useEffect(() => { onDirtyChange?.(!!dirty); }, [dirty, onDirtyChange]);
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);
  const valid = frames.every(frame => /^\d+$/.test(frame)) && frames.reduce((sum, frame) => sum + Number(frame), 0) === 900
    && frames.every((frame, index) => Number(frame) >= (proposal?.scenes[index]?.minimum_frames ?? 1));
  const timing = canRender && selected && !dirty && !busy && valid ? state?.approval?.proposal_sha256 : undefined;

  async function act(action: 'generate' | 'edit' | 'approve' | 'clear') {
    if (!state || busy || inFlight.current || !canRender) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    try {
      if (action === 'approve' && (!state.proposal_sha256 || dirty || !valid)) return;
      if (action === 'edit' && !valid) return;
      if (action === 'clear') {
        await request(path, { revision, profile_id: null, edited_frames: null });
      } else {
        const edited_frames = action === 'edit' || (action === 'approve' && proposal?.status === 'manual_review')
          ? frames.map(Number) : null;
        const payload = { revision, profile_id: state.catalog.id, edited_frames };
        if (action === 'approve') {
          await request(`/${projectId}/approve-pacing`, { ...payload, confirmed: true, proposal_sha256: state.proposal_sha256 });
        } else {
          const result = await request<PacingProposal | { proposal: PacingProposal }>(path, payload);
          if ('reason' in result && result.reason) { setError(result.reason); return; }
        }
      }
      apply(await request<PacingState>(path));
      if (action === 'clear') setSelected(false);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Timing review failed.');
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  return <section className="edit-panel" aria-labelledby="pacing-heading">
    <h2 id="pacing-heading">Review reference timing</h2>
    <p>Compare your fixed timing with a reviewed pacing profile. Your images, captions, and scene order stay the same.</p>
    {error && <p role="alert">{error}</p>}
    {state && <>
      <label>Reference style <select value={selected ? state.catalog.id : ''} disabled={busy}
        onChange={event => {
          if (event.target.value) setSelected(true);
          else if (state.proposal) void act('clear');
          else setSelected(false);
        }}><option value="">Fixed timing</option><option value={state.catalog.id}>{state.catalog.title}</option></select></label>
      {selected && <>
        <p>Preloaded human-reviewed duration bands · {state.catalog.strength_percent}% strength</p>
        <details><summary>Source and transfer limits</summary>
          <p>Profile fingerprint <code className="pacing-fingerprint">{state.catalog.profile_sha256}</code></p>
          <p>Source fingerprint <code className="pacing-fingerprint">{state.catalog.source_sha256}</code></p>
          <p>Available: {state.catalog.traits.join(', ')}. Deferred: {state.catalog.deferred.map(value => value.replace(/_/g, ' ')).join(', ')}.</p>
        </details>
        <button className="button quiet" disabled={busy || !canRender} onClick={() => void act('generate')}>Propose timing</button>
        {proposal && <div className="creator-ai-review">
          <p>Reading policy: {proposal.target.readability.words_per_minute} words/minute, {proposal.target.readability.caption_padding_ms} ms padding,
            {' '}{proposal.target.readability.minimum_hold_ms} ms minimum hold.</p>
          {proposal.scenes.map((row, i) => <label key={row.scene_id}>
            Scene {i + 1} · fixed {proposal.baseline_frames?.[i]} frames · reading minimum {row.minimum_frames} frames · {row.words} words
            <input aria-label={`Scene ${i + 1} proposed frames`} type="number" min={row.minimum_frames} max={900}
              disabled={busy} value={frames[i] ?? ''} onChange={event => setFrames(frames.map((value, index) => i === index ? event.target.value : value))} />
          </label>)}
          <p>{frames.reduce((sum, frame) => sum + Number(frame), 0)} of 900 frames · 30 FPS</p>
          {dirty && !valid && <p role="alert">Meet every reading minimum and allocate exactly 900 frames.</p>}
          <p>Applied: {proposal.applied_traits?.join(', ').replace(/_/g, ' ') || 'None'}. Unmet: {proposal.unsatisfied_traits?.join(', ').replace(/_/g, ' ') || 'None'}.</p>
          {proposal.limitations?.map(limit => <p key={limit}>{limit}</p>)}
          <div className="actions">
            <button className="button quiet" disabled={busy || !canRender || !dirty || !valid} onClick={() => void act('edit')}>Save timing edits</button>
            <button className="button primary" disabled={busy || !canRender || dirty || !valid || !!state.approval}
              onClick={() => void act('approve')}>Approve this timing</button>
          </div>
          {state.approval && !dirty && <p role="status">This timing is approved.</p>}
        </div>}
      </>}
    </>}
    {timing && (renderTarget === undefined
      ? <FilmRender key={timing} projectId={projectId} revision={revision} approved timing={timing} />
      : renderTarget && createPortal(<FilmRender key={timing} projectId={projectId} revision={revision} approved timing={timing} />, renderTarget))}
  </section>;
}
export const manageStory = (id: string, action: 'rename' | 'delete', body: object) =>
  request<{ ok: true }>(`/${id}/${action}`, body);

export type SavedStory = {
  project_id: string; title: string; scene_count: number; photo_count: number; status: string;
  revision?: number; empty_shell?: boolean; video_count?: number; story_approved?: boolean; current_film_id?: string | null; preview_path?: string;
  historical_films?: { job_id: string; revision: number }[];
};

export async function listStories() {
  const result = await request<{ projects: SavedStory[] }>('');
  if (!Array.isArray(result.projects)) throw new Error('Restart the local story service to load saved stories.');
  return result.projects;
}

const studioStages = [
  { id: 'begin', label: 'Begin & Gather' },
  { id: 'shape', label: 'Discover & Shape' },
  { id: 'keep', label: 'Keep' },
] as const;

type StudioStage = typeof studioStages[number]['id'];

export function StoryCreation({ projectId, initialKeep, onDirtyChange }: { projectId: string; initialKeep?: boolean; onDirtyChange?: (dirty: boolean) => void }) {
  const [view, setView] = useState<StudioStage | undefined>(initialKeep ? "keep" : undefined);
  const [timingTarget, setTimingTarget] = useState<HTMLDivElement | null>(null);
  const [timingDirty, setTimingDirty] = useState(false);
  const [project, setProject] = useState<StoryProject>();
  const [story, setStory] = useState('');
  const [scenes, setScenes] = useState<Scene[]>([]);
  const [selectedSceneId, setSelectedSceneId] = useState<string>();
  const [photoTarget, setPhotoTarget] = useState<string>();
  const [dragOver, setDragOver] = useState(false);
  const [sceneSaveFailed, setSceneSaveFailed] = useState(false);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [draftFailed, setDraftFailed] = useState(false);
  const [assignments, setAssignments] = useState<Record<string, string>>({});
  const [filmPlaying, setFilmPlaying] = useState(false);
  const [mixedRefresh, setMixedRefresh] = useState(0);
  const collectionGeneration = useRef(0);
  function refreshMixedReview() {
    collectionGeneration.current += 1;
    setMixedApproval(null);
    setMixedReview(undefined);
    setMixedRefresh(value => value + 1);
  }
  const [persistedMixedApproval, setMixedApproval] = useState<string | null>(null);
  const [collection, setCollection] = useState<Collection>();
  const [mixedReview, setMixedReview] = useState<{frames: number; cue_count: number; review_sha256: string; transitions?: unknown[]}>();
  const [transitionChoice, setTransitionChoice] = useState<boolean>();
  const [durationChoice, setDurationChoice] = useState<DurationLimit>();
  const [voiceMode, setVoiceMode] = useState<'none' | 'mine' | 'ai'>();
  const [storyScriptTarget, setStoryScriptTarget] = useState<HTMLDivElement | null>(null);
  const [historyJob, setHistoryJob] = useState<string>();
  const [historyError, setHistoryError] = useState(false);
  const [filmRefresh, setFilmRefresh] = useState(0);
  const historyPlayer = useRef<HTMLHeadingElement>(null);
  const [refiningJob, setRefiningJob] = useState<string>();
  const [editingChoice, setEditingChoice] = useState<Editing>();
  const [checkedFrames, setCheckedFrames] = useState<number>();
  const [mixedError, setMixedError] = useState('');
  const [reviewingMixed, setReviewingMixed] = useState(false);
  const [submittedFilm, setSubmittedFilm] = useState<{approval:string; status:RenderStatus}>();
  const mixedReviewInFlight = useRef(false);
  const filmFeedback = useRef<HTMLDivElement>(null);
  const [voiceReviewNeeded, setVoiceReviewNeeded] = useState(false);
  const [narrationDirty, setNarrationDirty] = useState(false);
  const [suggestionChoices, setSuggestionChoices] = useState<Record<string, string>>({});
  const [files, setFiles] = useState<File[]>([]);
  const [fileInput, setFileInput] = useState(0);
  const inFlight = useRef(false);
  const [uploading, setUploading] = useState(false);
  const [uploadMessage, setUploadMessage] = useState('');
  const [photoError, setPhotoError] = useState('');
  const [ai, setAI] = useState<AIState>();
  const [aiMessage, setAIMessage] = useState('');
  const [aiFailure, setAIFailure] = useState(false);
  const [pendingAction, setPendingAction] = useState('');
  const [stale, setStale] = useState(false);
  const [chosenPhotos, setChosenPhotos] = useState<string[]>([]);
  const [storyGeneration, setStoryGeneration] = useState<{phase: 'running' | 'failed' | 'complete'; message: string}>();
  const [consent, setConsent] = useState<{ kind: 'story'; revision: number; story: string; reviewedSha?: string; dispatchEnabled?: boolean; tokenEstimate?: number; completionCap?: number; attemptStatus?: string; allowanceConsumed?: boolean; recoveryAuthorized?: boolean; model?: string } |
    { kind: 'photos'; revision: number; ids: string[]; reviewedSha?: string; images?: {asset_id:string; preview:string}[] }>();
  const [recommendations, setRecommendations] = useState<Recommendations>();
  const [editingContext, setEditingContext] = useState<{ id: string; description: string; city: string }>();
  const [projectTitle, setProjectTitle] = useState('');
  const activeProject = useRef<string | null>(null);

  function acceptAI(state: AIState, revision: number) {
    if (state.revision !== revision) throw new RevisionConflict('The project changed. Reload it before continuing.');
    setAI(state);
    return state;
  }

  async function refreshAI(revision: number) {
    const state = await request<AIState>(`/${projectId}/ai`);
    if (activeProject.current === projectId) return acceptAI(state, revision);
  }

  async function refreshRecommendations(revision: number, state: AIState) {
    const result = await request<Recommendations>(`/${projectId}/recommend`, { revision });
    if (activeProject.current !== projectId) return;
    if (result.project_id !== projectId || result.revision !== revision || result.context_generation !== state.context_generation) {
      throw new RevisionConflict('The recommendations changed. Reload the project before using them.');
    }
    setRecommendations(result);
  }

  function selectPhotos(next: File[]) {
    setFiles(next);
    setUploadMessage('');
    setPhotoError('');
  }

  function choosePhoto(sceneId: string, assetId: string, fromSuggestion = false) {
    if (busy || !canBind) return;
    setAssignments(current => ({ ...current, [sceneId]: assetId }));
    setSuggestionChoices(current => ({ ...current, [sceneId]: fromSuggestion ? assetId : '' }));
  }

  const [storySaveFailed, setStorySaveFailed] = useState(false);
  const [storyPreviewBusy, setStoryPreviewBusy] = useState(false);
  const storyPreviewPending = useRef(false);

  function apply(next: StoryProject) {
    setPhotoTarget(undefined);
    setSceneSaveFailed(false);
    setStorySaveFailed(false);
    setProject(next);
    setStory(next.story);
    setScenes(next.plan?.scenes.map(({ scene_id, caption }) => ({ scene_id, caption })) ?? []);
    setAssignments(next.binding?.assignments ?? {});
    setSuggestionChoices({});
    setRecommendations(undefined);
    setConsent(undefined);
    setEditingContext(undefined);
    setProjectTitle(next.title ?? next.intelligence_origin?.proposal.working_title?.text ?? '');
  }

  useEffect(() => {
    let active = true;
    activeProject.current = projectId;
    storyRequest(`/${projectId}`).then((next) => {
      if (active) {
        apply(next);
        void refreshAI(next.revision).catch((failure: Error) => {
          if (active) setAIMessage(failure.message);
        });
      }
    })
      .catch((failure: Error) => { if (active) setError(failure.message); })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; activeProject.current = null; };
  }, [projectId]);

  function actionFailure(failure: unknown) {
    if (failure instanceof RevisionConflict) {
      setStale(true);
      setRecommendations(undefined);
      setConsent(undefined);
    }
    return failure instanceof Error ? failure.message : 'The story action failed.';
  }

  async function reload() {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    setDraftFailed(false);
    try {
      const next = await storyRequest(`/${projectId}`);
      if (activeProject.current !== projectId) return;
      apply(next);
      setChosenPhotos([]);
      setFiles([]);
      setFileInput(index => index + 1);
      setStale(false);
      try { await refreshAI(next.revision); } catch (failure) { setAIMessage(actionFailure(failure)); }
    } catch (failure) {
      setError(actionFailure(failure));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  async function submit(action: string, value: object | (() => Promise<object>)) {
    if (!project || busy || stale || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setPendingAction(action);
    const drafting = action === 'generate' || action === 'generate-ai';
    if (drafting) setDraftFailed(false);
    if (action === 'generate-ai') setStoryGeneration({phase:'running',message:'Generating your story…'});
    if (action === 'save-story') { setStorySaveFailed(false); setConsent(undefined); }
    if (action === 'revise') setSceneSaveFailed(false);
    if (action === 'approve-media') setView(current => current ?? 'shape');
    if (action !== 'photos') setError('');
    if (action === 'photos') {
      setUploading(true);
      setUploadMessage('');
      setPhotoError('');
    }
    try {
      const fields = typeof value === 'function' ? await value() : value;
      const saved = await storyRequest(`/${projectId}/${action}`, { revision: project.revision, ...fields });
      if (activeProject.current !== projectId) return;
      const next = saved;
      if (activeProject.current !== projectId) return;
      apply(next);
      if (action === 'approve' && next.plan?.scenes.length === 5) {
        window.requestAnimationFrame(() => document.getElementById('studio-media-title')?.focus());
      }
      if (drafting) {
        if (action === 'generate-ai') setStoryGeneration({phase:'complete',message:'Your generated story is ready to review.'});
        setView('shape');
        window.requestAnimationFrame(() => document.getElementById('studio-shape-title')?.focus());
      }
      try { await refreshAI(next.revision); } catch (failure) { setAIMessage(actionFailure(failure)); }
      if (action === 'photos') {
        setChosenPhotos([]);
        setFiles([]);
        setFileInput((index) => index + 1);
        setUploadMessage('Five photos uploaded and checked. Choose a photo for each scene.');
      }
    } catch (failure) {
      if (activeProject.current !== projectId) return;
      const message = actionFailure(failure);
      if (action === 'generate-ai') {
        setStoryGeneration({phase:'failed',message:`${message} Your text and uploads are still here. If the provider received this request, a charge may be pending. Check Request details before taking another action.`});
        return;
      }
      if (action === 'photos') setPhotoError(message);
      else {
        setError(message);
        if (action === 'save-story') setStorySaveFailed(true);
        setDraftFailed(drafting && !(failure instanceof RevisionConflict));
        setSceneSaveFailed(action === 'revise' && !(failure instanceof RevisionConflict));
      }
    } finally {
      inFlight.current = false;
      setUploading(false);
      setBusy(false);
      setPendingAction('');
    }
  }

  async function runPhotoAction(action: 'analyse-photos' | 'recommend' | 'photo-context', fields: object = {}) {
    if (!project || !ai || ai.revision !== project.revision || busy || stale || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setPendingAction(action);
    setConsent(undefined);
    setAIMessage('');
    setAIFailure(false);
    try {
      if (action !== 'recommend') await request(`/${projectId}/${action}`, { revision: project.revision, ...fields });
      if (activeProject.current !== projectId) return;
      const state = await refreshAI(project.revision);
      if (!state || activeProject.current !== projectId) return;
      if (action === 'photo-context') setEditingContext(undefined);
      if (state.vision_provider) await refreshRecommendations(project.revision, state);
      else setRecommendations(undefined);
      setAIMessage(action === 'analyse-photos' ? 'Photo analysis is ready to review.'
        : action === 'photo-context' ? 'Photo context saved.' : 'Suggestions refreshed from saved observations.');
    } catch (failure) {
      setAIFailure(true);
      setAIMessage(actionFailure(failure));
    } finally {
      inFlight.current = false;
      setBusy(false);
      setPendingAction('');
    }
  }

  async function saveTitle() {
    if (!project || busy || stale || inFlight.current || !projectTitle.trim()) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    try {
      await manageStory(projectId, 'rename', { title: projectTitle.trim() });
      if (activeProject.current === projectId) {
        setProject({ ...project, title: projectTitle.trim() });
      }
    } catch (failure) {
      if (activeProject.current === projectId) setError(actionFailure(failure));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  function move(index: number, direction: number) {
    const next = [...scenes];
    const target = index + direction;
    [next[index], next[target]] = [next[target], next[index]];
    setScenes(next);
  }

  const storyChanged = project !== undefined && story !== project.story;
  const edits = scenes.some((scene, index) => {
    const saved = project?.plan?.scenes[index];
    return scene.scene_id !== saved?.scene_id || scene.caption !== saved?.caption;
  });
  const assets = project?.assets ?? [];
  const mixedMode = !!ai?.mixed_media_enabled && !assets.length && !project?.media_approval;
  const durationLimit = durationChoice ?? collection?.duration_limit ?? 'auto';
  const selectedVoice = voiceMode ?? (collection?.voice_mode === 'ai_voice' ? 'ai'
    : collection?.voice_mode === 'my_voice' || collection?.voiceover ? 'mine' : 'none');
  const savedEditing = collection?.editing ?? {};
  const editing = editingChoice ?? (durationChoice === undefined && voiceMode === undefined ? savedEditing :
    {...savedEditing, base_job: undefined, shot_index: undefined, shot_asset: undefined, shot_start: undefined});
  const mixedApproval = editingChoice === undefined && voiceMode === undefined && durationChoice === undefined && transitionChoice === undefined ? persistedMixedApproval : null;
  function acceptCollection(next: Collection) {
    if (project && next.revision !== project.revision) {
      if (!inFlight.current) setStale(true);
      return;
    }
    collectionGeneration.current += 1;
    setMixedReview(undefined);
    setCollection(next);
    setMixedApproval(next.approval);
  }
  useEffect(() => {
    if (!mixedMode || !project) return;
    let current = true;
    const generation = collectionGeneration.current;
    void request<Collection>(`/${projectId}/mixed`).then(next => {
      if (current && generation === collectionGeneration.current) acceptCollection(next);
    }).catch(err => { if (current) setMixedError(err.message); });
    return () => { current = false; };
  }, [mixedMode, projectId, project?.revision, mixedRefresh]);

  const refreshFilmHistory = useCallback(() => {
    const generation = collectionGeneration.current;
    void request<Collection>(`/${projectId}/mixed`).then(next => {
      setCollection(previous => generation === collectionGeneration.current && previous && previous.revision === next.revision
        ? {...previous, film_history: next.film_history, current_film: next.current_film} : previous);
    }).catch(() => {});
  }, [projectId]);
  function showVersion(job: string, edit = false) {
    setFilmPlaying(false);
    setHistoryError(false);
    setHistoryJob(job);
    setRefiningJob(edit ? job : undefined);
    requestAnimationFrame(() => {
      historyPlayer.current?.scrollIntoView({block: 'start'});
      historyPlayer.current?.focus({preventScroll: true});
      const player = historyPlayer.current?.parentElement?.querySelector('video');
      if (!edit) void player?.play().catch(() => {});
    });
  }

  async function deleteVersion(job: string) {
    const next = await request<Collection>(`/${projectId}/mixed/history/${job}/delete`, {confirmed: true});
    acceptCollection(next);
    if (refiningJob === job) setRefiningJob(undefined);
    if (collection?.current_film === job || submittedFilm?.status.job?.job_id === job) {
      setSubmittedFilm(undefined);
      setFilmRefresh(value => value + 1);
    }
    if ((historyJob ?? collection?.current_film) === job) {
      setFilmPlaying(false);
      setHistoryError(false);
      const latest = next.film_history?.[0]?.job_id;
      setHistoryJob(latest === next.current_film ? undefined : latest);
      if (!latest) {
        if (next.editing?.base_job) setEditingChoice({...next.editing, base_job: undefined,
          shot_index: undefined, shot_asset: undefined, shot_start: undefined});
        showStage('shape');
      }
    }
  }

  const settingsPayload = JSON.stringify(project && collection?.revision === project.revision ? {
    revision: project.revision, version: collection.version, duration_limit: durationLimit,
    transitions: transitionChoice ?? collection.transitions ?? true, editing,
    voice_mode: selectedVoice === 'ai' ? 'ai_voice' : selectedVoice === 'mine' ? 'my_voice' : 'none',
  } : null);
  type CheckedFilm = {frames: number; cue_count: number; review_sha256: string; transitions?: unknown[]};
  const [estimating, setEstimating] = useState(false);
  const [estimateError, setEstimateError] = useState('');


  async function reviewMixed(checkOnly = false, replacement?: Editing) {
    if (mixedReviewInFlight.current) return;
    if (!project || !collection || !project.approval || stale || storyChanged || edits) {
      setMixedError("Save and approve the current story before creating a film.");
      return;
    }
    mixedReviewInFlight.current = true;
    setVoiceReviewNeeded(false);
    setReviewingMixed(true);
    setMixedError('');
    try {
      const settings = JSON.parse(settingsPayload);
      if (replacement) settings.editing = {...settings.editing, shot_index:undefined, shot_asset:undefined, shot_start:undefined, caption_update:undefined, ...replacement};
      else if (settings.editing.base_job && (durationChoice !== undefined || voiceMode !== undefined))
        delete settings.editing.base_job;
      const checked = await request<CheckedFilm>(`/${projectId}/mixed/review`, settings);
      setMixedReview(checked);
      setCheckedFrames(checked.frames);
      if (checkOnly) return;
      if (!ai?.local_render_enabled) throw new Error("Local film creation is unavailable. Start the local rendering service to continue.");
      let approval = replacement ? null : mixedApproval;
      if (approval !== checked.review_sha256) {
        const next = await request<Collection>(`/${projectId}/mixed/approve`, {
          ...settings, confirmed: true, review_sha256: checked.review_sha256,
        });
        approval = next.approval;
        acceptCollection(next);
        setVoiceMode(undefined);
        setDurationChoice(undefined);
        setTransitionChoice(undefined);
        setEditingChoice(undefined);
      }
      if (!approval) throw new Error("Film settings changed. Try again.");
      const result = await request<RenderStatus>(`/${projectId}/render`,{
        revision:project.revision, confirmed:true, voiceover:"mixed_no_voice", composition_sha256:approval,
      });
      if (result.revision !== project.revision || !result.job) throw new Error("Film creation could not be confirmed. Check your film settings and try again.");
      collectionGeneration.current += 1;
      setMixedApproval(approval);
      setSubmittedFilm({approval,status:result});
      setRefiningJob(undefined);
      setHistoryJob(undefined);
      showStage('keep');
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Could not prepare the film.';
      const needsVoice = /BOUNDARIES_UNCONFIRMED|FIDELITY_UNVERIFIED|confirm listening and timing|select Use this voiceover/i.test(message);
      setVoiceReviewNeeded(needsVoice);
      setMixedError(needsVoice ? 'Listen to your voiceover, confirm the words, then select Use this voiceover.' : message);
      requestAnimationFrame(() => filmFeedback.current?.focus());
    } finally { mixedReviewInFlight.current = false; setReviewingMixed(false); }
  }

  const fileIssues = files.map(photoIssue);
  const selectionError = files.length > 0 && files.length !== 5 ? 'Choose exactly five photos.'
    : fileIssues.some(Boolean) ? 'Correct the files marked below.' : '';
  const canBind = !!project?.approval && !stale && !storyChanged && !edits && files.length === 0;
  const assigned = scenes.map((scene) => assignments[scene.scene_id]);
  const assignedCount = assigned.filter(id => assets.some(asset => asset.asset_id === id)).length;
  const targetIndex = scenes.findIndex(scene => scene.scene_id === photoTarget);
  const canChooseFiles = !busy && !stale && !storyChanged && !edits;
  const complete = assets.length === 5 && assigned.length === 5
    && assigned.every((id) => assets.some((asset) => asset.asset_id === id));
  const bindingChanged = scenes.some((scene) =>
    (assignments[scene.scene_id] ?? '') !== (project?.binding?.assignments[scene.scene_id] ?? ''));
  const conflicts = ai?.revision === project?.revision ? ai?.assignment_conflicts ?? [] : [];
  const hasCachedPhotos = ai?.revision === project?.revision && !!ai?.vision_provider && !!ai?.analysed_asset_ids?.length;
  const renderReady = !!project?.media_approval && canBind && !bindingChanged && !conflicts.length;
  const ranking = !storyChanged && !edits && !stale && recommendations?.revision === project?.revision
    && recommendations?.context_generation === ai?.context_generation ? recommendations : undefined;
  const photoURL = (id: string) => `/api/story-projects/${projectId}/photos/${id}`;
  const savedTitle = project?.title ?? project?.intelligence_origin?.proposal.working_title?.text;
  const titleChanged = !!project?.intelligence_origin?.proposal.working_title &&
    projectTitle !== (savedTitle ?? '');
  const savedContext = editingContext ? ai?.photo_context?.[editingContext.id] : undefined;
  const contextChanged = !!editingContext && (editingContext.description !== (savedContext?.description ?? '') ||
    editingContext.city !== (savedContext?.city ?? ''));
  const [mixedUploading, setMixedUploading] = useState(false);
  const [mixedUploadFailures, setMixedUploadFailures] = useState(false);
  const reportMixedUpload = useCallback((active: boolean, failures: boolean) => {
    setMixedUploading(active);
    setMixedUploadFailures(failures);
  }, []);
  const dirty = storyChanged || edits || bindingChanged || files.length > 0 || titleChanged || timingDirty || contextChanged || narrationDirty || mixedUploading || mixedUploadFailures;
  const recommendation: StudioStage = !project?.plan ? 'begin'
    : (mixedMode ? !!mixedApproval : !!project.media_approval && !conflicts.length) && !stale ? 'keep' : 'shape';
  const stage = view ?? recommendation;
  useEffect(() => {
    if (!mixedMode || stage !== 'shape' || !project?.approval || settingsPayload === 'null' || stale || storyChanged || edits) return;
    let current = true;
    setEstimating(true);
    setEstimateError('');
    const timer = setTimeout(() => {
      const settings = JSON.parse(settingsPayload);
      void request<CheckedFilm>(`/${projectId}/mixed/review`, settings).then(checked => {
        if (current) {
          setMixedReview(checked);
          setCheckedFrames(checked.frames);
        }
      }).catch(reason => {
        if (!current) return;
        setMixedReview(undefined);
        setCheckedFrames(undefined);
        setEstimateError(reason.message);
        if (reason instanceof RevisionConflict) {
          setStale(true);
          return;
        }
        if (settings.editing.excerpt_start != null) {
          const {excerpt_start: ignored, ...otherEditing} = settings.editing;
          void request<CheckedFilm>(`/${projectId}/mixed/review`, {...settings, editing: otherEditing})
            .then(estimate => { if (current) setCheckedFrames(estimate.frames); }).catch(() => {});
        }
      }).finally(() => { if (current) setEstimating(false); });
    }, 280);
    return () => { current = false; clearTimeout(timer); };
  }, [mixedMode, stage, project?.approval, projectId, settingsPayload, mixedRefresh, stale, storyChanged, edits, request]);
  const activeIndex = Math.max(0, scenes.findIndex(scene => scene.scene_id === selectedSceneId));
  const activeScene = scenes[activeIndex];
  const storyAIAvailable = !!project && ai?.revision === project.revision && !!ai.story_provider;
  const drafting = pendingAction === 'generate' || pendingAction === 'generate-ai';
  const next = !project?.plan ? 'Draft your story to start reviewing scenes.'
    : storyChanged ? 'Create a revised draft to apply your story changes.'
    : edits ? 'Save the scene changes before approving your story.'
    : !project.approval ? 'Review and approve your story.'
    : mixedMode ? (mixedApproval ? 'Open Keep for your film.' : 'Review creative settings before making the film.')
    : scenes.length !== 5 ? 'The photo workflow needs a five-scene draft.'
    : files.length ? 'Upload or clear the selected photos.'
    : !assets.length ? 'Upload five photos to choose visuals for your scenes.'
    : conflicts.length ? 'Resolve the conflicting photo assignments.'
    : !project.media_approval || bindingChanged ? 'Save and approve the photo assignments.'
    : timingDirty ? 'Save and review your timing changes to use them in a film.'
    : 'Open Keep to check film availability for this version.';
  const syncStatus = stale ? 'Project changed · reload required'
    : busy ? !project ? 'Loading project…' : drafting ? 'Saving your draft…' : pendingAction === 'revise' ? 'Saving scene changes…' : 'Working…'
    : draftFailed && error ? 'Draft save failed'
    : sceneSaveFailed && error ? 'Scene save failed'
    : storyChanged ? 'Unsaved story text'
    : error || photoError || aiFailure ? dirty ? 'Unsaved changes · action failed' : 'Action failed'
    : dirty ? 'Unsaved changes'
     : project ? project.plan ? 'Draft saved to this device' : project.story ? 'Story saved · no draft yet' : 'Project created · no draft yet' : 'Project unavailable';

  useEffect(() => { onDirtyChange?.(dirty); }, [dirty, onDirtyChange]);
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  async function previewStoryRequest() {
    if (!project || storyPreviewPending.current || mixedUploading || busy || stale || !story.trim()) return;
    const revision=project.revision;
    if (!mixedMode && !ai?.story_provider?.startsWith('openai:')) {
      setConsent({kind:'story',revision,story});
      return;
    }
    setStoryGeneration(undefined);
    storyPreviewPending.current=true;
    setStoryPreviewBusy(true);
    setError('');
    try {
      const preview=await request<{request_sha256:string;input_token_estimate:number;completion_cap:number;attempt_status:string;model:string;dispatch_enabled?:boolean;allowance_consumed?:boolean;recovery_authorized?:boolean}>(
        `/${projectId}/prepare-story-ai`,{revision,story});
      if (activeProject.current===projectId) setConsent({kind:'story',revision,story,reviewedSha:preview.request_sha256,
        dispatchEnabled:preview.dispatch_enabled,tokenEstimate:preview.input_token_estimate,completionCap:preview.completion_cap,attemptStatus:preview.attempt_status,allowanceConsumed:preview.allowance_consumed,recoveryAuthorized:preview.recovery_authorized,model:preview.model});
    } catch (failure) {
      if (activeProject.current===projectId) setError(actionFailure(failure));
    } finally {
      storyPreviewPending.current=false;
      setStoryPreviewBusy(false);
    }
  }

  function showStage(nextStage: StudioStage) {
    if (mixedUploading && nextStage !== stage) return;
    if (stage !== nextStage && narrationDirty &&
      !window.confirm('Leave this stage and discard unsaved narration changes?')) return;
    setView(nextStage);
    window.requestAnimationFrame(() => {
      const title = document.getElementById(`studio-${nextStage}-title`);
      title?.focus();
    });
  }

  return <div className="studio-page">
    <MemoryWall editing={dirty || (stage === 'keep' && filmPlaying)} />
    <section className="container inner-page story-creation studio">
    <div className="studio-header">
      <div><p className="studio-kicker">Personal Story Studio</p><h1>{savedTitle || 'Create your story'}</h1></div>
      <div className="studio-project-status"><span aria-live="polite">{syncStatus}</span></div>
    </div>
    <nav className="studio-stages" aria-label="Studio stages">
      {studioStages.map((item, index) => <button key={item.id} type="button"
        aria-current={stage === item.id ? 'step' : undefined} disabled={mixedUploading && stage !== item.id} onClick={() => showStage(item.id)}>
        <span className="studio-stage-number">0{index + 1}</span><span>{item.label}</span>
        {project && <small>{recommendation === item.id ? 'Recommended'
          : item.id === 'begin' && project.plan ? 'Draft saved'
          : item.id === 'shape' && renderReady ? 'Story and photos approved'
          : item.id === 'shape' && project.approval ? 'Story approved'
          : item.id === 'keep' && !renderReady ? 'Review required' : ''}</small>}
      </button>)}
    </nav>
    {project && (stale || !(stage === 'shape' && !project.plan)) && (stale || stage !== 'begin' || stage !== recommendation) && <div className="studio-next">
      {(stale || (stage !== 'begin' && (stage !== 'keep' || (mixedMode ? !!mixedApproval : renderReady)))) && <p>{stale ? 'Reload the project to check the latest saved version.' : next}</p>}
      {stage !== recommendation && stage !== 'keep' && <button type="button" className="button quiet" onClick={() => showStage(recommendation)}>
        Go to {studioStages.find(item => item.id === recommendation)?.label}</button>}
    </div>}
    {error && <p role="alert">{error}{draftFailed && ' Your text is still here. Review it and try again.'}
      {sceneSaveFailed && ' Your edits are still here. Review them and try again.'}</p>}
    {stale && <button className="button quiet" disabled={busy} onClick={() => {
      if (!dirty || window.confirm('Discard unsaved edits and load the latest saved version?')) void reload();
    }}>Reload project</button>}
    {busy && pendingAction !== 'generate-ai' && <p role="status">{uploading ? 'Uploading and checking photos…'
      : pendingAction === 'generate-ai' ? 'Shaping your story…'
      : pendingAction === 'analyse-photos' ? 'Analyzing selected photos…' : 'Working on your story…'}</p>}
    {project && <>
      <section hidden={stage !== 'begin'} className="studio-surface" aria-labelledby="studio-begin-title">
      <h2 id="studio-begin-title" tabIndex={-1}>Begin &amp; Gather</h2>
      <div className="edit-panel studio-story-entry">
        <div className="studio-story-invitation" id="story-invitation">
          <h3>What's on your mind?</h3>
          <p>Maybe it was a trip, an ordinary afternoon, or someone you wish you could see again…</p>
          <p>You don't need to have the right words yet.</p>
        </div>
        <label htmlFor="story-text">Your story</label>
        <textarea id="story-text" rows={5} maxLength={1300} value={story} disabled={busy || storyPreviewBusy} aria-describedby="story-invitation story-film-guidance"
          onChange={(event) => { setStory(event.target.value); setStoryGeneration(undefined); setStorySaveFailed(false); setConsent(undefined); }} />
        <div className="actions">
          <button type="button" className="button quiet" disabled={busy || storyPreviewBusy || mixedUploading || stale || !storyChanged || !story.trim()}
            onClick={() => void submit('save-story', {story})}>Save story</button>
          <span role="status">{pendingAction === 'save-story' ? 'Saving story…' : storySaveFailed
            ? 'Save failed. Your text is still here.' : storyChanged ? 'Unsaved changes' : project.story ? 'Saved' : ''}</span>
        </div>
      </div>
      {mixedMode && <MixedMedia projectId={projectId} revision={project.revision}
        request={request} onChange={acceptCollection} onUploadState={reportMixedUpload} visionAvailable={!!ai?.vision_provider} previewOnly={ai?.provider_preview_only} hostedVision={ai?.hosted_vision_batches} />}
      <div className="edit-panel studio-functional">
        <div className="actions">
          {project.plan && !storyChanged && <button type="button" className="button primary" disabled={busy || mixedUploading || stale}
            onClick={() => showStage('shape')}>Continue to Discover &amp; Shape</button>}
          {(!project.plan || storyChanged) && storyAIAvailable && !ai?.provider_preview_only && <button className="button primary"
            disabled={busy || storyPreviewBusy || mixedUploading || stale || !story.trim()}
            onClick={() => void previewStoryRequest()}>Discover my story</button>}
          {(!project.plan || storyChanged) && <button className={storyAIAvailable && !ai?.provider_preview_only ? 'button quiet' : 'button primary'}
            disabled={busy || storyPreviewBusy || mixedUploading || stale || !story.trim() || (!!project.plan && !storyChanged)}
            onClick={() => void submit('generate', { story })}>{storyAIAvailable && !ai?.provider_preview_only ? 'Create a draft without AI' : 'Continue to your story'}</button>}
        </div>
        {ai?.provider_preview_only && new URLSearchParams(window.location.search).get('developer') === '1' ? <details open={consent?.kind === 'story' || undefined}><summary>Developer validation</summary>
          <p>AI generation is disabled. A preview prepares the exact request locally. Generation requires separate approval and a dispatch-enabled session.</p>
          <button className="button quiet" disabled={busy || storyPreviewBusy || mixedUploading || stale || !story.trim()}
            onClick={() => void previewStoryRequest()}>Preview Story request</button>
        </details> : (!project.plan || storyChanged) && !storyAIAvailable && <p>This session makes a draft from your own words.</p>}
        {!story.trim() && <p>Write a few words about your memory to continue.</p>}
        {mixedUploading && <p>Your uploads are still being saved.</p>}
        {storyPreviewBusy && <p role="status">Preparing request for review…</p>}
        {pendingAction === 'generate-ai' && <div role="status"><p>Generating your story…</p><progress aria-label="Generating your story" /></div>}
        <p id="story-film-guidance">{mixedMode
          ? "Tell the story in your own words. Gather photos and short video clips when you’re ready."
          : "The classic photo film uses five scenes and five JPG or PNG photos."}</p>
        {storyAIAvailable && consent?.kind === 'story' && <div className="creator-ai-review" role="group" aria-label="Confirm story sharing">
          <p>{ai?.provider_preview_only ? "Request prepared locally. No generation has started." : "If you confirm, the reviewed narrative will be sent to the configured AI provider. This may incur charges."}</p>
          <div className="actions">
            {consent.reviewedSha && <details><summary>Request details</summary>
              <p>Revision {consent.revision} · {consent.model} · Request digest <code>{consent.reviewedSha}</code> · {consent.tokenEstimate} estimated input tokens · {consent.completionCap} completion cap.</p>
              <p>Exact request: {consent.attemptStatus?.replace(/_/g, " ")}. {consent.allowanceConsumed ? 'A Story allowance has already been used.' : ''} {consent.recoveryAuthorized ? 'One separate recovery is authorized.' : ''}</p>
            </details>}
            {ai?.provider_preview_only || consent.dispatchEnabled === false ? <p>Preview only. This request is not authorized to send.</p> :
              storyGeneration?.phase !== 'failed' && <button className="button primary" disabled={busy || mixedUploading || stale || consent.story !== story || consent.revision !== project.revision}
                onClick={() => void submit('generate-ai', { story: consent.story, ...(consent.reviewedSha ? { reviewed_sha256: consent.reviewedSha, confirmed: true } : {}) })}>Send story once</button>}
            <button className="button quiet" onClick={() => setConsent(undefined)}>Cancel</button>
          </div>
        </div>}
        {storyGeneration?.phase === 'failed' &&
          <p role="alert">{storyGeneration.message}</p>}
      </div>
      </section>
      <section hidden={stage !== 'shape'} className="studio-surface" aria-labelledby="studio-shape-title">
      <h2 id="studio-shape-title" tabIndex={-1}>Discover &amp; Shape</h2>
      {storyGeneration?.phase === 'complete' && <p role="status">{storyGeneration.message}</p>}
      {!project.plan && <div className="edit-panel studio-functional">
        <h3 className="studio-section-title">Every story starts somewhere.</h3>
        <p>{project.story ? 'Your story text is saved. Return to Begin & Gather to create a draft before reviewing it.'
          : 'Tell us a little about your memories before we shape them into a story.'}</p>
        <div className="actions"><button className="button quiet" type="button" onClick={() => showStage('begin')}>
          Return to Begin &amp; Gather
        </button></div>
      </div>}
      {project.plan && <div className="edit-panel studio-functional">
        <h3 className="studio-section-title">{mixedMode ? 'Your story' : 'Review your scenes'}</h3>
        {mixedMode && (selectedVoice !== 'none' && project.approval
          ? <div ref={setStoryScriptTarget} id="studio-narration-heading" tabIndex={-1} />
          : <div>{scenes.map(scene => <p key={scene.scene_id}>{scene.caption}</p>)}</div>)}
        {(mixedMode || project.intelligence_origin?.proposal.working_title) && <>
          {project.intelligence_origin?.proposal.working_title && <p><strong>Suggested title</strong> {project.intelligence_origin.proposal.working_title.text}</p>}
          <div className="actions"><label>Project title <input className="creator-project-title-input" value={projectTitle} maxLength={72} disabled={busy}
            onChange={event => setProjectTitle(event.target.value)} /></label>
            <button className="button quiet" disabled={busy || stale || !projectTitle.trim() || projectTitle.trim() === project.title}
              onClick={() => void saveTitle()}>Save project title</button></div>
        </>}
        {storyChanged && <p>Generate a new draft to apply changes to your story text.</p>}
        {activeScene && (() => {
          const editor = <div className="studio-scene-workspace">
          <nav className="studio-scene-overview" aria-label="Story scenes">
            <ol>{scenes.map((scene, index) => <li key={scene.scene_id}>
              <button type="button" aria-current={scene.scene_id === activeScene.scene_id ? 'step' : undefined}
                onClick={() => setSelectedSceneId(scene.scene_id)}>
                <strong>Scene {index + 1}</strong><span>{scene.caption || 'Empty caption'}</span>
              </button>
            </li>)}</ol>
          </nav>
          <article className="caption-review studio-scene-detail">
          <h3>Scene {activeIndex + 1} of {scenes.length}</h3>
          <label htmlFor={activeScene.scene_id}>Scene {activeIndex + 1} caption</label>
          <textarea id={activeScene.scene_id} rows={4} maxLength={160} value={activeScene.caption} disabled={busy || storyChanged || stale}
            onChange={(event) => setScenes(scenes.map((item) => item.scene_id === activeScene.scene_id
              ? { ...item, caption: event.target.value } : item))} />
          <div className="actions">
            <button type="button" className="button quiet" disabled={activeIndex === 0}
              onClick={() => setSelectedSceneId(scenes[activeIndex - 1].scene_id)}>Previous scene</button>
            <button type="button" className="button quiet" disabled={activeIndex === scenes.length - 1}
              onClick={() => setSelectedSceneId(scenes[activeIndex + 1].scene_id)}>Next scene</button>
            <button type="button" className="button quiet" aria-label={`Move scene ${activeIndex + 1} earlier`}
              disabled={busy || storyChanged || stale || activeIndex === 0} onClick={() => {
                setSelectedSceneId(activeScene.scene_id); move(activeIndex, -1);
              }}>↑ Earlier</button>
            <button type="button" className="button quiet" aria-label={`Move scene ${activeIndex + 1} later`}
              disabled={busy || storyChanged || stale || activeIndex === scenes.length - 1} onClick={() => {
                setSelectedSceneId(activeScene.scene_id); move(activeIndex, 1);
              }}>↓ Later</button>
          </div>
        </article></div>;
          return mixedMode ? <details><summary>{selectedVoice !== "none" && project.approval ? "Review story details" : "Edit story"}</summary>{editor}
            <button className="button quiet" disabled={busy || stale || storyChanged || !edits}
              onClick={() => void submit('revise', { scenes })}>Save scene changes</button></details> : editor;
        })()}
        <div className="actions">
          {!mixedMode && <button className="button quiet" disabled={busy || stale || storyChanged || !edits}
            onClick={() => void submit('revise', { scenes })}>Save scene changes</button>}
          {(!mixedMode || !project.approval) && <button id="studio-story-approval" className="button primary" disabled={busy || stale || storyChanged || edits || !!project.approval}
            onClick={() => void submit('approve', { confirmed: true })}>{!mixedMode && scenes.length === 5 ? 'Approve story and continue to photos' : 'Approve story'}</button>}
          {mixedMode && project.approval && <button type="button" className="button quiet"
            disabled={busy || stale || storyChanged || !!edits}
            onClick={() => { if (window.confirm('Withdraw story approval? Your story, media and past films will stay saved. Review the story again before creating a new film.')) void submit('approve', {confirmed:false}); }}>
            Withdraw story approval
          </button>}
        </div>
        <p>{storyChanged || edits ? 'Unsaved changes must be reviewed before approval.'
          : project.approval ? mixedMode ? 'Story approved and saved.' : 'Story approved and saved. Photo choices and approval are separate.'
          : 'Review the order and every caption before approving.'}</p>
      </div>}
      {!mixedMode && project.plan && (scenes.length !== 5 || project.approval) && <div className="edit-panel photo-panel">
        <h2 id="studio-media-title" tabIndex={-1}>Photos for your scenes</h2>
        {scenes.length !== 5 ? <>
          <p>Your draft has {scenes.length} {scenes.length === 1 ? 'scene' : 'scenes'}. You can review it now.
            To make a photo film, return to your story, write five short lines with one moment per line, and create a new draft.</p>
          <div className="actions"><button type="button" className="button quiet" onClick={() => showStage('begin')}>Back to your story</button></div>
        </> : <>
          <div className="studio-photo-drop" data-drag-over={dragOver}
            onDragOver={event => { event.preventDefault(); if (canChooseFiles) setDragOver(true); }}
            onDragLeave={event => { if (!event.currentTarget.contains(event.relatedTarget as Node)) setDragOver(false); }}
            onDrop={event => {
              event.preventDefault();
              setDragOver(false);
              if (canChooseFiles && event.dataTransfer.files.length) selectPhotos(Array.from(event.dataTransfer.files));
            }}>
            <h3>Gather your memories</h3>
            <p id="studio-photo-limits">Drop five distinct JPG or PNG photos here. Up to {fileSize(MAX_PHOTO_BYTES)} each.</p>
            <input className="studio-photo-input" key={fileInput} id="story-photos" type="file"
              aria-label="Choose five JPG or PNG photos" aria-describedby="studio-photo-limits"
              multiple accept=".jpg,.jpeg,.png" disabled={!canChooseFiles}
              onChange={event => {
                if (event.target.files?.length) selectPhotos(Array.from(event.target.files));
                event.target.value = '';
              }} />
            <label className="button quiet" htmlFor="story-photos">Browse photos</label>
          </div>
          {files.length > 0 && <p>{files.length} selected · {uploading ? 'Uploading and checking…' : 'Waiting to upload'}</p>}
          {files.length > 0 && <ol className="photo-selection">{files.map((file, index) => <li key={`${index}-${file.name}`}>
            <div className="studio-pending-image">{!fileIssues[index] && <LocalPhotoPreview file={file} />}</div>
            <span className="studio-pending-name" title={file.name}>{file.name}</span>
            {fileIssues[index] && <p>{fileIssues[index]}</p>}
            <div className="studio-pending-actions">
              <input id={`studio-replace-photo-${index}`} className="studio-photo-input" type="file"
                aria-label={`Replace photo ${index + 1}`} accept=".jpg,.jpeg,.png" disabled={busy}
              onChange={(event) => {
                const replacement = event.target.files?.[0];
                if (replacement) selectPhotos(files.map((item, position) => position === index ? replacement : item));
                event.target.value = '';
              }} />
              <label className="button quiet" htmlFor={`studio-replace-photo-${index}`}>Replace</label>
              <button type="button" className="button quiet" aria-label={`Remove photo ${index + 1}`}
                disabled={busy} onClick={() => selectPhotos(files.filter((_, position) => position !== index))}>Remove</button>
            </div>
          </li>)}</ol>}
          {files.length > 0 && files.length < 5 && <label>Add photos <input type="file" multiple
            accept=".jpg,.jpeg,.png" disabled={busy} onChange={(event) => {
              selectPhotos([...files, ...Array.from(event.target.files ?? [])]);
              event.target.value = '';
            }} /></label>}
          {selectionError && <p role="alert">{selectionError}</p>}
          {photoError && <p role="alert">{photoError} Your selected files are still here.</p>}
          <p>{assets.length} photos uploaded to this project.</p>
          {uploadMessage && <p role="status">{uploadMessage}</p>}
          <div className="actions">
            <button className="button primary" disabled={!canChooseFiles || files.length !== 5 || !!selectionError}
              onClick={() => {
                if (assets.length && !window.confirm('Replace all five uploaded photos? This clears your saved photo assignments and media approval.')) return;
                void submit('photos', async () => {
                  const photos = await Promise.all(files.map(encodePhoto));
                  const duplicate = photos.findIndex((photo, index) => photos.slice(0, index).some(previous => previous.data === photo.data));
                  if (duplicate >= 0) throw new Error(`Photo ${duplicate + 1} duplicates another selected file. Choose five different photos.`);
                  return { photos };
                });
              }}>{assets.length ? 'Replace photo set' : 'Upload photos'}</button>
            {files.length > 0 && <button className="button quiet" disabled={busy} onClick={() => {
              selectPhotos([]);
              setFileInput((index) => index + 1);
            }}>Clear photo selection</button>}
          </div>
          {assets.length > 0 && <>
            <h3 id="studio-uploaded-title" tabIndex={-1}>Your memories</h3>
            {targetIndex >= 0 && <p role="status">Choose a photo for scene {targetIndex + 1}.</p>}
            <div className="uploaded-photos studio-uploaded-photos" role="group" aria-label="Uploaded photos">
              {assets.map((asset) => <figure key={asset.asset_id}>
                <img width={96} height={96}
                  src={photoURL(asset.asset_id)} alt={asset.name} />
                <figcaption>{asset.name}</figcaption>
                <div className="studio-photo-status">
                  <small>{assigned.includes(asset.asset_id) ? 'Assigned' : 'Available'}</small>
                  {ai?.analysed_asset_ids?.includes(asset.asset_id) && <small>Analyzed</small>}
                </div>
                {photoTarget && targetIndex >= 0 && <button type="button" className="button quiet"
                  aria-pressed={assignments[photoTarget] === asset.asset_id} disabled={busy || !canBind}
                  onClick={() => choosePhoto(photoTarget, asset.asset_id)}>
                  Use {asset.name}
                </button>}
                <label className="studio-analyze-photo"><input type="checkbox" aria-label={`Analyze ${asset.name}`}
                  checked={chosenPhotos.includes(asset.asset_id)}
                  disabled={busy || stale || !ai?.vision_provider}
                  onChange={(event) => {
                    setConsent(undefined);
                    setChosenPhotos(event.target.checked ? [...chosenPhotos, asset.asset_id] : chosenPhotos.filter(id => id !== asset.asset_id));
                  }} /> Analyze</label>
                <button className="button quiet" disabled={busy || stale || ai?.revision !== project.revision}
                  onClick={() => {
                    setConsent(undefined);
                    const context = ai?.photo_context?.[asset.asset_id];
                    setEditingContext({ id: asset.asset_id, description: context?.description ?? '', city: context?.city ?? '' });
                  }}>Photo context</button>
                {ai?.photo_context?.[asset.asset_id]?.city && <small>You confirmed {ai.photo_context[asset.asset_id].city}</small>}
              </figure>)}
            </div>
            <div className="actions">
              <button className="button quiet" disabled={busy || stale || storyChanged || edits || !ai?.vision_provider ||
                ai.revision !== project.revision || !chosenPhotos.length}
                onClick={() => {
                  const revision=project.revision;
                  const ids=[...chosenPhotos];
                  if (!ai?.vision_provider?.startsWith('openai:')) {
                    setConsent({ kind: 'photos', revision, ids });
                    return;
                  }
                  void request<{request_sha256:string|null; derivatives:{asset_id:string;preview:string}[]}>(
                    `/${projectId}/prepare-photo-ai`, { revision, asset_ids:ids }).then(preview => {
                      if (!preview.request_sha256) { void runPhotoAction('recommend'); return; }
                      setConsent({kind:'photos',revision,ids,reviewedSha:preview.request_sha256,images:preview.derivatives});
                    }, failure => setAIMessage(failure.message));
                }}>Find the right visuals — AI</button>
              <button className="button quiet" disabled={busy || stale || storyChanged || edits || !hasCachedPhotos}
                onClick={() => void runPhotoAction('recommend')}>Refresh local suggestions</button>
            </div>
            {!ai?.vision_provider && <p>AI photo analysis is unavailable. You can choose photos manually.</p>}
            {ai?.vision_provider && !hasCachedPhotos && <p>No saved photo observations yet. You can choose photos manually.</p>}
            {hasCachedPhotos && <p>Review suggestions from saved observations. Refreshing keeps your photo choices.</p>}
            {aiMessage && <p role={aiFailure ? 'alert' : 'status'}>{aiMessage}</p>}
            {consent?.kind === 'photos' && <div className="creator-ai-review" role="group" aria-label="Confirm photo sharing">
              <p>Processed copies of {consent.ids.length} selected {consent.ids.length === 1 ? 'photo' : 'photos'} may be sent to the configured AI provider. This may incur API usage charges.</p>
              {!!consent.images?.length && <ul className="mixed-gallery">{consent.images.map(image =>
                <li key={image.asset_id}><img className="mixed-derivative" alt={assets.find(asset => asset.asset_id === image.asset_id)?.name ?? ''}
                  src={`data:image/png;base64,${image.preview}`} /></li>)}</ul>}
              <div className="actions">
                <button className="button primary" disabled={busy || stale || storyChanged || edits || consent.revision !== project.revision}
                  onClick={() => void runPhotoAction('analyse-photos', { asset_ids: consent.ids,
                    ...(consent.reviewedSha ? { reviewed_sha256:consent.reviewedSha,confirmed:true } : {}) })}>Send selected photos once</button>
                <button className="button quiet" onClick={() => setConsent(undefined)}>Cancel</button>
              </div>
            </div>}
            {editingContext && <div className="creator-ai-review">
              <h3>Context for {assets.find(asset => asset.asset_id === editingContext.id)?.name}</h3>
              <p>Optional and kept local. Enter a city only if you know where the photo was taken. Specific landmarks remain unverified.</p>
              <label>Photo description <input value={editingContext.description} maxLength={160} disabled={busy}
                onChange={event => setEditingContext({ ...editingContext, description: event.target.value })} /></label>
              <label>Confirmed city <input value={editingContext.city} maxLength={80} disabled={busy}
                onChange={event => setEditingContext({ ...editingContext, city: event.target.value })} /></label>
              <div className="actions">
                <button className="button quiet" disabled={busy || stale}
                  onClick={() => {
                    const { id, description, city } = editingContext;
                    const context = { ...(description.trim() ? { description: description.trim() } : {}),
                      ...(city.trim() ? { city: city.trim() } : {}) };
                    void runPhotoAction('photo-context', { asset_id: id, confirmed: true, context_generation: ai?.context_generation,
                      context: Object.keys(context).length ? context : null });
                  }}>Confirm photo context</button>
                <button className="button quiet" disabled={busy} onClick={() => setEditingContext(undefined)}>Cancel</button>
              </div>
            </div>}
            {conflicts.length > 0 && <p role="alert">A confirmed city conflicts with a saved assignment for {conflicts.map(id =>
              `scene ${scenes.findIndex(scene => scene.scene_id === id) + 1}`).join(', ')}. Replace the assignment or correct its context before creating a film.</p>}
            {!project.approval && <p>Approve the story before saving photo assignments.</p>}
            <h3>Give each moment a place</h3>
            <p role="status">{assignedCount} of {scenes.length} scenes assigned.</p>
            {bindingChanged && <p>Unsaved photo choices.{project.media_approval && ' Saving these changes requires a new media approval.'}</p>}
            <div className="photo-assignments studio-photo-assignments">{scenes.map((scene, index) => {
              const chosen = assets.find(asset => asset.asset_id === assignments[scene.scene_id]);
              const candidates = ranking?.scenes.find(item => item.scene_id === scene.scene_id)?.candidates.filter(
                candidate => candidate.location_status !== 'conflicting' && assets.some(asset => asset.asset_id === candidate.asset_id)) ?? [];
              const savedChoice = chosen && project.binding?.assignments[scene.scene_id] === chosen.asset_id;
              const choiceStatus = !chosen ? '' : savedChoice
                ? project.media_approval && !bindingChanged && !conflicts.length ? 'Approved assignment' : 'Saved assignment'
                : suggestionChoices[scene.scene_id] === chosen.asset_id ? 'Suggestion selected · Unsaved' : 'Manual choice · Unsaved';
              const renderCandidate = (candidate: Candidate) => {
                const asset = assets.find(photo => photo.asset_id === candidate.asset_id)!;
                const observations = [...new Set([...(candidate.verified_evidence?.matched ?? []),
                  ...(candidate.relationships ?? []).map(row => row.term)])];
                const framing = [...new Set((candidate.editorial_basis ?? []).map(row => row.term))];
                const selected = assignments[scene.scene_id] === asset.asset_id;
                return <li key={asset.asset_id} className="creator-ai-candidate">
                  <img src={photoURL(asset.asset_id)} alt={asset.name} width={96} height={72} />
                  <strong>{recommendationLabels[candidate.classification]}</strong>
                  <p>{recommendationLimits[candidate.classification]}</p>
                  {observations.length > 0 && <p>Matching observations · {observations.join(', ')}</p>}
                  {framing.length > 0 && <p>Editorial cues · {framing.join(', ')}</p>}
                  {candidate.location_status === 'unconfirmed' && <p>Location needs your confirmation.</p>}
                  <button className="button quiet" disabled={busy || !canBind || selected}
                    aria-label={selected ? undefined : `Use suggestion for ${asset.name}`}
                    onClick={() => choosePhoto(scene.scene_id, asset.asset_id, true)}>
                    {selected ? 'Selected for this scene' : 'Use suggestion'}
                  </button>
                </li>;
              };
              return <article className="creator-assignment" key={scene.scene_id}>
              <div className="studio-assigned-photo">{chosen
                ? <img src={photoURL(chosen.asset_id)} alt={chosen.name} width={72} height={72} />
                : <span>Unassigned</span>}</div>
              <label><span><strong>Photo for scene {index + 1}</strong>
                <small>{project.plan?.scenes.find(saved => saved.scene_id === scene.scene_id)?.caption}</small>
                {choiceStatus && <small className="studio-choice-status">{choiceStatus}</small>}</span>
              <select aria-label={`Photo for scene ${index + 1}`} disabled={busy || !canBind}
                value={assignments[scene.scene_id] ?? ''}
                onChange={(event) => choosePhoto(scene.scene_id, event.target.value)}>
                <option value="">Choose a photo</option>
                {assets.map((asset, photoIndex) => <option key={asset.asset_id} value={asset.asset_id}>
                  {photoIndex + 1}. {asset.name}
                </option>)}
              </select></label>
              <button type="button" className="button quiet" disabled={busy || !canBind}
                onClick={() => {
                  setPhotoTarget(scene.scene_id);
                  document.getElementById('studio-uploaded-title')?.focus();
                }}>{chosen ? 'Change photo' : 'Choose from gallery'}</button>
              {ranking && <details>
                <summary>Suggested photos for scene {index + 1}</summary>
                {!candidates.length && <p>No suitable suggestion from saved evidence. Choose a photo manually.</p>}
                {candidates.length > 0 && <ul className="studio-suggestion-grid">
                  {candidates.slice(0, 3).map(renderCandidate)}
                </ul>}
                {candidates.length > 3 && <details className="studio-more-suggestions">
                  <summary>View more suggestions ({candidates.length - 3})</summary>
                  <ul className="studio-suggestion-grid">{candidates.slice(3).map(renderCandidate)}</ul>
                </details>}
              </details>}
            </article>;})}</div>
            {ranking && <p>{ranking.assets_without_any_recommendation.length} photos have no suggestion. You can still use them manually.</p>}
            <div className="actions">
              <button className="button quiet" disabled={busy || !canBind || !complete || !bindingChanged}
                onClick={() => void submit('bind', { assignments })}>Save photo assignments</button>
              <button className="button primary" disabled={busy || !canBind || !complete || !project.binding || bindingChanged || !!project.media_approval || !!conflicts.length}
                onClick={() => void submit('approve-media', { confirmed: true })}>Approve story and photos</button>
            </div>
            <p>{renderReady ? 'Story and photos approved and saved.'
              : 'Review the captions, scene order and photo assignments before approving.'}</p>
          </>}
        </>}
      </div>}
      {ai?.pacing_enabled && project.media_approval && <PacingReview key={project.revision}
        projectId={projectId} revision={project.revision} canRender={renderReady && !busy}
        renderTarget={timingTarget} onDirtyChange={setTimingDirty} />}
      {mixedMode && stage === 'shape' && project.plan && <>
        <section className="edit-panel studio-functional" aria-label="Voiceover">
          <h3 className="studio-section-title">Voiceover</h3>
          <fieldset className="voice-choices"><legend>Choose a voiceover</legend>
            {([['ai', 'AI Voice', ai?.speech_candidate_available ? 'Review your saved AI voiceover' : ai?.speech_recording_available ? 'Listen to your existing AI recording' : ai?.speech_enabled ? 'Generate a voiceover from your approved script' : ai?.voice_previews_available ? 'Listen to voice samples. Generation is unavailable.' : 'AI generation is disabled in this session'], ['mine', 'My Voice', 'Add your own recording'], ['none', 'No Voice', 'Continue without narration']] as const).map(([value, label, description]) =>
              <label key={value} className="voice-choice"><input type="radio" name="mixed-voice" disabled={busy || stale || reviewingMixed} checked={selectedVoice === value}
                onChange={() => { if (narrationDirty && !window.confirm('Switch voiceover and discard unsaved narration changes?')) return; setVoiceMode(value); setMixedApproval(null); setMixedReview(undefined); setMixedError(''); }} /><strong>{label}</strong><span>{description}</span></label>)}
          </fieldset>
          {!project.approval && <p>Approve your story before generating a personalized voiceover. You can choose a voice and listen to available samples now. <button type="button" className="button quiet" onClick={() => document.getElementById("studio-story-approval")?.scrollIntoView({block:"center"})}>Go to Story approval</button></p>}
          {((selectedVoice === 'ai') || (selectedVoice === 'mine' && project.approval)) && <NarrationReview key={selectedVoice} projectId={projectId}
            revision={project.revision} request={request} mixed storyTarget={storyScriptTarget} speechEnabled={!!project.approval && !!ai?.speech_enabled} storyApproved={!!project.approval} voiceChoice={selectedVoice === 'ai' ? 'ai' : 'mine'} onSaved={refreshMixedReview}
            onReviewFilm={() => {
              const target=document.getElementById('film-settings-title');
              target?.scrollIntoView({block:'start'}); target?.focus({preventScroll:true});
              void reviewMixed(true);
            }} onDirtyChange={setNarrationDirty} />}
        </section>
        <CreativeSettings projectId={projectId} revision={project.revision} onSaved={refreshMixedReview}
          excerptStart={editing.excerpt_start} excerptDisabled={reviewingMixed || stale}
          filmSeconds={!stale && !storyChanged && !edits && project.approval && collection?.revision === project.revision
            && (collection.selected_asset_ids ?? collection.assets)?.length
            ? ((mixedReview?.frames ?? checkedFrames ?? (mixedApproval ? collection?.duration_frames : undefined)) || 0)/30 || undefined
            : undefined}
          durationStatus={stale
            ? 'Reload the project to check the current approval and film length.'
            : storyChanged || edits ? 'Save and review your changes before choosing an excerpt.'
            : !project.approval ? 'Approve the current story in Discover & Shape to choose an excerpt.'
            : !collection || collection.revision !== project.revision ? 'Loading the selected media…'
            : !(collection?.selected_asset_ids ?? collection?.assets)?.length ? 'Select a photo or video to estimate the excerpt length.'
            : estimating ? 'Estimating your film length…'
            : estimateError ? 'The excerpt will be available after you resolve the issue below.'
            : 'The excerpt will be available when your film length has been estimated.'}
          onExcerpt={(start, soundtrackChanged) => {
            if (!soundtrackChanged && start === editing.excerpt_start) return;
            setEditingChoice({...editing, excerpt_start: start, ...(soundtrackChanged && {music_volume:undefined}), base_job: undefined, shot_index: undefined, shot_asset: undefined, shot_start: undefined});
            setMixedReview(undefined);
            setMixedError('');
          }}
          review={settings => <section className="edit-panel studio-functional film-settings-summary" aria-labelledby="film-settings-title">
          <h3 className="studio-section-title" id="film-settings-title" tabIndex={-1}>Review your film settings</h3>
          <dl>
            <div><dt>Format</dt><dd>9:16 portrait{collection?.duration_frames && mixedApproval ? ` · ${(collection.duration_frames / 30).toFixed(1)} seconds` : ''}</dd></div>
            <div><dt>Voiceover</dt><dd>{{ ai: 'AI Voice', mine: 'My Voice', none: 'No Voice' }[selectedVoice]}</dd></div>
            <div><dt>Soundtrack</dt><dd>{settings.track}</dd></div>
            <div><dt>Reference</dt><dd>{settings.reference}</dd></div>
            <div><dt>Editing rhythm</dt><dd>{settings.rhythm}</dd></div>
          </dl>
          <details className="film-advanced"><summary>Advanced settings</summary>
          <label>Film duration <select value={durationLimit} disabled={reviewingMixed || stale}
            onChange={event => { setDurationChoice(event.target.value as DurationLimit); setMixedApproval(null); setMixedReview(undefined); setMixedError(''); }}>
            <option value="auto">Automatic (recommended)</option>
            <option value="15">Up to 15 seconds</option>
            <option value="30">Up to 30 seconds</option>
            <option value="60">Up to 60 seconds</option>
          </select></label>
          <label className="studio-check studio-switch"><input type="checkbox" role="switch" checked={transitionChoice ?? collection?.transitions ?? true} disabled={reviewingMixed || stale}
            onChange={event => { setTransitionChoice(event.target.checked); setMixedApproval(null); setMixedReview(undefined); setMixedError(''); }} />
            Add smooth transitions</label>
          </details>
          <p>A duration limit leaves room for your story to end earlier. Source-video audio stays muted.</p>
          {!project.approval && <p>Approve your story before continuing.</p>}
          {estimating && <p role="status">Estimating your film length…</p>}
          {estimateError && !mixedError && <p role="alert">{estimateError}</p>}
          {mixedReview && <p role="status">Estimated film length: {(mixedReview.frames / 30).toFixed(1)} seconds
            {mixedReview.cue_count > 0 && ` · ${mixedReview.cue_count} caption cues checked for portrait playback`}
            {(transitionChoice ?? collection?.transitions) && (mixedReview.transitions?.length
              ? ` · ${mixedReview.transitions.length} picture transitions`
              : ' · Straight cuts fit these shots best')}.</p>}
          {reviewingMixed && <p role="status">{mixedReview || mixedApproval ? "Preparing your film…" : "Checking film settings…"}</p>}
          {(mixedReview || mixedApproval) && !ai?.local_render_enabled && <p>Local film creation is unavailable in this session.</p>}
          {mixedError && <div ref={filmFeedback} tabIndex={-1}>
            <p role="alert">{mixedError}</p>
            {voiceReviewNeeded && <button type="button" className="button quiet" onClick={() => {
              const target=document.getElementById('listen-to-voiceover') ?? document.getElementById('studio-narration-heading');
              target?.scrollIntoView({block:'center'}); target?.focus({preventScroll:true});
            }}>Back to voiceover</button>}
          </div>}
          <button type="button" className="button primary"
            disabled={settings.referenceProcessing || reviewingMixed || !(collection?.selected_asset_ids?.length ?? collection?.assets.length) || !ai?.local_render_enabled}
            onClick={() => void reviewMixed()}>Create your film</button>
        </section>} />
      </>}
      </section>
      <section hidden={stage !== 'keep'} className="studio-surface" aria-labelledby="studio-keep-title">
      <header className="keep-intro">
        <h2 id="studio-keep-title" tabIndex={-1}>A story worth keeping.</h2>
        <p>Your memories, brought together in a film that’s yours to keep.</p>
      </header>
      {mixedMode && <>
        {mixedApproval && !storyChanged && !edits ? <FilmRender key={`${mixedApproval}-${filmRefresh}`}
          projectId={projectId} revision={project.revision} approved composition={mixedApproval}
          initialRenderStatus={submittedFilm?.approval === mixedApproval ? submittedFilm.status : undefined}
          summary={`${collection?.duration_frames ? (collection.duration_frames / 30).toFixed(1) + ' seconds · ' : ''}Portrait film · photos and videos`} onPlaybackChange={setFilmPlaying}
          hidePlayer={!!historyJob} onCompleted={refreshFilmHistory}
          onEdit={() => showStage('shape')} onEditShot={job => showVersion(job, true)} /> : <div className="edit-panel">
          <p>{stale ? 'Reload the project to see its current approvals.' : !project.plan
            ? project.story ? 'Your text is saved. Create a story draft in Begin & Gather first.' : 'Write your story and create a draft in Begin & Gather.'
            : !project.approval ? 'Approve the current story in Discover & Shape.' : !collection?.assets.length
            ? 'Add photos or videos in Begin & Gather.' : 'Review and approve the film settings in Discover & Shape.'}</p>
          <button type="button" className="button quiet" onClick={() => showStage(project.plan && (collection?.assets.length || !project.approval) ? 'shape' : 'begin')}>
            {project.plan && (collection?.assets.length || !project.approval) ? 'Return to Discover & Shape' : 'Return to Begin & Gather'}</button>
        </div>}
        {historyJob && <section className="edit-panel keep-film" aria-labelledby="history-player-heading">
          <h3 id="history-player-heading" tabIndex={-1} ref={historyPlayer}>
            {(() => {
              const version = collection?.film_history?.find(film => film.job_id === historyJob)?.version;
              return version ? `Version ${version}` : 'Your film';
            })()}
          </h3>
          <FilmPlayback src={`/api/story-projects/${projectId}/mixed/history/${historyJob}`}
            onPlaybackChange={setFilmPlaying} onError={() => setHistoryError(true)} onEdit={() => setRefiningJob(historyJob)} />
          {historyError && <p role="alert">This film is unavailable.</p>}
        </section>}
        {refiningJob && collection && <FilmRefinement key={refiningJob} job={refiningJob} project={projectId} collection={collection}
          request={request} busy={reviewingMixed} error={mixedError} onClose={() => setRefiningJob(undefined)}
          onUpdate={replacement => void reviewMixed(false, replacement)} />}
        {refiningJob && project.approval && collection?.film_history?.find(film => film.job_id === refiningJob)?.can_edit_timing &&
          <details className="edit-panel"><summary>Edit caption timing</summary>
            <NarrationReview key={refiningJob} projectId={projectId} revision={project.revision} request={request} mixed timingOnly
              renderedAlignment={collection.film_history?.find(film => film.job_id === refiningJob)?.rendered_alignment}
              onDirtyChange={setNarrationDirty} onSaved={refreshMixedReview}
              onReviewFilm={() => void reviewMixed(false, {base_job:refiningJob, caption_update:true})} />
          </details>}
        <FilmHistory projectId={projectId} versions={collection?.film_history ?? []}
          displayed={historyJob ?? (mixedApproval ? collection?.current_film ?? undefined : undefined)}
          onPlay={job => showVersion(job)} onEdit={job => showVersion(job,true)}
          onDelete={deleteVersion} busy={reviewingMixed} />
      </>}
      {stage === 'keep' && !mixedMode && renderReady && ai?.narration_enabled &&
        <NarrationReview projectId={projectId} revision={project.revision} request={request} onDirtyChange={setNarrationDirty} />}
      {!renderReady && !mixedMode && <div className="edit-panel keep-film">
        <h3>A little more review</h3>
        <p>{stale ? 'Reload the project to review the current approvals.'
          : !project.plan ? 'Create a story draft before making your film.'
          : !project.approval || storyChanged || edits ? 'Save and approve your current story before creating a film.'
          : conflicts.length ? 'Resolve conflicting photo choices before creating a film.'
          : 'Save and approve your photo assignments before creating a film.'}</p>
        {!stale && <button className="button quiet" onClick={() => showStage(!project.plan || storyChanged ? 'begin' : 'shape')}>
          {!project.plan || storyChanged ? 'Back to Begin & Gather' : 'Back to Discover & Shape'}
        </button>}
      </div>}
      {renderReady && <FilmRender key={`${project.revision}-${renderReady}`}
        projectId={projectId} revision={project.revision} approved={renderReady}
        summary={`Story and photos approved · ${new Set(assigned).size} of ${assets.length} uploaded photos used`}
        onPlaybackChange={setFilmPlaying} />}
      {stage === 'keep' && ai?.reference_enabled && !mixedMode &&
        <CreativeSettings key={`${projectId}-${project.revision}`} projectId={projectId} revision={project.revision} />}
      <div ref={setTimingTarget} />
      </section>
    </>}
    </section>
  </div>;
}
