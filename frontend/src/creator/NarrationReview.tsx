import { CaptionWaveform } from './CaptionWaveform';
import { createPortal } from 'react-dom';
import { fileSize } from './mediaFormat';
import { useEffect, useRef, useState } from 'react';

type Claim = { claim_id: string; text: string; evidence_references: { reference_id: string }[] };
type Statement = { reference_id: string; text: string };
type Direction = { id: string; instructions: string; instructions_sha256: string };
type Boundary = { after_claim_id: string; estimated_sample: number; candidate_sample: number | null;
  status: string; reasons?: string[]; confirmation: { selected_sample: number } | null };
type Candidate = { request_sha256: string; voice: string; transcript: string; seconds: number };
type SpeechRequest = { revision: number; state_sha256: string; request_sha256: string; status: string;
  dispatch_enabled: boolean; reservation_micro_usd: number };
type NarrationState = {
  revision: number; state_sha256: string; media_sha256: string | null;
  evidence: Statement[];
  script: { sha256: string; translated?: boolean; plan: { review_status: string; approval_scope?: string; segments: { claims: Claim[] }[] } } | null;
  available_direction: Direction;
  preferred_voice?: string;
  voice_previews?: string[];
  candidates?: Candidate[];
  direction: { preset: Direction } | null;
  audio: { sha256: string; samples: number; sample_rate: number; origin?: string; generation?: { voice: string } } | null;
  pending_audio?: { sha256: string; samples: number; sample_rate: number };
  alignment: { sha256: string; readiness?: { alignment_sha256?: string }; automatic_failure?: string; automatic?: { method: string; decisions: { after_claim_id: string; sample: number }[] }; result: { boundaries: Boundary[]; audio_fidelity_status: string } } | null;
};

const voiceOptions = [
  ['coral', 'Coral', 'Default for new projects'],
  ['cedar', 'Cedar', 'Natural storytelling sample'],
  ['marin', 'Marin', 'Natural storytelling sample'],
] as const;

export function sampleToSeconds(sample: number, rate: number) {
  return (sample / rate).toFixed(6).replace(/0+$/, '').replace(/\.$/, '');
}

export function secondsToSample(value: string, rate: number, length: number) {
  if (!/^\d+(?:\.\d{1,6})?$/.test(value)) return null;
  const sample = Math.round(Number(value) * rate);
  return Number.isSafeInteger(sample) && sample > 0 && sample < length ? sample : null;
}

async function encodeRecording(file: File) {
  if (file.size > 32 * 1024 * 1024 || file.size === 0) throw new Error(`Choose WAV, MP3 or M4A audio of at most ${fileSize(32 * 1048576)}.`);
  const bytes = await file.arrayBuffer();
  const sha = await crypto.subtle.digest('SHA-256', bytes);
  const data = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error('The recording could not be read.'));
    reader.onload = () => resolve(String(reader.result).split(',', 2)[1]);
    reader.readAsDataURL(new Blob([bytes], { type: 'application/octet-stream' }));
  });
  return { audio_sha256: Array.from(new Uint8Array(sha), byte => byte.toString(16).padStart(2, '0')).join(''), data };
}

