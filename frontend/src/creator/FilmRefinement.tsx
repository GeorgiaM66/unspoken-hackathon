import { useEffect, useRef, useState } from 'react';
import type { Collection, Editing, Media } from './MixedMedia';
import { mediaDuration } from './mediaFormat';

type Shot = {asset_id: string; kind: 'photo' | 'video'; frames: number; at: number; context: string};
type FilmDetails = {shots: Shot[]; soundtrack: string | null; voiceover: string; music_volume: number; legacy_music_level?: boolean; ai_voice?: boolean; has_voice?: boolean; voice_volume?: number};
type Request = <T>(path: string) => Promise<T>;

function ClipPart({src, duration, length, onChange}: {
  src: string; duration: number; length: number; onChange: (frame?: number) => void;
}) {
  const player = useRef<HTMLVideoElement>(null);
  const [position, setPosition] = useState<number>();
  const [frames, setFrames] = useState<string[]>([]);
  const maximum = Math.max(0, Math.floor(duration * 30) - Math.round(length * 30));
  useEffect(() => {
    const sample = document.createElement('video');
    sample.preload = 'auto';
    sample.muted = true;
    const canvas = document.createElement('canvas');
    canvas.width = 116;
    canvas.height = 78;
    const context = canvas.getContext('2d');
    const times = [0.02, .22, .42, .62, .82, .97];
    const captured: string[] = [];
    const seek = () => {
      if (captured.length < times.length) sample.currentTime = duration * times[captured.length];
    };
    sample.onloadeddata = seek;
    sample.onseeked = () => {
      if (!context || !sample.videoWidth) return;
      const scale = Math.max(canvas.width/sample.videoWidth, canvas.height/sample.videoHeight);
      const w = sample.videoWidth*scale, h = sample.videoHeight*scale;
      context.drawImage(sample, (canvas.width-w)/2, (canvas.height-h)/2, w, h);
      captured.push(canvas.toDataURL('image/jpeg', .65));
      setFrames([...captured]);
      seek();
    };
    sample.src = src;
    return () => { sample.onloadeddata = null; sample.onseeked = null; sample.removeAttribute('src'); sample.load(); };
  }, [src, duration]);
  return <div>
    <video className="ending-preview" ref={player} src={src} controls muted playsInline preload="metadata"
      onTimeUpdate={event => {
        if (position !== undefined && event.currentTarget.currentTime >= position/30 + length) event.currentTarget.pause();
      }} />
    <details><summary>Choose a different part of the clip</summary>
      {frames.length > 0 && <div className="clip-strip" aria-hidden="true">
        {frames.map((frame, index) => <img key={index} src={frame} alt="" />)}
        {duration > 0 && <span style={{left: ` ${(position ?? 0)/30/duration*100}%`, width: `${Math.min(100,length/duration*100)}%`}} />}
      </div>}
      <input type="range" aria-label="Choose the part of the clip" min={0} max={maximum} value={position ?? 0}
        disabled={!maximum} onChange={event => {
          const next=event.currentTarget.valueAsNumber;
          setPosition(next); onChange(next); player.current?.pause();
        }} />
      <p>{position === undefined ? 'Creator will choose a part automatically.' : `${mediaDuration(position/30)}–${mediaDuration(position/30+length)}`}</p>
      <div className="actions">
        <button type="button" className="button quiet" onClick={() => {
          setPosition(undefined); onChange(undefined); player.current?.pause();
        }}>Choose automatically</button>
        <button type="button" className="button quiet" disabled={position === undefined} onClick={() => {
          if (!player.current || position === undefined) return;
          player.current.currentTime=position/30;
          void player.current.play().catch(() => {});
        }}>Play this part</button>
      </div>
    </details>
  </div>;
}

