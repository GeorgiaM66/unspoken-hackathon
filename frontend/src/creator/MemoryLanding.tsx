import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { useReducedMotion } from '../hooks/useReducedMotion';

import { isKiroween } from './edition';
import { SeasonalHero } from './SeasonalGhost';
import background from './memories/background.svg';
import coastalPortrait from './coastal-portrait.svg';
import { decorativeMemories, memories, memoryGallery } from './memories/library';
import './memory-landing.css';

const storySteps = [
  ['Gather your moments.', 'Bring the memories that matter.'],
  ['Find your story.', 'Let AI help you discover the narrative.'],
  ['Make it yours.', 'Shape it into a film that feels like you.'],
] as const;

const cycleMs = 1800;
const minimumVisible = 0.5;

type Props = { create: () => void; creating: boolean; error: string; storiesHref?: string };

function InvitationStrips({ tabVisible }: { tabVisible: boolean }) {
  const figure = useRef<HTMLDivElement>(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    if (!figure.current || typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver(([entry]) => setVisible(entry.isIntersecting));
    observer.observe(figure.current);
    return () => observer.disconnect();
  }, []);
  return <div ref={figure} className="memory-strips" aria-hidden="true" data-running={visible && tabVisible}>
    {[0, 2, 4].map(offset => <div className="memory-strip" key={offset}>
      <div className="memory-strip-track">
        {[0, 1].map(copy => <div className="memory-strip-reel" key={copy}>
          {Array.from({ length: 8 }, (_, index) => {
            const art = decorativeMemories[(index + offset) % decorativeMemories.length];
            return <img key={index} src={art} alt="" loading="lazy" />;
          })}
        </div>)}
      </div>
    </div>)}
  </div>;
}

function FilmShowcase() {
  const player = useRef<HTMLVideoElement>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [started, setStarted] = useState(false);
  const localPlayback = import.meta.env.VITE_UNSPOKEN_HOSTED_JUDGE === '1' && !unavailable;

  useEffect(() => {
    const video = player.current;
    if (!video) return;
    const observer = typeof IntersectionObserver === 'undefined' ? undefined : new IntersectionObserver(([entry]) => {
      if (document.fullscreenElement !== video && entry.intersectionRatio < 0.2 && !video.paused) video.pause();
    }, { threshold: 0.2 });
    const pauseHidden = () => { if (document.hidden && !video.paused) video.pause(); };
    observer?.observe(video);
    document.addEventListener('visibilitychange', pauseHidden);
    return () => {
      observer?.disconnect();
      document.removeEventListener('visibilitychange', pauseHidden);
      if (!video.paused) video.pause();
    };
  }, [localPlayback]);

  useEffect(() => {
    if (started) player.current?.focus({ preventScroll: true });
  }, [started]);

  function playFilm() {
    const video = player.current;
    if (!video) return;
    void video.play().then(
      () => setStarted(true),
      () => { if (player.current === video) setUnavailable(true); },
    );
  }

  return <section className="memory-showcase" aria-labelledby="memory-showcase-title">
    <div className="memory-width memory-showcase-inner">
      <div className="memory-showcase-copy">
        <h2 id="memory-showcase-title">Every story has <em>its own rhythm.</em></h2>
        <p>See how pacing, photos and titles come together in a finished story.</p>
        <div className="memory-film-details">
          <h3>Little pieces of Paris</h3>
          <p>A little bit of Paris, told through memories, music and animated titles.</p>
          <p className="memory-film-meta">15 sec · AI-generated narration</p>
          <a className="memory-text-action" href="#explore">Explore films <span aria-hidden="true">↗</span></a>
        </div>
      </div>
      <div className="memory-film-frame">
        {localPlayback && <video ref={player} src="/api/story-projects/showcase/c" controls={started} playsInline preload="none"
          tabIndex={started ? 0 : -1}
          aria-label="Little pieces of Paris showcase preview" onError={() => setUnavailable(true)} />}
        {(!localPlayback || !started) && <img src={coastalPortrait} alt="" loading="lazy" />}
        {localPlayback && !started && <button type="button" className="memory-film-play"
          onClick={playFilm} aria-label="Play Little pieces of Paris">
          <span><span aria-hidden="true">▶</span> Play film</span>
        </button>}
        {unavailable && <p>Film playback is temporarily unavailable.</p>}
      </div>
    </div>
  </section>;
}

