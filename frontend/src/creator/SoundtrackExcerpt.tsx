import { useEffect, useRef, useState } from 'react';
import { mediaDuration } from './mediaFormat';

const waveformCache = new Map<string, number[]>();

export function SoundtrackExcerpt({src, waveformSrc, digest, duration,filmSeconds,durationStatus,start,disabled,onChange,onPlay}: {
  src: string; waveformSrc: string; digest: string; duration: number; filmSeconds?: number; durationStatus?: string; start?: number; disabled?: boolean;
  onChange: (start?: number) => void; onPlay: (audio: HTMLAudioElement) => void;
}) {
  const [peaks,setPeaks]=useState<number[]>(() => waveformCache.get(digest) ?? []);
  const [waveError,setWaveError]=useState(false);
  const [playingAt,setPlayingAt]=useState<number>();
  const [previewError,setPreviewError]=useState(false);
  const [draft,setDraft]=useState<number>();
  const drag=useRef<{x:number; start:number; value:number} | undefined>(undefined);
  const player=useRef<HTMLAudioElement>(null);
  const max=filmSeconds ? Math.floor(duration-filmSeconds) : -1;
  const value=draft ?? start ?? 0;
  const invalid=value>max;
  useEffect(()=>{
    if (waveformCache.has(digest)) return;
    const controller=new AbortController();
    const timer=setTimeout(()=>{setWaveError(true);controller.abort();},12000);
    void (async ()=>{
      try {
        const response=await fetch(waveformSrc,{signal:controller.signal});
        if(!response.ok) throw new Error('Waveform unavailable');
        const {peaks: shape}=await response.json();
        if (!Array.isArray(shape) || shape.length !== 160 ||
            !shape.every(peak => Number.isFinite(peak) && peak >= 0 && peak <= 1)) throw new Error('Invalid waveform');
        if(!controller.signal.aborted) {
          if (waveformCache.size>=12) waveformCache.delete(waveformCache.keys().next().value!);
          waveformCache.set(digest,shape);
          setPeaks(shape);
        }
      } catch {
        if(!controller.signal.aborted) setWaveError(true);
      } finally {
        clearTimeout(timer);
      }
    })();
    return ()=>{clearTimeout(timer);controller.abort();};
  },[waveformSrc,digest]);
  useEffect(()=>{player.current?.pause();setPlayingAt(undefined);},[start,filmSeconds]);
  const clamp=(n:number)=>Math.max(0,Math.min(max,Math.round(n)));
  function playPart() {
    const audio=player.current;
    if(!audio || invalid || !filmSeconds) return;
    if (audio.readyState >= HTMLMediaElement.HAVE_METADATA) audio.currentTime=value;
    onPlay(audio);
    setPreviewError(false);
    void audio.play().catch(()=>setPreviewError(true));
  }
  return <div className="soundtrack-excerpt">
    <h5>Choose a part you like</h5>
    {!filmSeconds ? <p>{durationStatus ?? 'The selection will match your film length after it has been estimated.'}</p>
      : max<0 ? <p>This track is shorter than your film. Choose a longer track to select an excerpt.</p>
      : <>
        <div className="soundtrack-waveform" role="slider" tabIndex={disabled ? -1 : 0}
          aria-label="Soundtrack excerpt start" aria-valuemin={0} aria-valuemax={max}
          aria-valuenow={clamp(value)} aria-valuetext={`From ${mediaDuration(value)} to ${mediaDuration(value+filmSeconds)}`}
          aria-disabled={disabled || max===0} onKeyDown={event=>{
            if(disabled || max===0) return;
            const steps:Record<string,number>={ArrowLeft:-1,ArrowDown:-1,ArrowRight:1,ArrowUp:1,PageDown:-5,PageUp:5};
            if (!(event.key in steps) && event.key!=='Home' && event.key!=='End') return;
            event.preventDefault();
            onChange(event.key==='Home'?0:event.key==='End'?max:clamp(value+steps[event.key]));
          }} onPointerDown={event=>{
            if(disabled || max===0) return;
            const rect=event.currentTarget.getBoundingClientRect();
            const time=(event.clientX-rect.left)/rect.width*duration;
            const anchor=time>=value && time<=value+filmSeconds ? value : clamp(time-filmSeconds/2);
            drag.current={x:event.clientX,start:anchor,value:anchor};
            setDraft(anchor);
            player.current?.pause();
            event.currentTarget.setPointerCapture(event.pointerId);
          }} onPointerMove={event=>{
            if(!drag.current) return;
            const next=clamp(drag.current.start+(event.clientX-drag.current.x)/event.currentTarget.clientWidth*duration);
            drag.current.value=next;
            setDraft(next);
          }} onPointerUp={()=>{
            const next=drag.current?.value;
            drag.current=undefined;
            setDraft(undefined);
            if(next!==undefined) onChange(next);
          }} onPointerCancel={()=>{drag.current=undefined;setDraft(undefined);}}>
          <svg viewBox="0 0 320 64" preserveAspectRatio="none" width="100%" height="64" aria-hidden="true">
            {!invalid && <rect className="wave-selection" x={320*value/duration} width={320*filmSeconds/duration} height="64" />}
            {peaks?.map((peak,i)=><line key={i} x1={2*i+1} x2={2*i+1} y1={32-peak*28} y2={32+peak*28} strokeWidth="1.35" />)}
            {playingAt!==undefined && <line className="wave-cursor" x1={320*playingAt/duration} x2={320*playingAt/duration} y1="0" y2="64" />}
          </svg>
        </div>
        {!peaks.length && <p>{waveError ? 'Waveform unavailable. You can still move the selection and listen.' : 'Reading waveform…'}</p>}
        {invalid ? <p role="status">Your previous selection is too late for this film. Move it earlier or reset it.</p>
          : <p>{mediaDuration(value)}–{mediaDuration(value+filmSeconds)}{start===undefined ? ' · Automatic selection' : ''}</p>}
        <audio ref={player} src={src} preload="none" onError={()=>setPreviewError(true)} onLoadedMetadata={event=>{event.currentTarget.currentTime=value;}} onPause={()=>setPlayingAt(undefined)}
          onTimeUpdate={event=>{
            const audio=event.currentTarget;
            if(audio.currentTime>=value+filmSeconds) audio.pause();
            else if(!audio.paused) setPlayingAt(audio.currentTime);
          }} />
        <div className="actions">
          <button type="button" className="button quiet" disabled={invalid} onClick={playingAt===undefined ? playPart : ()=>player.current?.pause()}>
            {playingAt===undefined ? 'Play selection' : 'Pause'}
          </button>
          <button type="button" className="button quiet" disabled={disabled || start===undefined} onClick={()=>onChange(undefined)}>Reset to automatic</button>
        </div>
        {previewError && <p role="alert">The audio preview could not play.</p>}
      </>}
  </div>;
}
