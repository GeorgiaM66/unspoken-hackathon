import { approximateLimit, fileSize, mediaDuration } from './mediaFormat';
import { useEffect, useRef, useState } from 'react';

type Metadata = { duration_seconds: number; width: number; height: number; aspect_ratio: string; fps: [number, number] };
type Report = { status: 'ready' | 'insufficient_evidence'; metadata: Metadata; boundaries_frames: number[];
  shot_seconds: number[]; average_seconds: number; median_seconds: number; description: string;
  typography?: { status: string; concentration?: string; variation_cadence_seconds?: number };
  phase_counts: number[]; detector: { identity: string; ffmpeg: string }; suppressed_flash_count: number }
  | { status: 'failed'; error: string };
type ReferenceState = { revision: number; state_sha256: string; story_sha256: string | null;
  asset: { name: string; bytes: number; metadata: Metadata } | null;
  analysis: { sha256: string; report: Report } | null; selection: { sha256: string } | null;
  audio?: { status: 'estimated' | 'insufficient_evidence' | 'no_audio'; bpm?: number;
    beat_alignment?: { matches: number; eligible_cuts: number } | null } };

const MAX_REFERENCE_BYTES = 200 * 1048576;


export type ReferenceCapability = 'none' | 'rhythm' | 'title' | 'both';