export function MemoryLanding({ create, creating, error, storiesHref = '#stories' }: Props) {
  const [createSource, setCreateSource] = useState<'hero' | 'invitation' | 'footer'>('hero');
  function startStory(source: typeof createSource) {
    setCreateSource(source);
    create();
  }
  const [position, setPosition] = useState(0);
  const [cycle, setCycle] = useState(0);
  const [paused, setPaused] = useState(false);
  const [hovered, setHovered] = useState(false);
  const [keyboardFocus, setKeyboardFocus] = useState(false);
  const [inView, setInView] = useState(false);
  const [streamInView, setStreamInView] = useState(false);
  const [tabVisible, setTabVisible] = useState(() => !document.hidden);
  const remaining = useRef(cycleMs);
  const hero = useRef<HTMLElement>(null);
  const selector = useRef<HTMLElement>(null);
  const stream = useRef<HTMLElement>(null);
  const rail = useRef<HTMLDivElement>(null);
  const reduced = useReducedMotion();
  const running = !reduced && !paused && !hovered && !keyboardFocus && inView && !streamInView && tabVisible;
  const selected = position % memories.length;
  const round = Math.floor(position / memories.length);
  const collection = memories.map(item => ({ ...item, ...item.variants[round % item.variants.length] }));
  const memory = collection[selected];
  const sequence = [memory, collection[(selected + 2) % memories.length], collection[(selected + 4) % memories.length]];

  useEffect(() => {
    const chapter = selector.current;
    const next = rail.current;
    if (!chapter || !next || typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (entry.target === chapter) setInView(entry.intersectionRatio >= minimumVisible);
        if (entry.target === next) setStreamInView(entry.isIntersecting);
      }
    }, { threshold: [0, minimumVisible] });
    observer.observe(chapter);
    observer.observe(next);
    const updateVisibility = () => setTabVisible(!document.hidden);
    document.addEventListener('visibilitychange', updateVisibility);
    return () => {
      observer.disconnect();
      document.removeEventListener('visibilitychange', updateVisibility);
    };
  }, []);

  useEffect(() => {
    // A new cycle resets the clock even if the active category was selected again.
    remaining.current = cycleMs;
  }, [cycle]);

  useEffect(() => {
    if (!running) return;
    const deadline = performance.now() + remaining.current;
    let expired = false;
    const timer = window.setTimeout(() => {
      const bounds = selector.current?.getBoundingClientRect();
      const next = rail.current?.getBoundingClientRect();
      const visibleHeight = bounds ? Math.min(bounds.bottom, innerHeight) - Math.max(bounds.top, 0) : 0;
      // Scroll and tab visibility can change before their observer callbacks arrive.
      if (!bounds || visibleHeight < bounds.height * minimumVisible ||
          (next && next.top < innerHeight) || document.hidden) return;
      expired = true;
      setPosition(value => value + 1);
      setCycle(value => value + 1);
    }, remaining.current);
    return () => {
      window.clearTimeout(timer);
      if (!expired) remaining.current = Math.max(0, deadline - performance.now());
    };
  }, [cycle, running]);

  useEffect(() => {
    const section = stream.current;
    const stage = rail.current;
    if (!section || !stage || reduced) return;
    let frame = 0;
    function draw() {
      frame = 0;
      if (!section || !stage) return;
      const rect = section.getBoundingClientRect();
      const span = Math.max(1, rect.height - window.innerHeight);
      const progress = Math.max(0, Math.min(1, -rect.top / span));
      stage.style.setProperty('--stream-progress', String(progress));
    }
    function update() {
      if (!frame) frame = window.requestAnimationFrame(draw);
    }
    draw();
    window.addEventListener('scroll', update, { passive: true });
    window.addEventListener('resize', update);
    return () => {
      window.removeEventListener('scroll', update);
      window.removeEventListener('resize', update);
      if (frame) window.cancelAnimationFrame(frame);
      stage.style.removeProperty('--stream-progress');
    };
  }, [reduced]);

  return <div className="memory-landing">
    <section ref={hero} className="memory-hero" aria-labelledby="memory-title"
      onPointerMove={event => {
        if (reduced || event.pointerType !== 'mouse' || !hero.current) return;
        const bounds = hero.current.getBoundingClientRect();
        hero.current.style.setProperty('--pointer-x', `${(event.clientX - bounds.left - bounds.width / 2) / 34}px`);
        hero.current.style.setProperty('--pointer-y', `${(event.clientY - bounds.top - bounds.height / 2) / 35}px`);
      }}
      onPointerLeave={() => {
        hero.current?.style.removeProperty('--pointer-x');
        hero.current?.style.removeProperty('--pointer-y');
      }}>
      <img className="memory-backdrop" src={background} alt="" fetchPriority="high" />
      {isKiroween && <SeasonalHero />}
      <div className="memory-floats" aria-hidden="true">
        {memories.map((item, index) => <div key={item.label} className="memory-float" data-plane={index}>
          <img src={item.opening} alt="" />
        </div>)}
      </div>
      <div className="memory-hero-copy">
        <p className="memory-kicker"><span /> Memories in motion</p>
        <h1 id="memory-title">Stories you feel,<br /><em>but rarely tell.</em></h1>
        <p className="memory-lead">Turn your memories into stories worth sharing.</p>
        <button className="memory-button" onClick={() => startStory('hero')} disabled={creating}>
          {creating ? 'Creating your story…' : 'Create your story'} <span aria-hidden="true">↗</span>
        </button>
        {error && createSource === 'hero' && <p className="memory-error" role="alert">{error}</p>}
      </div>
      <a className="memory-scroll" href="#experience"><span aria-hidden="true">↓</span> Scroll to remember</a>
    </section>

    <section ref={selector} className="memory-selector" id="experience" aria-labelledby="memory-selector-title"
      style={{ '--memory-ambient': memory.tone, '--memory-cycle': `${cycleMs}ms` } as CSSProperties}>
      <div className="memory-width memory-selector-inner">
        <div className="memory-selector-copy">
          <h2 id="memory-selector-title">What do you <em>remember?</em></h2>
          <p className="memory-line" key={memory.label}>{memory.line}</p>
          <div className="memory-options" role="group" aria-label="Memory categories"
            onPointerEnter={event => { if (event.pointerType === 'mouse') setHovered(true); }}
            onPointerLeave={() => setHovered(false)}
            onFocus={event => setKeyboardFocus(event.target.matches(':focus-visible'))}
            onKeyDown={() => setKeyboardFocus(true)}
            onPointerDown={() => setKeyboardFocus(false)}
            onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setKeyboardFocus(false); }}>
            {memories.map((item, i) => <button type="button" key={item.label} aria-pressed={selected === i}
              onClick={() => {
                setPosition(value => value - value % memories.length + i);
                setCycle(value => value + 1);
              }}>
              {item.label}
              {i === selected && !reduced && <span key={cycle} className="memory-cycle-progress"
                data-running={running} aria-hidden="true" />}
            </button>)}
            {!reduced && <button type="button" className="memory-cycle-toggle"
              aria-label={paused ? 'Resume memory rotation' : 'Pause memory rotation'}
              onClick={() => setPaused(value => !value)}>{paused ? 'Resume' : 'Pause'}</button>}
          </div>
        </div>
        <div className="memory-feature" aria-label={memory.alt} role="img">
          {memoryGallery.map(item => <img key={item.art} src={item.art} alt="" loading="lazy"
            data-selected={item.art === memory.art} />)}
          <span className="memory-feature-label" aria-hidden="true">{memory.label}</span>
        </div>
      </div>
    </section>

    <section ref={stream} className="memory-stream" aria-labelledby="memory-stream-title">
      <div className="memory-stream-sticky">
        <div ref={rail} className="memory-width memory-stream-inner">
          <h2 id="memory-stream-title">From moments <em>to story.</em></h2>
          <div className="memory-rail" aria-hidden="true">
            <div className="memory-plane" data-position="0">
              <div className="memory-gather">
                {sequence.map(item => <img key={item.label} src={item.art} alt="" loading="lazy" />)}
                <span className="memory-gather-note">Things I remember</span>
              </div>
            </div>
            <div className="memory-plane" data-position="1">
              <div className="memory-board">
                {sequence.map((item, index) => <div key={item.label}>
                  <img src={item.art} alt="" loading="lazy" /><span>0{index + 1}</span>
                </div>)}
              </div>
            </div>
            <div className="memory-plane" data-position="2">
              <div className="memory-mini-studio">
                <div className="memory-mini-preview">
                  <div className="memory-finished">
                    <img src={memory.art} alt="" loading="lazy" />
                    <span>What stays<br /><em>with me.</em></span>
                  </div>
                </div>
                <div className="memory-mini-controls">
                  <span>▶ Play</span><span>↓ Export</span><span>↗ Share film</span>
                </div>
                <div className="memory-mini-timeline">
                  {sequence.map(item => <img key={item.label} src={item.art} alt="" loading="lazy" />)}
                </div>
              </div>
            </div>
          </div>
          <ol className="memory-steps">
            {storySteps.map(([title, line]) => <li key={title}><h3>{title}</h3><p>{line}</p></li>)}
          </ol>
        </div>
      </div>
    </section>

    <FilmShowcase />
    <section className="memory-invitation" aria-labelledby="memory-invitation-title">
      <InvitationStrips tabVisible={tabVisible} />
      <div className="memory-width memory-invitation-inner">
        <div>
          <p className="memory-kicker">Your story starts here</p>
          <h2 id="memory-invitation-title"><span className="memory-invitation-line">Some moments</span>{' '}deserve{' '}
            <em>more <span className="memory-invitation-line">than a <span className="memory-camera-roll">camera roll.</span></span></em>
          </h2>
          <p>You lived it. Let's tell it.</p>
          <button type="button" className="memory-button" onClick={() => startStory('invitation')} disabled={creating}>
            {creating ? 'Creating your story…' : 'Create your story'} <span aria-hidden="true">↗</span>
          </button>
          {error && createSource === 'invitation' && <p className="memory-error" role="alert">{error}</p>}
        </div>
      </div>
    </section>
    <footer className="memory-footer memory-width"><span className="wordmark">Unspoken</span>
      <span>Stories you feel, but rarely tell.</span>
      <nav aria-label="Footer navigation">
        <a href="#explore">Explore films</a>
        <a href={storiesHref}>My stories</a>
        <button type="button" onClick={() => startStory('footer')} disabled={creating}>Create a story <span aria-hidden="true">↗</span></button>
      </nav>
      {error && createSource === 'footer' && <p className="memory-footer-error" role="alert">{error}</p>}
    </footer>
  </div>;
}
