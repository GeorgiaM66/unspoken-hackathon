import { useEffect, useRef, useState, type RefObject } from 'react';
import { isKiroween } from './edition';
import { SeasonalGhost } from './SeasonalGhost';

type Phase = 'glitch' | 'interrupted' | 'horror' | 'reveal';
const hosted = import.meta.env.VITE_UNSPOKEN_HOSTED_JUDGE === '1';
const seenKey = 'unspoken.kiroween.playback.v1';
const assets = import.meta.glob(['./kiroween-media/glitch.wav', './kiroween-media/interstitial.mp4'], { eager: true, query: '?url', import: 'default' }) as Record<string, string>;
const glitch = assets['./kiroween-media/glitch.wav'];
const horror = assets['./kiroween-media/interstitial.mp4'];

function editionEnabled() {
  return isKiroween && !!glitch && !!horror && import.meta.env.VITE_KIROWEEN_DEMO_SUPPRESS !== '1' &&
    new URLSearchParams(location.search).get('demo') !== '1';
}

function claimSurprise() {
  if (!editionEnabled() || window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return false;
  try {
    if (localStorage.getItem(seenKey)) return false;
    localStorage.setItem(seenKey, '1');
    return true;
  } catch {
    return false;
  }
}

export function useKiroweenPlayback(film: RefObject<HTMLVideoElement | null>, eligible: boolean) {
  const [phase, setPhase] = useState<Phase>();
  const attempted = useRef(false);
  const pending = useRef(false);
  const sound = useRef<HTMLAudioElement | undefined>(undefined);
  const clip = useRef<HTMLVideoElement>(null);
  const clock = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  function stopMedia() {
    clearTimeout(clock.current);
    sound.current?.pause();
    clip.current?.pause();
  }

  useEffect(() => () => {
    clearTimeout(clock.current);
    sound.current?.pause();
  }, []);

  function continueFilm() {
    stopMedia();
    setPhase(undefined);
    requestAnimationFrame(() => void film.current?.play().catch(() => {}));
  }

  function cancelPlayback() {
    stopMedia();
    setPhase(undefined);
    film.current?.focus();
  }

  function onPlay() {
    if (phase || pending.current) {
      film.current?.pause();
      return true;
    }
    if (!eligible || attempted.current || !editionEnabled() ||
        window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return false;
    const video = film.current;
    if (!video || !glitch) return false;
    if (!hosted && !claimSurprise()) return false;
    attempted.current = true;
    video.pause();
    if (hosted) {
      pending.current = true;
      void fetch('/api/story-projects/kiroween/claim', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}',
        signal: AbortSignal.timeout(2500),
      }).then(async response => response.ok && (await response.json()).claimed === true)
        .catch(() => false).then(claimed => {
          pending.current = false;
          if (film.current !== video) return;
          if (claimed) playGlitch(video, glitch);
          else continueFilm();
        });
    } else {
      playGlitch(video, glitch);
    }
    return true;
  }

  function playGlitch(video: HTMLVideoElement, source: string) {
    setPhase('glitch');
    const cue = new Audio(source);
    cue.muted = video.muted;
    cue.volume = video.volume;
    sound.current = cue;
    void cue.play().catch(() => {});
    clock.current = setTimeout(() => {
      cue.pause();
      setPhase('interrupted');
    }, 900);
  }

  function retry() {
    const video = film.current;
    const interstitial = clip.current;
    if (phase !== 'interrupted' || !video || !interstitial) return continueFilm();
    interstitial.muted = video.muted;
    interstitial.volume = video.volume;
    setPhase('horror');
    clock.current = setTimeout(continueFilm, 7000);
    void interstitial.play().catch(continueFilm);
  }

  function reveal() {
    if (phase !== 'horror') return;
    stopMedia();
    setPhase('reveal');
    clock.current = setTimeout(continueFilm, 2000);
  }

  const overlay = phase && <aside className="kiroween-playback" aria-label="Playback options">
    <video ref={clip} hidden={phase !== 'horror'} playsInline preload="none" src={horror}
      aria-label="Kiroween interstitial" onPlaying={() => clearTimeout(clock.current)} onEnded={reveal} onError={continueFilm} />
    {phase === 'interrupted' && <div>
      <p role="status">This video couldn’t be played.</p>
      <button type="button" className="button primary" autoFocus onClick={retry}>Try again</button>
    </div>}
    {phase === 'reveal' && <div className="kiroween-friendly-reveal" role="status">
      <p>Haha. A little trick.</p><SeasonalGhost /><p>Now for the treat.</p>
    </div>}
    <button type="button" className="kiroween-skip" onClick={cancelPlayback}>Cancel</button>
  </aside>;

  return { phase, overlay, onPlay, showEditionNotice: eligible && editionEnabled() };
}