export function FilmRefinement({job,project,collection,request,busy,error,onClose,onUpdate}: {
  job: string; project: string; collection: Collection; request: Request; busy: boolean; error: string;
  onClose: () => void; onUpdate: (editing: Editing) => void;
}) {
  const [film,setFilm]=useState<FilmDetails>();
  const [volume,setVolume]=useState(100);
  const [voiceVolume,setVoiceVolume]=useState(100);
  const [previewVoice,setPreviewVoice]=useState(false);
  const [voicePreviewError,setVoicePreviewError]=useState(false);
  const voicePlayer=useRef<HTMLAudioElement>(null);
  const [resetLegacy,setResetLegacy]=useState(false);
  const shots=film?.shots;
  const [failure,setFailure]=useState('');
  const [index,setIndex]=useState(0);
  const [media,setMedia]=useState<Media>();
  const [trim,setTrim]=useState<number>();
  const prefix = `/api/story-projects/${project}/mixed`;
  useEffect(() => {
    let current=true;
    void request<FilmDetails>(`/${project}/mixed/history/${job}/shots`)
      .then(result=>{ if(current) {
        setFilm(result);
        setVolume(result.music_volume ?? 100);
        setVoiceVolume(result.voice_volume ?? 100);
        setPreviewVoice(false);
        setVoicePreviewError(false);
      } })
      .catch(reason=>{ if(current) setFailure(reason.message); });
    return ()=>{current=false;};
  },[project,job,request]);
  useEffect(() => { if (voicePlayer.current) voicePlayer.current.volume=voiceVolume/100; }, [voiceVolume,previewVoice]);
  const musicChanged=!!film?.soundtrack && (volume!==film.music_volume || resetLegacy);
  const hasVoice=!!(film?.has_voice ?? film?.ai_voice);
  const voiceChanged=hasVoice && voiceVolume!==(film?.voice_volume ?? 100);
  const shot=shots?.[index];
  const selected = collection.assets.filter(asset => !collection.selected_asset_ids || collection.selected_asset_ids.includes(asset.asset_id));
  const [n, d=1]=(media?.source_end ?? '').split('/').map(Number);
  const duration=n/d;
  const tooShort=media?.kind==='video' && !!shot && duration<shot.frames/30;
  return <section className="edit-panel film-refinement" aria-label="Edit your verified film">
    <header><h3>Edit your film</h3><p>Select a shot below to replace its photo or video. For a video, you can also choose which part plays.</p></header>
    {!shots && !failure && <p role="status">Loading film shots…</p>}
    {(failure || error) && <p role="alert">{failure || error}</p>}
    {shots && <>
      <div className="film-shot-strip" role="group" aria-label="Shots in this film">
        {shots.map((item,i)=><button type="button" key={i} className="button quiet" aria-pressed={i===index}
          disabled={busy} onClick={()=>{setIndex(i);setMedia(undefined);setTrim(undefined);}}>
          <img src={`${prefix}/${item.asset_id}`} alt="" /><span>Shot {i+1} · {mediaDuration(item.at/30)}</span>
        </button>)}
      </div>
      {shot?.context && <p>{shot.context}</p>}
      <h4>Replace the selected shot</h4>
      <div className="film-shot-strip" role="group" aria-label="Selected project media">
        {selected.map(item=><button key={item.asset_id} type="button" className="button quiet" aria-pressed={item.asset_id===media?.asset_id}
          aria-label={`Choose ${item.name}`} disabled={busy} onClick={()=>{setMedia(item);setTrim(undefined);}}>
          <img src={`${prefix}/${item.asset_id}`} alt="" /><span>{item.kind==='video' ? 'Video' : 'Photo'}</span>
        </button>)}
      </div>
      {media?.kind==='video' && shot && (tooShort ? <p>That clip is shorter than this shot. Choose a longer clip or a photo.</p> :
        <ClipPart key={media.asset_id+`-${index}`} src={`${prefix}/${media.asset_id}/clip`} duration={duration}
          length={shot.frames/30} onChange={setTrim} />)}
      {film && (hasVoice || film.soundtrack) && <section className="sound-balance" aria-label="Sound balance">
        <h4>Sound balance</h4>
        <p>Voiceover: {film.voiceover} · Soundtrack: {film.soundtrack ?? 'None'}</p>
        {hasVoice && <>
          <label htmlFor="voice-volume">Voiceover volume · {voiceVolume}%</label>
          <input id="voice-volume" type="range" min={0} max={100} step={1} value={voiceVolume} disabled={busy}
            onChange={event=>setVoiceVolume(event.currentTarget.valueAsNumber)} />
          <div className="actions">
            {!previewVoice && <button type="button" className="button quiet" onClick={()=>setPreviewVoice(true)}>Preview voiceover</button>}
            <button type="button" className="button quiet" disabled={busy || voiceVolume===100}
              onClick={()=>setVoiceVolume(100)}>Reset voiceover to original</button>
          </div>
          {previewVoice && <audio ref={voicePlayer} controls preload="metadata" aria-label="Voiceover volume preview"
            onError={()=>setVoicePreviewError(true)} src={`${prefix}/history/${job}/voice`} />}
          {voicePreviewError && <p role="alert">This voiceover preview is unavailable.</p>}
        </>}
        {film.soundtrack ? <>
          <label htmlFor="background-volume">Background music volume · {volume === 0 ? 'Muted' : volume === 100
            ? film.legacy_music_level && !resetLegacy ? 'Previous mix' : 'Recommended'
            : `${volume}%${volume>100 ? " · Louder" : ""}`}</label>
          <input id="background-volume" type="range" min={0} max={200} step={1} value={volume} disabled={busy}
            aria-valuetext={volume === 0 ? 'Mute' : volume === 100 ? 'Recommended level' : `${volume} percent`}
            onChange={event=>setVolume(event.currentTarget.valueAsNumber)} />
          <div className="sound-balance-scale" aria-hidden="true"><span>Mute</span><span>Recommended</span><span>Louder</span></div>
          <button type="button" className="button quiet" disabled={busy || (volume===100 && (!film.legacy_music_level || resetLegacy))}
            onClick={()=>{setVolume(100);setResetLegacy(true);}}>Reset to recommended</button>
          <p>Listen to the new mix after updating. Your previous film stays available.</p>
        </> : <p>There’s no background music in this version.</p>}
        {(voiceChanged || musicChanged) && <p role="status">Unsaved sound changes. The current film stays as it is until you update it.</p>}
      </section>}
      <button type="button" className="button primary" disabled={busy || tooShort || (!media && !musicChanged && !voiceChanged)}
        onClick={()=>onUpdate({base_job:job, shot_index:media ? index : undefined, shot_asset:media?.asset_id,
          shot_start:trim,music_volume:musicChanged ? volume : undefined, voice_volume:voiceChanged ? voiceVolume : undefined})}>
        {busy ? 'Preparing your update…' : 'Update my film'}
      </button>
    </>}
    <button type="button" className="button quiet" disabled={busy} onClick={onClose}>Close editor</button>
  </section>;
}