export function NarrationReview({ projectId, revision, request, onDirtyChange, mixed = false, onSaved, voiceChoice, speechEnabled = false, storyApproved = true, onReviewFilm, storyTarget, timingOnly = false, renderedAlignment }: {
  projectId: string; revision: number; onDirtyChange?: (dirty: boolean) => void; request: <T>(path: string, body?: object) => Promise<T>;
  mixed?: boolean;
  voiceChoice?: "ai" | "mine";
  speechEnabled?: boolean;
  storyApproved?: boolean;
  onSaved?: () => void;
  onReviewFilm?: () => void;
  storyTarget?: HTMLElement | null;
  timingOnly?: boolean;
  renderedAlignment?: string | null;
}) {
  const route = `/${projectId}/narration`;
  const [state, setState] = useState<NarrationState>();
  const [edits, setEdits] = useState<Statement[][]>();
  const [savedEdit, setSavedEdit] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [file, setFile] = useState<File>();
  const [authorized, setAuthorized] = useState(false);
  const [fidelity, setFidelity] = useState(false);
  const [usingVoiceover, setUsingVoiceover] = useState(false);
  const [seconds, setSeconds] = useState<Record<string, string>>({});
  const [preparedSpeech, setPreparedSpeech] = useState<SpeechRequest>();
  const [candidate, setCandidate] = useState<Candidate>();
  const [candidateConfirmed, setCandidateConfirmed] = useState(false);
  const [sample, setSample] = useState<{ voice: string; playing: boolean }>();
  const samplePlayer = useRef<HTMLAudioElement>(null);
  const candidatePlayer = useRef<HTMLAudioElement>(null);
  const [previewLabel, setPreviewLabel] = useState('');
  const player = useRef<HTMLAudioElement>(null);
  const previewEnd = useRef<number | undefined>(undefined);
  const previewRunning = useRef(false);
  const [speechState, setSpeechState] = useState<'idle'|'running'|'ready'|'failed'>('idle');
  const [speechConsent, setSpeechConsent] = useState(false);
  const [speechBilling, setSpeechBilling] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [timingError, setTimingError] = useState('');
  const [timingSaved, setTimingSaved] = useState(false);
  const [position, setPosition] = useState(0);
  const [playingAudio, setPlayingAudio] = useState(false);
  const [timingOpen, setTimingOpen] = useState(false);
  const active = useRef(false);
  const pending = useRef(false);
  const editorActions = useRef<HTMLDivElement>(null);

  useEffect(() => {
    active.current = true;
    request<NarrationState>(route).then(next => {
      if (!active.current) return;
      if (next.revision === revision) {
        setState(next);
        setCandidate(next.candidates?.find(item => item.voice === next.preferred_voice));
      }
      else setError('This project changed. Reload it before working on narration.');
    }).catch(failure => { if (active.current) setError(failure.message); });
    return () => { active.current = false; };
  }, [route, revision, request]);

  const hasAuditions = !!state?.voice_previews?.length;
  useEffect(() => {
    const audition = samplePlayer.current;
    return () => audition?.pause();
  }, [hasAuditions, voiceChoice, timingOnly]);

  async function act(action: string, fields: object | (() => Promise<object>) = {}) {
    if (!state || pending.current || state.revision !== revision || !state.media_sha256) return;
    pending.current = true;
    if (action.startsWith('alignment')) setTimingError('');
    if (action === 'alignment/use') setUsingVoiceover(true);
    setBusy(true);
    setError('');
    try {
      const next = await request<NarrationState>(`${route}/${action}`, {
        revision, state_sha256: state.state_sha256, ...(typeof fields === 'function' ? await fields() : fields),
      });
      if (!active.current) return;
      setState({...next, voice_previews: state.voice_previews});
      if (next.state_sha256 !== state.state_sha256) {
        setPreparedSpeech(undefined);
        setCandidate(undefined);
        setCandidateConfirmed(false);
      }
      setSpeechConsent(false);
      setSpeechBilling(false);
      onSaved?.();
      if (action === 'revise' || action === 'draft-translation') setSavedEdit(true);
      setEdits(undefined);
      setConfirmed(false);
      setAuthorized(false);
      setFile(undefined);
      setSeconds({});
      if (action === 'alignment/confirm' || action === 'alignment/auto') setTimingSaved(true);
      setFidelity(false);
    } catch (failure) {
      if (active.current) {
        const message=failure instanceof Error ? failure.message : 'Narration could not be saved.';
        if (action.startsWith('alignment')) setTimingError(message);
        else setError(message);
      }
    } finally {
      pending.current = false;
      if (active.current) { setBusy(false); setUsingVoiceover(false); }
    }
  }

  const script = state?.script;
  const approved = script?.plan.review_status === 'user_confirmed';
  const direction = state?.direction;
  const storedAudio = state?.audio;
  const audio = !voiceChoice || ((storedAudio?.origin === 'authorized_ai_voice') === (voiceChoice === 'ai'))
    ? storedAudio : null;
  const alignment = audio ? state?.alignment : null;
  const recordedVoice = storedAudio?.generation?.voice;
  const recordedName = voiceOptions.find(([id]) => id === recordedVoice)?.[1] ?? 'AI voice';
  const currentVoice = state?.preferred_voice ?? recordedVoice ?? 'marin';

  async function voiceAction(action: 'select' | 'prepare' | 'generate' | 'use', voice = currentVoice) {
    if (!state || pending.current || state.revision !== revision) return;
    if (action === 'generate' && (!preparedSpeech?.dispatch_enabled || !speechConsent || !speechBilling)) return;
    if (action === 'use' && (!candidate || !candidateConfirmed)) return;
    pending.current = true;
    setBusy(true);
    setError('');
    try {
      if (action === 'select') {
        const next = await request<NarrationState>(`${route}/voice-choice`, {revision,voice});
        if (!active.current) return;
        setState({...next, voice_previews: state.voice_previews, candidates: state.candidates});
        setCandidate(state.candidates?.find(item => item.voice === voice));
        setCandidateConfirmed(false);
        setPreparedSpeech(undefined);
        setSpeechState('idle');
        setSpeechConsent(false);
        setSpeechBilling(false);
      } else if (action === 'prepare') {
        const next = await request<SpeechRequest>(`${route}/audio-chat-prepare`, {voice});
        if (active.current) setPreparedSpeech(next);
      } else if (action === 'generate' && preparedSpeech) {
        setSpeechState('running');
        const identity = preparedSpeech.request_sha256;
        const result = await request<{status:string}>(`${route}/audio-chat-generate`, {
          voice, revision, state_sha256: preparedSpeech.state_sha256, reviewed_sha256: identity,
          confirmed: speechConsent, billing_authorized: speechBilling,
        });
        if (result.status !== 'ready') throw new Error('A new recording is unavailable for review.');
        const next = await request<NarrationState>(route);
        if (!active.current) return;
        setState(next);
        setCandidate(next.candidates?.find(item => item.request_sha256 === identity));
        setCandidateConfirmed(false);
        setPreparedSpeech(undefined);
        setSpeechState('ready');
      } else if (action === 'use' && candidate) {
        setUsingVoiceover(true);
        const next = await request<NarrationState>(`${route}/audio-chat-promote`, {
          request_sha256: candidate.request_sha256, confirmed: true,
        });
        if (!active.current) return;
        setCandidate(undefined);
        setState({...next, voice_previews: state.voice_previews});
        setFidelity(true);
        onSaved?.();
        const timed = await request<NarrationState>(`${route}/alignment/use`, {
          revision, state_sha256: next.state_sha256, confirmed: true,
        });
        if (active.current) {
          setState({...timed, voice_previews: state.voice_previews});
          setFidelity(false);
          onSaved?.();
        }
      }
    } catch (failure) {
      if (!active.current) return;
      if (action === 'generate') {
        setSpeechState('failed');
        setPreparedSpeech(undefined);
      }
      setError(failure instanceof Error ? failure.message : 'Voiceover could not be saved.');
    } finally {
      pending.current = false;
      if (active.current) { setBusy(false); setUsingVoiceover(false); }
    }
  }

  async function playSample(voice: string) {
    const element = samplePlayer.current;
    if (!element) return;
    if (sample?.voice === voice && !element.paused) { element.pause(); return; }
    player.current?.pause();
    candidatePlayer.current?.pause();
    if (element.dataset.voice !== voice) {
      element.dataset.voice = voice;
      element.src = `/api/story-projects${route}/voice-preview/${voice}`;
    }
    try { await element.play(); }
    catch (failure) {
      if (active.current && !(failure instanceof DOMException && failure.name === 'AbortError')) {
        setError('This voice sample could not be played.');
      }
    }
  }
  const rate = audio?.sample_rate ?? 48000;
  const claims=script?.plan.segments.flatMap(segment => segment.claims) ?? [];
  const boundaryRows=(alignment?.result.boundaries ?? []).map(item => {
    const index=claims.findIndex(claim=>claim.claim_id===item.after_claim_id);
    const automatic=alignment?.automatic?.decisions.find(row=>row.after_claim_id===item.after_claim_id)?.sample;
    const baseline=item.confirmation?.selected_sample ?? automatic ??
      (item.status==='silence_suggested' ? item.candidate_sample : null) ?? item.estimated_sample;
    const selected=seconds[item.after_claim_id] === undefined ? baseline
      : secondsToSample(seconds[item.after_claim_id],rate,audio?.samples ?? 0);
    return {item,text:claims[index]?.text,next:claims[index+1]?.text,baseline,selected};
  });
  const samplePositions=boundaryRows.map(row=>row.selected);
  const allTimesChosen=samplePositions.every((sample,index)=>sample!==null
    && (index===0 || sample>(samplePositions[index-1] ?? Infinity)));
  const timingEdited=boundaryRows.some(row=>row.selected!==row.baseline);
  const timingConfirmed=alignment?.result.audio_fidelity_status==='user_verified'
    && (!!alignment.automatic || boundaryRows.every(row=>row.item.confirmation));
  const savedAlignment = alignment?.readiness?.alignment_sha256;
  const pendingRender = renderedAlignment && savedAlignment ? renderedAlignment !== savedAlignment : timingSaved;
  const [previewCaption,setPreviewCaption]=useState('');
  const previewPhrase=useRef<{point:number;before:string;after:string} | undefined>(undefined);

  function listenAround(point: number, before?: string, after?: string) {
    const element = player.current;
    if (!element || !audio) return;
    const start = Math.max(0, point / rate - 1.25);
    const end = Math.min(audio.samples / rate, point / rate + 1.25);
    element.currentTime = start;
    previewEnd.current = end;
    previewRunning.current = true;
    previewPhrase.current = before && after ? {point:point/rate,before,after} : undefined;
    setPreviewCaption(before ?? '');
    setPreviewLabel(`Playing around ${(point / rate).toFixed(2)} s in the recording above.`);
    void element.play().catch(() => {
      previewRunning.current = false;
      previewEnd.current = undefined;
      setPreviewLabel('Use the main player to listen at the selected time.');
    });
  }
  function finishPreview() {
    const element = player.current;
    if (element && previewPhrase.current && previewRunning.current) {
      const phrase=previewPhrase.current;
      setPreviewCaption(element.currentTime<phrase.point ? phrase.before : phrase.after);
    }
    if (element && previewRunning.current && previewEnd.current !== undefined && element.currentTime >= previewEnd.current) {
      element.pause();
      previewRunning.current = false;
      previewEnd.current = undefined;
      setPreviewLabel('Boundary preview finished.');
    }
  }
  const saved = script?.plan.segments.map(segment => segment.claims.map(claim =>
    ({ reference_id: claim.evidence_references[0].reference_id, text: claim.text })));
  const dirty = timingEdited || (!!edits && JSON.stringify(edits) !== JSON.stringify(saved));
  const evidenceStatements = state?.evidence.map(({ reference_id, text }) => ({ reference_id, text })) ?? [];
  const omitted = evidenceStatements.filter(item =>
    !edits?.some(group => group.some(statement => statement.reference_id === item.reference_id)));
  const original = script?.translated && saved ? saved : evidenceStatements.reduce<Statement[][]>((groups, statement, index) => {
    if (index % 2 === 0) groups.push([statement]);
    else groups[groups.length - 1].push(statement);
    return groups;
  }, []);

  useEffect(() => { onDirtyChange?.(dirty); }, [dirty, onDirtyChange]);
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  function focusControl(action: string, reference: string) {
    requestAnimationFrame(() => document.getElementById(`narration-${action}-${reference}`)?.focus());
  }

  function restore(statement: Statement) {
    if (!edits || !state) return;
    const order = state.evidence.map(item => item.reference_id);
    const position = order.indexOf(statement.reference_id);
    const next = edits.map(group => [...group]);
    const groupIndex = next.findIndex(group => group.some(item => order.indexOf(item.reference_id) > position));
    if (groupIndex < 0) {
      if (next.length) next[next.length - 1].push(statement);
      else next.push([statement]);
    } else {
      const group = next[groupIndex];
      group.splice(group.findIndex(item => order.indexOf(item.reference_id) > position), 0, statement);
    }
    setEdits(next);
    focusControl('omit', statement.reference_id);
  }

  const storyEditor = <>
    {!storyTarget && <header className="narration-intro">
      <h3 id="studio-narration-heading" tabIndex={-1}>Your narration</h3>
      <p>{voiceChoice === "ai" ? "Review your script, then listen to and confirm the recording." : mixed ? "Review a script, then attach and confirm your recording." : "Shape your story into a script and attach your own recording."}</p>
    </header>}
    {!state && !error && <p role="status">Loading narration…</p>}
    {error && <p role="alert" className="narration-feedback">{error}</p>}
    {state && !state.media_sha256 && <p>Review the current story and photo approvals to continue.</p>}
    {state?.media_sha256 && !script && <button type="button" className="button quiet" disabled={busy}
      onClick={() => void act('draft')}>Prepare narration draft</button>}
    {script && <>
      <p className={`narration-status${approved && !edits ? ' narration-approved' : ''}`} role="status">{edits
        ? dirty ? 'Editing · Unsaved changes' : 'Editing · No changes yet'
        : approved ? 'Narration approved' : savedEdit ? 'Changes saved · Review and approve this version' : 'Saved narration needs approval'}</p>
      {edits ? <>
        <div className="narration-editor-actions-link">
          <p>{script.translated ? "Adjust the paragraph breaks while keeping every cited statement." : "Choose which original statements to keep and where to start a new paragraph."}</p>
          <button type="button" className="narration-text-button" onClick={() => editorActions.current?.focus()}>
            Jump to editing actions
          </button>
        </div>
        <div className="narration-cards">
          {edits.map((group, i) => <section className="narration-card" key={group[0].reference_id} aria-label={`Paragraph ${i + 1}`}>
            {group.map((item, j) => <div className="narration-statement" key={item.reference_id}>
              <p>{item.text}</p>
              <div className="narration-actions">
                {!script.translated && <button type="button" className="narration-text-button" disabled={busy} id={`narration-omit-${item.reference_id}`}
                  aria-label={`Omit: ${item.text}`} onClick={() => {
                    setEdits(edits.map(row => row.filter(statement => statement.reference_id !== item.reference_id)).filter(row => row.length));
                    focusControl('restore', item.reference_id);
                  }}>Omit</button>}
                {j > 0 && <button type="button" className="narration-text-button" disabled={busy} onClick={() =>
                  setEdits([...edits.slice(0, i), group.slice(0, j), group.slice(j), ...edits.slice(i + 1)])}>Start a new paragraph here</button>}
              </div>
            </div>)}
            {i > 0 && <button type="button" className="narration-text-button narration-paragraph-action" disabled={busy} onClick={() =>
              setEdits([...edits.slice(0, i - 1), [...edits[i - 1], ...group], ...edits.slice(i + 1)])}>Merge with previous paragraph</button>}
          </section>)}
        </div>
        {omitted.length > 0 && <section className="narration-card" aria-label="Omitted statements">
          <h4>Omitted statements</h4>
          <p className="narration-meta">These statements are outside the current script. You can restore any of them.</p>
          {omitted.map(item => <div className="narration-statement" key={item.reference_id}>
            <p>{item.text}</p>
            <button type="button" className="narration-text-button" id={`narration-restore-${item.reference_id}`}
              aria-label={`Restore: ${item.text}`} disabled={busy} onClick={() => restore(item)}>Restore</button>
          </div>)}
        </section>}
        <div ref={editorActions} className="narration-editor-actions" role="group" aria-label="Narration editing actions" tabIndex={-1}>
          <button type="button" className="narration-text-button" disabled={busy || JSON.stringify(edits) === JSON.stringify(original)}
            onClick={() => {
              if (!dirty || window.confirm('Replace these unsaved edits with the original narration?')) setEdits(original);
            }}>Reset to original</button>
          <div className="narration-actions">
            <button type="button" className="button quiet" disabled={busy} onClick={() => {
              if (!dirty || window.confirm('Discard your unsaved narration changes?')) setEdits(undefined);
            }}>Cancel</button>
            <button type="button" className="button primary" disabled={busy || !dirty || !edits.length}
              onClick={() => void act(script.translated ? 'draft-translation' : 'revise', { segments: edits })}>Save changes</button>
          </div>
        </div>
      </> : <>
        <div className="narration-cards">
          {script.plan.segments.map((segment, index) => <article className="narration-card" key={segment.claims[0].claim_id}>
            <p className="narration-prose">{segment.claims.map(claim => claim.text).join(' ')}</p>
            <details><summary>Story evidence for paragraph {index + 1}</summary>
              <ul>{segment.claims.map(claim => <li key={claim.claim_id}>
                {state?.evidence.find(item => item.reference_id === claim.evidence_references[0].reference_id)?.text}
              </li>)}</ul>
            </details>
          </article>)}
        </div>
        <button type="button" className="button quiet" disabled={busy} onClick={() => {
          setConfirmed(false);
          setEdits(saved);
        }}>{storyTarget ? "Edit story" : "Edit narration"}</button>
        {storyTarget && audio && <p>Saving script changes requires a new recording for the new version.</p>}
        {!approved && <div className="narration-step narration-approval">
          <h4>Approve this script</h4>
          <p>Make sure the narration reflects your memories before continuing.</p>
          <label className="narration-check"><input type="checkbox" checked={confirmed} disabled={busy}
            onChange={event => setConfirmed(event.target.checked)} /> <span>I’ve reviewed this script and confirm it reflects my story.</span></label>
          <button type="button" className="button primary" disabled={busy || !confirmed}
            onClick={() => void act(script.translated ? 'approve-translation' : mixed && voiceChoice === 'ai' ? 'approve-final' : 'approve', { confirmed, script_sha256: script.sha256 })}>Approve narration</button>
        </div>}
      </>}
    </>}
  </>;

  return <>
    {storyTarget && createPortal(<div className="narration-review story-script">{storyEditor}</div>, storyTarget)}
    <section className="edit-panel narration-review" aria-label={timingOnly ? "Film caption timing" : storyTarget ? 'Voice recording' : undefined} aria-labelledby={storyTarget || timingOnly ? undefined : 'studio-narration-heading'}>
    {!storyTarget && !timingOnly && storyApproved && storyEditor}
    {mixed && voiceChoice === "mine" && !timingOnly && state?.media_sha256 && <div className="narration-step">
      <h4>{audio ? 'Upload replacement recording' : 'Upload your recording'}</h4>
      <p>Upload first, then review the spoken words and confirm the recording before creating your film.</p>
      <label>Choose a recording <input key={state.pending_audio?.sha256 ?? 'new'} type="file"
        accept=".wav,.mp3,.m4a,audio/wav,audio/mpeg,audio/mp4" disabled={busy}
        onChange={event => setFile(event.target.files?.[0])} /></label>
      {file && <button type="button" className="button quiet" disabled={busy}
        onClick={() => void act('audio-stage',async () => ({...await encodeRecording(file),authorized:true}))}>Upload recording</button>}
      {state.pending_audio && <>
        <p role="status">Recording uploaded. Review the words before using it.</p>
        <audio controls preload="metadata" aria-label="Uploaded recording awaiting confirmation"
          src={`/api/story-projects${route}/audio/${state.pending_audio.sha256}`} />
        {!approved || edits ? <button type="button" className="button quiet"
          onClick={() => storyTarget?.scrollIntoView({block:'center'})}>Review the spoken text under Your story</button> : <>
          <label className="narration-check"><input type="checkbox" checked={authorized} disabled={busy}
            onChange={event => setAuthorized(event.target.checked)} /> I listened and confirm the recording matches the approved narration.</label>
          <button type="button" className="button primary" disabled={busy || !authorized || !script}
            onClick={() => void act('audio-accept',{pending_sha256:state.pending_audio?.sha256,script_sha256:script?.sha256,confirmed:true})}>
            Accept recording
          </button>
        </>}
      </>}
    </div>}
    {timingOnly && !audio && !error && <p role="status">{state ? "This project has no current approved recording to adjust." : "Loading recording…"}</p>}
    {script && approved && !edits && state && <>
      <div className="narration-step">
        <p className="narration-meta">Narration style · <strong>Natural storytelling</strong></p>
        <details><summary>Advanced settings</summary>
          <p>{(direction?.preset ?? state.available_direction).instructions}</p>
        </details>
        {!direction && <button type="button" className="button quiet" disabled={busy}
          onClick={() => void act('direction', { direction_id: state.available_direction.id,
            instructions_sha256: state.available_direction.instructions_sha256 })}>Use this narration style</button>}
      </div>
    </>}
      {!timingOnly && state && mixed && voiceChoice === "ai" && <section className="narration-step" aria-labelledby="find-your-voice">
        <h4 id="find-your-voice">Find your voice</h4>
        <fieldset className="voice-choices voice-choices--compact">
          <legend>Choose how you’d like your story to sound.</legend>
          {voiceOptions.map(([id, name, description]) => <div className="voice-choice" key={id}>
            <label><input type="radio" name="narrator-voice" checked={currentVoice === id} disabled={busy}
              onChange={() => void voiceAction('select', id)} /> <strong>{name}</strong></label>
            <span>{description}</span>
            {state.voice_previews?.includes(id) && <button type="button" className="button quiet"
              aria-label={`${sample?.voice === id && sample.playing ? 'Pause' : sample?.voice === id ? 'Resume' : 'Preview'} ${name} sample`}
              onClick={() => void playSample(id)}>{sample?.voice === id ? sample.playing ? 'Pause sample' : 'Resume sample' : 'Preview sample'}</button>}
          </div>)}
        </fieldset>
        {Boolean(state.voice_previews?.length) && <p className="narration-meta" role="status">
          {sample ? `${voiceOptions.find(option => option[0] === sample.voice)?.[1]} sample ${sample.playing ? 'playing' : 'paused'}.` : 'AI-generated voice samples use the same short story.'}
        </p>}
        <audio ref={samplePlayer} hidden preload="none"
          onPlay={event => setSample({voice: event.currentTarget.dataset.voice ?? '', playing:true})}
          onPause={event => { const voice = event.currentTarget.dataset.voice; if (voice) setSample({voice,playing:false}); }}
          onEnded={() => setSample(undefined)} />
        {audio && <p role="status">{recordedVoice === currentVoice
          ? `The saved ${recordedName} recording will be used.`
          : `Your saved ${recordedName} recording is still in use. Changing the voice for this film requires a new recording and review.`}</p>}
        {!storyApproved && <p>Approve your story before generating a personalized voiceover.</p>}
        {storyApproved && !speechEnabled && <p>AI voice generation is unavailable in this session.</p>}
        {script && approved && !edits && direction && speechEnabled && (!audio || recordedVoice !== currentVoice) && <div className="narration-step">
          {!script.translated && script.plan.approval_scope !== 'final' && <button type="button" className="button quiet" disabled={busy} onClick={() => void act('approve-final',
            {confirmed:true,script_sha256:script.sha256})}>Approve script for AI Voice preparation</button>}
          {script.plan.approval_scope === 'final' && !candidate && <button type="button" className="button quiet" disabled={busy} onClick={() => void voiceAction('prepare')}>Review voiceover request</button>}
          {preparedSpeech && <div role="status">
            <p>{preparedSpeech.status !== 'not_reserved' ? 'This request has already been used.' : preparedSpeech.dispatch_enabled
              ? 'Confirm below to generate one private voiceover from the approved script.' : 'This voice and script are outside the currently authorized request.'}</p>
            <details><summary>Request details</summary><code>{preparedSpeech.request_sha256}</code></details>
          </div>}
          {speechState === 'running' && <div role="status"><p>Generating your AI voiceover…</p><progress aria-label="Generating your AI voiceover" /></div>}
          {speechState === 'failed' && <p>Voiceover generation failed. Your story is still saved.</p>}
          {preparedSpeech?.dispatch_enabled && preparedSpeech.status === 'not_reserved' && <div className="narration-step">
            <label><input type="checkbox" checked={speechConsent} onChange={event => setSpeechConsent(event.target.checked)} />
              Send the exact approved script and performance direction.</label>
            <label><input type="checkbox" checked={speechBilling} onChange={event => setSpeechBilling(event.target.checked)} />
              Authorize one billable AI Voice attempt (up to ${(preparedSpeech.reservation_micro_usd / 1_000_000).toFixed(3)} reserved).</label>
            <button type="button" className="button primary" disabled={busy || !speechConsent || !speechBilling}
              onClick={() => void voiceAction('generate')}>Generate my voiceover</button>
          </div>}
        </div>}
        {candidate && approved && !edits && <section className="narration-step narration-listening" aria-label="New voiceover candidate">
          <h4>Listen to your new voiceover</h4>
          <p>{voiceOptions.find(option => option[0] === candidate.voice)?.[1]} · {candidate.seconds.toFixed(1)} seconds · Pending your approval</p>
          <audio ref={candidatePlayer} controls preload="metadata" aria-label="New voiceover candidate"
            src={`/api/story-projects${route}/audio-chat/${candidate.request_sha256}/audio`}
            onPlay={() => { samplePlayer.current?.pause(); player.current?.pause(); }} />
          <details><summary>Generated transcript</summary><p>{candidate.transcript}</p></details>
          <label className="narration-check"><input type="checkbox" checked={candidateConfirmed} disabled={busy}
            onChange={event => setCandidateConfirmed(event.target.checked)} /> I listened to the whole recording and confirm the spoken words match my script.</label>
          <button type="button" className="button primary" disabled={busy || !candidateConfirmed}
            onClick={() => void voiceAction('use')}>{usingVoiceover ? 'Preparing caption timing…' : 'Use this voiceover'}</button>
        </section>}
      </section>}
    {script && approved && !edits && state && <>
      {!timingOnly && !mixed && direction && voiceChoice !== "ai" && <div className="narration-step">
        <h4>{audio ? 'Your recording' : 'Attach a recording'}</h4>
        <p>Record or choose a recording that reads the approved script word for word.</p>
        <details><summary>Audio requirements</summary><p>WAV, MP3 or M4A. Up to {fileSize(32 * 1048576)} and 120 seconds.</p></details>
        <label>{audio ? 'Choose replacement recording' : 'Choose a local recording'} <input key={audio?.sha256 ?? 'new'} type="file" accept=".wav,.mp3,.m4a,audio/wav,audio/mpeg,audio/mp4" disabled={busy}
          onChange={event => { setFile(event.target.files?.[0]); setAuthorized(false); }} /></label>
        {file && <label className="narration-check"><input type="checkbox" checked={authorized} disabled={busy}
          onChange={event => setAuthorized(event.target.checked)} /> I authorize this recording for local use with this script.</label>}
        {file && <button type="button" className="button quiet" disabled={busy || !authorized}
          onClick={() => void act('audio', async () => ({ ...await encodeRecording(file), authorized,
            script_sha256: script.sha256 }))}>{audio ? 'Replace recording' : 'Attach WAV'}</button>}
      </div>}
      {audio && <section className="narration-step narration-listening" aria-labelledby="listen-to-voiceover">
        <h4 id="listen-to-voiceover" tabIndex={-1}>Listen to your voiceover</h4>
        <p className="narration-meta">{recordedVoice ? recordedVoice[0].toUpperCase()+recordedVoice.slice(1) : 'Your recording'} · {(audio.samples / rate).toFixed(3)} seconds</p>
        <audio ref={player} controls preload="metadata" aria-label="Authorized narration recording"
          src={`/api/story-projects${route}/audio/${audio.sha256}`}
          onPlay={() => { setPlayingAudio(true); samplePlayer.current?.pause(); candidatePlayer.current?.pause(); }}
          onPause={() => setPlayingAudio(false)} onEnded={() => setPlayingAudio(false)}
          onTimeUpdate={event => { setPosition(event.currentTarget.currentTime * rate); finishPreview(); }}
          onError={() => setError('The recording is unavailable or its bytes changed.')} />
        {!mixed && previewLabel && <p role="status">{previewLabel}</p>}
        {!mixed && previewCaption && <p className="narration-preview-caption" aria-label="Estimated caption preview">{previewCaption}</p>}
        {timingError && <p role="alert" className="narration-feedback">{timingError}</p>}
        {alignment?.automatic_failure && !timingConfirmed && <>
          <p role="status">Recording confirmed. Caption timing still needs review.</p>
          <p role="alert" className="narration-feedback">{alignment.automatic_failure}</p>
        </>}
        {!mixed && !alignment && <button type="button" className="button quiet" disabled={busy}
          onClick={() => void act('alignment')}>Prepare timing suggestions</button>}
        {timingConfirmed ? <>
          <p role="status" className="narration-approved">Voiceover confirmed{alignment?.automatic ? ' · Caption timing prepared automatically.' : '.'}</p>
          {mixed && !timingOnly && onReviewFilm && <button type="button" className="button primary" disabled={busy || timingEdited} onClick={onReviewFilm}>Review film settings</button>}

        </> : (mixed || alignment) && <>
          {!alignment?.automatic_failure && alignment?.result.audio_fidelity_status === "user_verified" && <p role="status">Voiceover confirmed. Caption timing needs adjustment.</p>}
          <label className="narration-check"><input type="checkbox" checked={fidelity || alignment?.result.audio_fidelity_status === "user_verified"} disabled={busy || alignment?.result.audio_fidelity_status === "user_verified"}
            onChange={event => setFidelity(event.target.checked)} /> I listened to the whole recording and confirm the spoken words match my script.</label>
          {mixed && <>
            <p className="narration-meta">{alignment?.automatic ? 'Automatic caption timing is ready to use.' : 'Caption timing will be estimated from this recording.'}</p>
            <button type="button" className="button primary" disabled={busy || (!fidelity && alignment?.result.audio_fidelity_status !== "user_verified")}
              onClick={() => void act('alignment/use',{confirmed:true})}>{usingVoiceover ? 'Preparing caption timing…' : 'Use this voiceover'}</button>
          </>}
        </>}
      </section>}
      {audio && mixed && !alignment && <details className="narration-step">
        <summary>Fine-tune your captions</summary>
        <button type="button" className="button quiet" disabled={busy} onClick={() => void act('alignment')}>Prepare manual timing suggestions</button>
      </details>}
      {alignment && <details className="narration-step narration-timing" open={mixed ? undefined : true} onToggle={event => setTimingOpen(event.currentTarget.open)}>
        <summary>{mixed ? 'Fine-tune your captions' : 'Check where each phrase ends'}</summary>
        {!mixed && <p>Adjustments change when captions appear. The recorded voice stays the same.</p>}
        {mixed && timingOpen && audio && <CaptionWaveform src={`/api/story-projects${route}/audio/${audio.sha256}`}
          length={audio.samples} rate={rate} position={position} disabled={busy} playingAudio={playingAudio}
          onTogglePlay={()=>{const audio=player.current;if (!audio) return; if (!audio.paused) audio.pause(); else {previewRunning.current=false;void audio.play().catch(()=>setTimingError("The recording could not be played."));}}} firstPhrase={claims[0]?.text}
          points={boundaryRows.map(row=>({id:row.item.after_claim_id,sample:row.selected ?? row.baseline,text:row.text,next:row.next}))}
          onMove={(id,sample)=>{setTimingSaved(false);setSeconds(value=>({...value,[id]:sampleToSeconds(sample,rate)}));}}
          onSeek={sample=>{if(player.current) {player.current.currentTime=sample/rate;setPosition(sample);}}}
          onListen={point=>listenAround(point.sample,point.text,point.next)} />}
        {!mixed && <div className="narration-boundaries">
        {boundaryRows.map(({item,text,next,selected,baseline}) => {
          const key=item.after_claim_id;
          const adjust=(sample:number) => setSeconds(current=>({...current,[key]:sampleToSeconds(sample,rate)}));
          const current=selected ?? baseline;
          return <article key={key} className="narration-card narration-boundary">
            <p><strong>Before</strong> {text}</p><p><strong>After</strong> {next}</p>
            <div className="narration-actions">
              <button type="button" className="narration-text-button" onClick={() => listenAround(current,text,next)}>Listen and preview</button>
              <button type="button" className="button quiet" disabled={busy || current<=rate/10}
                onClick={() => adjust(current-Math.round(rate/10))}>0.1 s earlier</button>
              <button type="button" className="button quiet" disabled={busy || current+rate/10>=(audio?.samples ?? 0)}
                onClick={() => adjust(current+Math.round(rate/10))}>0.1 s later</button>
            </div>
            <label>Next phrase at <input type="number" min={0} max={(audio?.samples ?? 0)/rate} step=".01"
              aria-label={`Time in seconds after: ${text}`} disabled={busy} key={current}
              defaultValue={(current/rate).toFixed(2)}
              onBlur={event=>{
                const value=event.target.value;
                if (value!==(current/rate).toFixed(2)) setSeconds(previous=>({...previous,[key]:value}));
              }} /> seconds</label>
          </article>;
        })}
        </div>}
        {!mixed && boundaryRows.length>0 && <details><summary>Technical timing details</summary>
          <ul>{boundaryRows.map(({item})=><li key={item.after_claim_id}>{item.after_claim_id}: estimate {item.estimated_sample} samples,
            pause {item.candidate_sample ?? 'unavailable'}{item.reasons?.length ? ` · ${item.reasons.join(', ')}` : ''}</li>)}</ul>
        </details>}
        {mixed && <p role="status">{busy ? "Saving timing…" : timingEdited ? "Unsaved timing adjustments" : timingOnly ? pendingRender ? "Timing saved. This film still uses its previous captions." : "This film uses the saved caption timing." : timingSaved ? "Caption timing saved." : ""}</p>}
        <div className="narration-actions">
        {timingEdited && <button type="button" className="button quiet" onClick={() => setSeconds({})}>Discard adjustments</button>}
        {mixed && timingConfirmed && <button type="button" className="button quiet" disabled={busy}
          onClick={()=>void act('alignment/auto')}>Reset to automatic timing</button>}
        <button type="button" className="button primary"
          disabled={busy || (!fidelity && alignment.result.audio_fidelity_status !== "user_verified") || !allTimesChosen || (mixed && !timingEdited)}
          onClick={() => void act('alignment/confirm',{alignment_sha256:alignment.sha256,fidelity:'user_verified',
            boundaries:boundaryRows.map((row,index)=>[row.item.after_claim_id,samplePositions[index]])})}>{mixed ? "Save timing" : "Save timing adjustments"}</button>
        </div>
        {timingOnly && timingConfirmed && onReviewFilm && <button type="button" className="button primary"
          disabled={busy || timingEdited || !pendingRender} onClick={onReviewFilm}>Update film with saved captions</button>}
      </details>}
    </>}
    {busy && <p role="status">{usingVoiceover ? "Preparing automatic caption timing…" : "Saving narration…"}</p>}
  </section></>;
}
