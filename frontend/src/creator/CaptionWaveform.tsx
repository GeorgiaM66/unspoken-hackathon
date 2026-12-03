import { useEffect, useState } from 'react';
import { sampleToSeconds, secondsToSample } from './NarrationReview';

type Point = { id: string; sample: number; text?: string; next?: string };

export function CaptionWaveform({ src, length, rate, points, firstPhrase, position, disabled, playingAudio, onTogglePlay, onMove, onSeek, onListen }: {
  src: string; length: number; rate: number; points: Point[]; firstPhrase?: string; position: number;
  disabled: boolean; playingAudio: boolean; onTogglePlay: () => void; onMove: (id: string, sample: number) => void;
  onSeek: (sample: number) => void; onListen: (point: Point) => void;
}) {
  const [peaks, setPeaks] = useState<number[]>();
  const [unavailable, setUnavailable] = useState(false);
  const [selected, setSelected] = useState<string>();
  const active = points.find(point => point.id === selected) ?? points[0];
  const progress = (sample: number) => 100 * sample / length;
  useEffect(() => {
    const controller = new AbortController();
    setPeaks(undefined);
    setUnavailable(false);
    void (async () => {
      try {
        const response = await fetch(src, { signal: controller.signal });
        if (!response.ok) throw new Error('Recording unavailable');
        const audio = await new OfflineAudioContext(1, 1, 12000).decodeAudioData(await response.arrayBuffer());
        const samples = audio.getChannelData(0);
        const bin = Math.ceil(samples.length / 160);
        const shape = Array.from({ length: 160 }, (_, index) => {
          let peak = 0;
          for (let sample = index * bin; sample < Math.min(samples.length, (index + 1) * bin); sample++) {
            peak = Math.max(peak, Math.abs(samples[sample]));
          }
          return peak;
        });
        const max = Math.max(...shape);
        if (!controller.signal.aborted) setPeaks(max > 0 ? shape.map(peak => peak / max) : shape);
      } catch {
        if (!controller.signal.aborted) setUnavailable(true);
      }
    })();
    return () => controller.abort();
  }, [src]);

  function move(point: Point, sample: number) {
    const index = points.indexOf(point);
    const min = (points[index - 1]?.sample ?? 0) + 1;
    const max = (points[index + 1]?.sample ?? length) - 1;
    onMove(point.id, Math.max(min, Math.min(max, Math.round(sample))));
  }

  const phrases = [firstPhrase, ...points.map(point => point.next)];
  const edges = [0, ...points.map(point => point.sample), length];
  const nextEdge = edges.findIndex((end, index) => index > 0 && position < end);
  const playing = nextEdge < 0 ? phrases.length - 1 : nextEdge - 1;
  const duration = length / rate;
  const tick = duration <= 12 ? 2 : duration <= 35 ? 5 : duration <= 75 ? 10 : 15;
  const labels = Array.from({ length: Math.floor(duration / tick) + 1 }, (_, index) => index * tick);
  const laneEnds: number[] = [];
  const lanes = points.map(point => {
    let lane = laneEnds.findIndex(end => progress(point.sample) - end >= 9);
    if (lane < 0) lane = laneEnds.length;
    laneEnds[lane] = progress(point.sample);
    return lane;
  });
  return <div className="caption-waveform">
    <p>Drag the divider to adjust when the next caption appears.</p>
    <div className="caption-timeline-scroll">
      <div className="caption-timeline">
        <div className="caption-time-ruler" aria-hidden="true">
          {labels.map(seconds => <span key={seconds} style={{left: progress(seconds * rate) + '%'}}>{seconds}s</span>)}
        </div>
        <div className="caption-waveform-track" onClick={event => {
          const rect = event.currentTarget.getBoundingClientRect();
          onSeek(Math.max(0, Math.min(length, length * (event.clientX - rect.left) / rect.width)));
        }}>
          <svg viewBox="0 0 160 44" preserveAspectRatio="none" aria-hidden="true">
            {peaks?.map((peak, index) => <line key={index} x1={index + .5} x2={index + .5} y1={22 - peak * 20} y2={22 + peak * 20} />)}
          </svg>
          <span className="caption-playhead" style={{left:progress(position)+'%'}} aria-hidden="true" />
        </div>
        <div className="caption-segments" style={{height:42 + Math.max(1,laneEnds.length) * 28}}>
          {phrases.map((phrase,index) => <div key={index} aria-current={index === playing ? 'true' : undefined}
            className="caption-segment-label" title={phrase}
            style={{left:progress(edges[index])+'%',width:progress(edges[index+1]-edges[index])+'%'}}>{phrase}</div>)}
          {points.map((point,index) => <button key={point.id} type="button" role="slider"
            aria-label={`Boundary after phrase ${index + 1}`} aria-valuemin={0} aria-valuemax={duration}
            aria-valuenow={point.sample/rate} aria-valuetext={`${(point.sample/rate).toFixed(2)} seconds`}
            className={active?.id === point.id ? 'caption-handle selected' : 'caption-handle'}
            style={{left:progress(point.sample)+'%', top:42+lanes[index]*28}} disabled={disabled}
            onFocus={() => setSelected(point.id)}
            onPointerDown={event => {setSelected(point.id);event.currentTarget.setPointerCapture(event.pointerId);}}
            onPointerMove={event => {
              if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
              const rect=event.currentTarget.parentElement!.getBoundingClientRect();
              move(point,length*(event.clientX-rect.left)/rect.width);
            }}
            onKeyDown={event => {
              const direction=event.key==='ArrowLeft'||event.key==='ArrowDown' ? -1
                : event.key==='ArrowRight'||event.key==='ArrowUp' ? 1 : 0;
              if (direction) {event.preventDefault();move(point,point.sample+direction*rate/10);}
            }}>{index+1}</button>)}
        </div>
      </div>
    </div>
    {!peaks && <p role="status">{unavailable ? 'Waveform unavailable. Listening and timing controls are still available.' : 'Reading waveform…'}</p>}
    <div className="narration-actions">
      <button type="button" className="button quiet" onClick={onTogglePlay}>{playingAudio ? 'Pause' : 'Play'}</button>
      {active && <button type="button" className="button quiet" onClick={() => onListen(active)}>Preview transition</button>}
      {active && <output aria-label="Selected boundary">Divider {points.indexOf(active)+1} · {(active.sample/rate).toFixed(2)} s</output>}
    </div>
    {active && <div className="caption-transition">
      <p><strong>Before</strong> {active.text}</p><p><strong>After</strong> {active.next}</p>
    </div>}
    {active && <details><summary>Keyboard and precision controls</summary>
      <p>Focus a divider and press an arrow key to move it by 0.1 seconds.</p>
      <label>Boundary time in seconds <input key={active.id+active.sample} type="number" step=".1"
        min={0} max={duration} defaultValue={sampleToSeconds(active.sample,rate)} disabled={disabled}
        onBlur={event => {
          const sample=secondsToSample(event.currentTarget.value,rate,length);
          if (sample !== null) move(active,sample);
          else event.currentTarget.value=sampleToSeconds(active.sample,rate);
        }} /></label>
      <div className="narration-actions">
        <button type="button" className="button quiet" disabled={disabled} onClick={() => move(active,active.sample-rate/10)}>0.1 s earlier</button>
        <button type="button" className="button quiet" disabled={disabled} onClick={() => move(active,active.sample+rate/10)}>0.1 s later</button>
      </div>
    </details>}
  </div>;
}