export function ReferenceReview({ projectId, revision, request, onRhythmChange, onSaved, onReferenceName, onProcessingChange }: {
  projectId: string; revision: number;
  request: <T>(path: string, body?: object, uploadHeaders?: Record<string, string>) => Promise<T>;
  onRhythmChange?: (active: ReferenceCapability) => void;
  onSaved?: () => void;
  onProcessingChange?: (processing: boolean) => void;
  onReferenceName?: (name: string | null | undefined) => void;
}) {
  const route = `/${projectId}/reference`;
  const [state, setState] = useState<ReferenceState>();
  const [file, setFile] = useState<File>();
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const pending = useRef(false);
  const picker = useRef<HTMLInputElement>(null);
  const [localPreview,setLocalPreview] = useState<string>();
  const [localDuration,setLocalDuration] = useState<number>();
  useEffect(() => {
    setLocalDuration(undefined);
    if (!file || !URL.createObjectURL) { setLocalPreview(undefined); return; }
    const url=URL.createObjectURL(file);
    setLocalPreview(url);
    return () => URL.revokeObjectURL(url);
  },[file]);

  useEffect(() => {
    let current = true;
    request<ReferenceState>(route).then(result => {
      if (!current) return;
      if (result.revision === revision) setState(result);
      else setError('This project changed. Reload before reviewing the reference.');
    }).catch(failure => { if (current) setError(failure.message); });
    return () => { current = false; };
  }, [route, revision, request]);

  async function act(action: string, fields: object = {}) {
    if (!state || pending.current) return;
    pending.current = true;
    onProcessingChange?.(true);
    setBusy(action);
    setError('');
    try {
      const updated = await request<ReferenceState>(`${route}/${action}`, {
        revision, state_sha256: state.state_sha256, ...fields,
      });
      setState(updated);
      onSaved?.();
      if (action === 'remove') setFile(undefined);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'The reference could not be saved.');
    } finally {
      pending.current = false;
      onProcessingChange?.(false);
      setBusy('');
    }
  }

  async function upload() {
    if (!state || !file || pending.current) return;
    pending.current = true;
    onProcessingChange?.(true);
    setBusy('upload');
    setError('');
    let saved = false;
    try {
      const result = await request<ReferenceState>(`${route}/upload`, file, {
        'X-Reference-Name': encodeURIComponent(file.name),
        'X-Project-Revision': String(revision), 'X-Reference-State': state.state_sha256,
      });
      setState(result);
      setFile(undefined);
      saved = true;
      setBusy('analyze');
      const analyzed = await request<ReferenceState>(`${route}/analyze`, {
        revision: result.revision, state_sha256: result.state_sha256,
      });
      setState(analyzed);
    } catch (failure) {
      const message = failure instanceof Error ? failure.message : 'The service could not complete the request.';
      setError(saved ? `The reference was saved. Retry analysis without uploading it again. ${message}` : message);
    } finally {
      if (saved) onSaved?.();
      pending.current = false;
      onProcessingChange?.(false);
      setBusy('');
    }
  }

  const asset = state?.asset;
  useEffect(() => { onReferenceName?.(state ? asset?.name ?? null : undefined); }, [asset?.name, state, onReferenceName]);
  const analysis = state?.analysis;
  const report = analysis?.report;
  const disabled = !!busy;
  const rhythm = report?.status === 'ready';
  const titleCadence = report?.status !== 'failed' && report?.typography?.status === 'ready' && report.typography.concentration === 'opening';
  const active = !state?.selection ? 'none' : rhythm && titleCadence ? 'both' : rhythm ? 'rhythm' : titleCadence ? 'title' : 'none';
  useEffect(() => { onRhythmChange?.(active); }, [active, onRhythmChange]);
  const capability = rhythm && titleCadence ? 'Editing rhythm and title cadence' : rhythm ? 'Editing rhythm' : titleCadence ? 'Title cadence' : 'Insufficient evidence';
  return <section className="edit-panel reference-review" aria-labelledby="studio-reference-title" aria-busy={disabled}>
    <header className="reference-heading">
      <span className="reference-header-icon"><svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="m4 11 16-3-1-4a2 2 0 0 0-2-1L5 5a2 2 0 0 0-2 2l1 4ZM4 11h16v7a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2ZM8 5l3 4m3-5 3 4"/></svg></span>
      <div><h4 className="studio-section-title" id="studio-reference-title">Reference video</h4>
      <p>Inspire the editing rhythm of your film.</p></div>
      <span className="reference-optional">Optional</span>
    </header>
    {!state && !error && <p role="status">Loading reference…</p>}
    {error && <p role="alert">{error}</p>}
    {state && <>
      {asset && <div className="reference-card">
        <p className="reference-filename"><strong>{asset.name}</strong></p>
        <p>{mediaDuration(asset.metadata.duration_seconds)} · {fileSize(asset.bytes)}</p>
      </div>}
      <div className={!asset && !file ? 'reference-card reference-upload' : 'reference-intake'}>
        <input ref={picker} hidden type="file" accept=".mp4,.mov,video/mp4,video/quicktime"
          onChange={event => {
            const selected = event.currentTarget.files?.[0];
            if (!selected) return;
            setFile(undefined);
            setError('');
            if (!/\.(mp4|mov)$/i.test(selected.name) || !selected.size) setError('Choose a nonempty MP4 or MOV video.');
            else if (selected.size > MAX_REFERENCE_BYTES) {
              setError(`This video is ${fileSize(selected.size)}. The limit is ${fileSize(MAX_REFERENCE_BYTES)}. Choose a smaller file.`);
            } else setFile(selected);
            event.currentTarget.value = '';
          }} />
        {!asset && !file && <>
          <svg className="reference-upload-icon" viewBox="0 0 24 24" width="28" height="28" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M20 16.6a4.5 4.5 0 0 0-2-8.6h-1.3A7.5 7.5 0 1 0 4 16.3M12 22V12m-4 4 4-4 4 4"/></svg>
          <div><h4>Add a video you love</h4><p>MP4 or MOV · Up to 90 seconds</p></div>
        </>}
        {file && <div className="reference-card reference-selected">
          {localPreview && <video muted playsInline preload="metadata" aria-label="Selected video preview" src={localPreview}
            onLoadedMetadata={event => {
              const video=event.currentTarget;
              if (Number.isFinite(video.duration) && video.duration>0) {
                setLocalDuration(video.duration);
                video.currentTime=Math.min(.1,video.duration/2);
              }
            }} />}
          <p className="reference-filename" aria-live="polite"><strong>{file.name}</strong> · {busy === 'upload' ? 'Uploading' : 'Selected, not uploaded yet'} · {localDuration ? `${mediaDuration(localDuration)} · ` : ''}{fileSize(file.size)}</p>
        </div>}
        <div className="actions">
          <button type="button" className={asset || file ? 'button quiet' : 'button primary'} disabled={disabled} onClick={() => picker.current?.click()}>
            {file ? 'Change file' : asset ? 'Replace' : 'Choose a video'}
          </button>
          {file && <>
            <button type="button" className="button quiet" disabled={disabled}
              onClick={() => { setFile(undefined); setError(''); }}>Remove selected file</button>
            <button type="button" className="button primary" disabled={disabled}
              onClick={() => void upload()}>{asset ? 'Replace & analyze reference' : 'Upload & analyze reference'}</button>
          </>}
        </div>
      </div>
      <p className="reference-inspiration"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M9 3l1.9 5.1L16 10l-5.1 1.9L9 17l-1.9-5.1L2 10l5.1-1.9ZM18 2v5m-2.5-2.5h5M19 14v6m-3-3h6"/></svg><span>We'll take inspiration from its pacing, not its footage or audio.</span></p>
      <details className="reference-requirements"><summary>Video requirements &amp; privacy</summary>
        <p>MP4 or MOV, H.264 or HEVC, up to {approximateLimit(MAX_REFERENCE_BYTES)}, 90 seconds, 4K and 60 fps. Supported variable-frame-rate clips are accepted.</p>
        <p>Unspoken processes the upload on the Creator service without sending it to an AI provider. It prepares a smaller video-only analysis copy. Replacing or removing a reference clears its current effect. Historical files stay in project storage.</p>
      </details>
      {asset && !file && <div className="actions">
        <button type="button" className="button quiet" disabled={disabled} onClick={() => void act('remove')}>Remove</button>
        {(!report || report.status === 'failed') && <button type="button" className="button quiet" disabled={disabled}
          onClick={() => void act('analyze')}>{report?.status === 'failed' || error ? 'Retry analysis' : 'Analyze reference'}</button>}
      </div>}
      {busy && <p role="status">{busy === 'analyze' ? 'Preparing the video and estimating its cuts…'
        : busy === 'upload' ? 'Uploading the reference video…' : 'Saving reference choices…'}</p>}
      {report?.status === 'failed' && <p role="alert">{report.error}</p>}
      {report && report.status !== 'failed' && <div className="reference-card">
        <h4>What we noticed</h4>
        <div className="reference-metrics">
          <div><h5>Editing rhythm</h5><p>{rhythm ? report.description : 'Insufficient evidence'}</p></div>
          <div><h5>Typical shot duration</h5><p>{rhythm ? `${report.median_seconds.toFixed(2)} s` : 'Unavailable'}</p></div>
        </div>
        <dl className="reference-facts">
          <div><dt>Duration</dt><dd>{report.metadata.duration_seconds.toFixed(1)} s</dd></div>
          <div><dt>Detected shots</dt><dd>{report.shot_seconds.length}</dd></div>
        </dl>
        <div className="reference-timeline" role="img" aria-label={`Estimated reference shot lengths, shown proportionally. ${report.shot_seconds.length} detected shots. Individual durations are listed in Analysis details.`}>
          {report.shot_seconds.map((seconds, index) => <span key={index} title={`Shot ${index + 1}: ${seconds.toFixed(2)} seconds`}
            style={{ flexBasis: `${seconds / report.metadata.duration_seconds * 100}%` }} />)}
        </div>
        {report.status === 'ready'
          ? <p>These are estimated cuts. The rhythm guides pacing within the needs of your story and selected media.</p>
          : <p>There isn’t enough evidence to select a rhythm. You can continue without one.</p>}
        {report.typography?.status === 'ready' && report.typography.concentration === 'opening' &&
          <p>Opening title variation detected about every {report.typography.variation_cadence_seconds?.toFixed(2)} seconds.
            Applying the reference uses your own project title.</p>}
        <details><summary>Analysis details</summary>
          <p>{report.metadata.width} × {report.metadata.height} · {report.metadata.aspect_ratio} · Median shot {report.median_seconds.toFixed(2)} s</p>
          <p>Estimated cuts, in seconds: {report.boundaries_frames.slice(1, -1)
            .map(frame => (frame * report.metadata.fps[1] / report.metadata.fps[0]).toFixed(3)).join(', ') || 'None'}</p>
          <p>Shot lengths, in seconds: {report.shot_seconds.map(seconds => seconds.toFixed(3)).join(', ')}</p>
          <p>Detected boundaries are estimates. Movement or lighting changes may be missed or mistaken for a cut.</p>
          <p>{report.detector.identity} · {report.detector.ffmpeg}</p>
          {!state.audio && <button type="button" className="button quiet" disabled={disabled || !!file}
            onClick={() => void act('analyze-audio')}>Check reference audio rhythm</button>}
          {state.audio && <p>{state.audio.status === 'no_audio' ? 'This reference is silent.'
            : state.audio.status === 'insufficient_evidence' ? 'The audio has no reliable beat grid.'
            : `Estimated ${Math.round(state.audio.bpm!)} BPM.${state.audio.beat_alignment
              ? ` ${state.audio.beat_alignment.matches} of ${state.audio.beat_alignment.eligible_cuts} detected cuts were near an estimated beat.` : ''}`}
            {' '}Reference audio is used only for analysis.</p>}
        </details>
        {state.selection ? <>
          <p role="status" className="reference-applied"><svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="m5 12 4 4L19 6"/></svg><strong>{rhythm ? 'Reference rhythm applied' : `${capability} selected`}</strong></p>
          <button type="button" className="button quiet" disabled={disabled} onClick={() => void act('clear')}>{rhythm && !titleCadence ? 'Continue without this rhythm' : 'Disable reference style'}</button>
        </> : (report.status === 'ready' || (report.typography?.status === 'ready' && report.typography.concentration === 'opening')) && <>
          <button type="button" className="button primary" disabled={disabled || !state.story_sha256}
            onClick={() => void act('select', { confirmed: true, analysis_sha256: analysis?.sha256 })}>{report.typography?.status === 'ready' && report.typography.concentration === 'opening' ? 'Use reviewed reference style' : 'Use this rhythm'}</button>
          {!state.story_sha256 && <p>Approve your story before selecting this rhythm.</p>}
        </>}
        <p>Your story, photos, and narration remain your own. The reference supplies optional pacing and supported title cadence.</p>
      </div>}
    </>}
  </section>;
}
