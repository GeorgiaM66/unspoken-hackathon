import { SoundtrackExcerpt } from './SoundtrackExcerpt';
import { approximateLimit, fileSize, mediaDuration } from './mediaFormat';
import { useEffect, useRef, useState } from 'react';

type Choice = {
  source?: 'library' | 'upload'; name: string; content_sha256: string; authorized: boolean; sync: boolean;
  analysis: { duration_seconds: number; status: string; bpm: number | null };
};
type LibraryTrack = { name: string; artist: string; style: string; content_sha256: string; duration_seconds: number; bpm: number | null };
type MusicState = { revision: number; state_sha256: string; choice: Choice | null; library: LibraryTrack[] };
type Request = <T>(path: string, body?: object, headers?: Record<string, string>) => Promise<T>;

export function MusicReview({ projectId, revision, request, onMusicChange, onTrackChange, onSaved, excerptStart, filmSeconds, durationStatus, onExcerpt, excerptDisabled, referenceProcessing = false }: {
  projectId: string; revision: number; request: Request;
  onMusicChange?: (choice: 'none' | 'music' | 'sync') => void;
  onTrackChange?: (track: Choice | null | undefined) => void;
  onSaved?: () => void;
  referenceProcessing?: boolean; excerptDisabled?: boolean; excerptStart?: number; filmSeconds?: number; durationStatus?: string; onExcerpt?: (start?: number, soundtrackChanged?: boolean) => void;
}) {
  const path = `/${projectId}/music`;
  const [state, setState] = useState<MusicState>();
  const [mode, setMode] = useState<'library' | 'upload'>('library');
  const [file, setFile] = useState<File>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef(false);
  const writesBlocked = busy || referenceProcessing;
  const wasReferenceProcessing = useRef(false);
  useEffect(() => {
    if (wasReferenceProcessing.current && !referenceProcessing) {
      setError(current => current === 'Your workspace is already processing a request.' ? '' : current);
    }
    wasReferenceProcessing.current = referenceProcessing;
  }, [referenceProcessing]);
  const player = useRef<HTMLAudioElement | null>(null);
  function play(audio: HTMLAudioElement) {
    if (player.current !== audio) player.current?.pause();
    player.current = audio;
  }
  const choice = state?.choice;
  const preferenceKey = choice ? `unspoken:excerpt:${projectId}:${choice.content_sha256}` : '';
  const restored = useRef('');
  useEffect(() => {
    if (!preferenceKey || restored.current === preferenceKey) return;
    restored.current = preferenceKey;
    try {
      const saved = localStorage.getItem(preferenceKey);
      if (saved === 'auto') onExcerpt?.(undefined);
      else if (saved !== null && /^\d+$/.test(saved)) onExcerpt?.(Number(saved));
    } catch { /* Private browsing may disable local storage. */ }
  }, [preferenceKey, onExcerpt]);
  function chooseExcerpt(start?: number) {
    try { if (preferenceKey) localStorage.setItem(preferenceKey, start === undefined ? 'auto' : String(start)); }
    catch { /* The current selection remains available in this session. */ }
    onExcerpt?.(start);
  }
  useEffect(() => {
    onTrackChange?.(state ? choice ?? null : undefined);
  }, [choice, state, onTrackChange]);
  useEffect(() => {
    onMusicChange?.(choice?.authorized ? (choice.sync ? 'sync' : 'music') : 'none');
  }, [choice, onMusicChange]);

  useEffect(() => {
    let active = true;
    request<MusicState>(path).then(value => {
      if (active && value.revision === revision) { setState(value); setMode(value.choice?.source === 'upload' ? 'upload' : 'library'); }
      else if (active) setError('This project changed. Reopen it before editing music.');
    }).catch(error => { if (active) setError(error.message); });
    return () => { active = false; };
  }, [path, request, revision]);

  async function change(action: 'upload' | 'select' | 'remove' | 'library', fields = {}) {
    if (!state || pending.current || referenceProcessing || (action === 'upload' && !file)) return;
    pending.current = true;
    setBusy(true);
    setError('');
    try {
      const result = await request<MusicState>(`${path}/${action}`,
        action === 'upload' ? file : { revision, state_sha256: state.state_sha256, ...fields },
        action === 'upload' && file ? { 'X-Reference-Name': encodeURIComponent(file.name),
          'X-Project-Revision': String(revision), 'X-Reference-State': state.state_sha256 } : undefined);
      if (result.choice?.content_sha256 !== choice?.content_sha256) onExcerpt?.(undefined,true);
      if (action !== 'select') {
        player.current?.pause();
        setFile(undefined);
      }
      setState(result);
      onSaved?.();
    } catch (error) {
      let message = error instanceof Error ? error.message : 'The music change could not be confirmed.';
      try {
        const confirmed = await request<MusicState>(path);
        if (confirmed.revision === revision && confirmed.state_sha256 !== state.state_sha256) {
          if (confirmed.choice?.content_sha256 !== choice?.content_sha256) onExcerpt?.(undefined,true);
          setState(confirmed);
          onSaved?.();
          message = 'The request was interrupted. The last settings confirmed by the service are shown below.';
        }
      } catch { /* Keep the last confirmed choice. A retry is still revision-checked. */ }
      setError(message);
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  const selectedPlayback = choice && `/api/story-projects${path}/${choice.source === 'library' ? 'library' : 'preview'}/${choice.content_sha256}`;
  const usableBeat = choice?.analysis.status === 'estimated';
  const choiceInView = mode === 'library' && state?.library.some(track => track.content_sha256 === choice?.content_sha256);
  return <section className="edit-panel reference-review music-review" aria-labelledby="studio-music-title" aria-busy={busy}>
    <header className="reference-heading">
      <span className="reference-header-icon"><svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M9 18V5l12-2v13"/><ellipse cx="6" cy="18" rx="3" ry="2"/><ellipse cx="18" cy="16" rx="3" ry="2"/></svg></span>
      <div><h4 className="studio-section-title" id="studio-music-title">Soundtrack</h4><p>Choose music for your film.</p></div>
      <span className="reference-optional">Optional</span>
    </header>
    {error && <p role="alert">{error}</p>}
    {referenceProcessing && <p role="status">Music changes will be available when this reference step finishes. You can still listen.</p>}
    {!state && !error && <p role="status">Loading music…</p>}
    {state && <>
      <div className="actions soundtrack-sources" role="group" aria-label="Music source">
        <button type="button" className="button secondary" disabled={writesBlocked || !choice}
          onClick={() => void change('remove')}>No music</button>
        <button type="button" className="button secondary" disabled={busy} aria-pressed={mode === 'library'}
          onClick={() => { player.current?.pause(); setMode('library'); }}>Music library</button>
        <button type="button" className="button secondary" disabled={busy} aria-pressed={mode === 'upload'}
          onClick={() => { player.current?.pause(); setMode('upload'); }}>Upload your own</button>
      </div>
      {mode === 'library' ? (state.library.length ? <div className="soundtrack-list">
        {state.library.map(track => <div key={track.content_sha256} className="soundtrack-entry">
          <div className="soundtrack-track"><h5>{track.name}</h5>
            <p>{track.artist} · {track.style}</p></div>
          <audio controls preload="none" aria-label={`Preview ${track.name}`} onPlay={event => play(event.currentTarget)}
            src={`/api/story-projects${path}/library/${track.content_sha256}`} />
          <p className="soundtrack-stats">{mediaDuration(track.duration_seconds)}{track.bpm === null ? '' : ` · ${Math.round(track.bpm)} BPM`}</p>
          {choice?.content_sha256 === track.content_sha256 ? <p className="soundtrack-selected">Selected</p> :
            <button type="button" className="button secondary" disabled={writesBlocked}
              onClick={() => void change('library', { track_sha256: track.content_sha256 })} aria-label={`Choose ${track.name}`}>Choose</button>}
        </div>)}
      </div> : <p>No library tracks are available. You can upload your own or continue without music.</p>) :
        <div className="reference-card">
          <label>Choose local music <input type="file" accept=".mp3,.wav,.m4a" disabled={busy}
            onChange={event => {
              const selected = event.target.files?.[0];
              setError('');
              setFile(undefined);
              if (!selected) return;
              if (!/\.(mp3|wav|m4a)$/i.test(selected.name) || selected.size > 24 * 1024 ** 2 || !selected.size) {
                setError(`Choose a nonempty MP3, WAV or M4A up to ${fileSize(24 * 1048576)}.`);
                event.target.value = '';
                return;
              }
              setFile(selected);
            }} /></label>
          <p>MP3, PCM WAV or M4A · Up to {approximateLimit(24 * 1048576)} and 3 minutes</p>
          <button type="button" className="button primary" disabled={!file || writesBlocked} onClick={() => void change('upload')}>
            {choice ? 'Replace music' : 'Add music'}</button>
        </div>}
      {busy && <p role="status">Saving music settings…</p>}
      {choice && <div className="reference-card">
        {!choiceInView && <p className="reference-filename"><strong>{choice.name}</strong></p>}
        {!choiceInView && <audio key={choice.content_sha256} controls preload="none" aria-label="Preview selected music"
          onPlay={event => play(event.currentTarget)}
          src={selectedPlayback!} />}
        {choice.authorized && onExcerpt && <SoundtrackExcerpt
          key={choice.content_sha256} digest={choice.content_sha256}
          src={selectedPlayback!}
          waveformSrc={`/api/story-projects${path}/waveform/${choice.content_sha256}`}
          duration={choice.analysis.duration_seconds} filmSeconds={filmSeconds} durationStatus={durationStatus}
          start={excerptStart} disabled={excerptDisabled} onChange={chooseExcerpt} onPlay={play} />}

        {!choiceInView && <p>{mediaDuration(choice.analysis.duration_seconds)}{usableBeat
          ? ` · About ${Math.round(choice.analysis.bpm!)} BPM` : ''}</p>}
        {!usableBeat && <p>This track can play as background music without cut syncing.</p>}
        {choice.source !== 'library' && <label className="narration-check"><input type="checkbox" checked={choice.authorized} disabled={writesBlocked}
          onChange={event => void change('select', { authorized: event.target.checked, sync: false })} />
          I’m authorized to use this music in my film.</label>}
        <label className="narration-check"><input type="checkbox" checked={choice.sync} disabled={writesBlocked || !choice.authorized || !usableBeat}
          onChange={event => void change('select', { authorized: true, sync: event.target.checked })} />
          Match cuts to the music when possible</label>

      </div>}
    </>}
  </section>;
}
