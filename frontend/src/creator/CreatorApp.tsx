import { useEffect, useRef, useState } from 'react';
import { cuts, frameRate, media, photo, sampleVideo, scenes, timecode } from './fixtures';
import { MemoryLanding } from './MemoryLanding';
import { edition, isKiroween } from './edition';
import { SeasonalGhost } from './SeasonalGhost';
import { listStories, manageStory, StoryCreation, storyRequest, type SavedStory } from './StoryCreation';

type Screen = 'home' | 'explore' | 'stories' | 'media' | 'workspace' | `create/${string}`;
type Project = { id: number; title: string; selected: string[] };
const sample: Project = { id: 1, title: 'Postcards from Paris', selected: [] };

function currentScreen(): Screen {
  const route = window.location.hash.slice(1);
  if (/^create\/[a-f0-9]{32}(?:\/film)?$/.test(route)) return route as `create/${string}`;
  return route === 'stories' || route === 'explore' || route === 'media' || route === 'workspace' ? route : 'home';
}

function Header({ screen, onCreate, pending, storiesHref = '#stories' }: {
  screen: Screen; onCreate: () => void; pending: boolean; storiesHref?: string;
}) {
  return <header className={screen === 'home' ? 'site-header product-nav over-hero memory-nav' : 'site-header product-nav'}>
    <a className="wordmark" href="#home" aria-label="Unspoken home"><span className="brand-mark" aria-hidden="true" />Unspoken
      {isKiroween && <span className="kiroween-edition-label"><SeasonalGhost />Kiroween Edition</span>}
    </a>
    <nav aria-label="Main navigation">
      <a href="#home" aria-current={screen === 'home' ? 'page' : undefined}>Home</a>
      <a href="#explore" aria-current={screen === 'explore' ? 'page' : undefined}>Explore films</a>
      <a href={storiesHref} aria-current={screen === 'stories' ? 'page' : undefined}>My stories</a>
      <button className="button primary nav-create" type="button" onClick={onCreate} disabled={pending}
        aria-current={screen.startsWith('create/') ? 'page' : undefined}>Create a story</button>
    </nav>
  </header>;
}

function Explore({ onCreate, pending }: { onCreate: () => void; pending: boolean }) {
  const playing = useRef<HTMLVideoElement>(null);
  const [unavailable, setUnavailable] = useState<string[]>([]);
  const hosted = import.meta.env.VITE_UNSPOKEN_HOSTED_JUDGE === '1';
  const playbackEnabled = hosted || import.meta.env.DEV;
  useEffect(() => () => playing.current?.pause(), []);
  const films = [
    { id: 'c', title: 'A different look at Paris', description: 'Experimental typography and editorial treatment. Face The Facts accompanies the same Paris memories.' },
    { id: 'a', title: 'An energetic edit', description: 'Face The Facts gives these memories a stronger rhythmic pulse.' },
    { id: 'b', title: 'A softer edit', description: 'Mixed Signals gives the same memories more room to breathe.' },
  ];
  return <section className="container inner-page product-page explore-page">
    <div className="page-heading"><div><p className="eyebrow">Curated showcase</p><h1>Explore films</h1>
      <p>The same memories can feel different with a new soundtrack, a different cut, or a title inspired by a reference.</p></div></div>
    <div className="showcase-grid">{films.map((film, index) => <article className="story-card" key={film.id}>
      <div className="story-card-text">
        <header className="showcase-card-header">
          <div className="showcase-feature-label"><p className="eyebrow">{index === 0 ? "Featured experiment" : "Curated music comparison"}</p></div>
          <h2>{film.title}</h2><p>{film.description}{import.meta.env.VITE_UNSPOKEN_HOSTED_JUDGE === '1' && ' AI-generated narration.'}</p>
        </header>
        {playbackEnabled && !unavailable.includes(film.id) && <video controls playsInline preload="metadata"
          aria-label={film.title} src={hosted
            ? `/api/story-projects/showcase/${film.id}` : `/__local-showcase/${film.id}.mp4`}
          onError={() => setUnavailable(items => [...items, film.id])}
          onPlay={event => {
            if (playing.current !== event.currentTarget) playing.current?.pause();
            playing.current = event.currentTarget;
          }} />}
        {(!playbackEnabled || unavailable.includes(film.id)) && <p>Playback is unavailable here.</p>}
      </div>
    </article>)}</div>
    <details className="edit-panel showcase-reference-evidence">
      <summary>How Creator adapts reference rhythm</summary>
      <p>Creator can analyze an uploaded reference for editing rhythm and adapt the pace to your selected memories.</p>
      <p>In a controlled 14-second comparison, the faster reference produced eight shots and the slower reference produced five. The Paris films above are curated. Their typography and transitions include editorial choices.</p>
    </details>
    <button type="button" className="button primary" onClick={onCreate} disabled={pending}>Create your own story</button>
  </section>;
}

function ProjectMenu({ project, refresh }: { project: SavedStory; refresh: () => Promise<void> }) {
  const [action, setAction] = useState<'rename' | 'delete'>();
  const [title, setTitle] = useState(project.title);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function save() {
    if (!action || busy) return;
    setBusy(true);
    setError('');
    try {
      await manageStory(project.project_id, action, action === 'rename' ? { title } : { confirmed: true });
      setAction(undefined);
      await refresh();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Project change failed.');
    } finally {
      setBusy(false);
    }
  }
  return <details>
    <summary aria-label={`Project options for ${project.title}`}>⋯</summary>
    {!action && <div className="actions">
      <button type="button" onClick={() => { setTitle(project.title); setAction('rename'); }}>Rename project</button>
      <button type="button" onClick={() => setAction('delete')}>Delete project</button>
    </div>}
    {action === 'rename' && <label>Project title <input value={title} maxLength={72} disabled={busy}
      onChange={(event) => setTitle(event.target.value)} /></label>}
    {action === 'delete' && <p>Remove this project from My stories? Its saved data will be retained locally.</p>}
    {action && <div className="actions">
      <button type="button" disabled={busy || (action === 'rename' && !title.trim())} onClick={() => void save()}>
        {action === 'rename' ? 'Save title' : 'Confirm deletion'}
      </button>
      <button type="button" disabled={busy} onClick={() => { setError(''); setAction(undefined); }}>Cancel</button>
    </div>}
    {error && <p role="alert">{error}</p>}
  </details>;
}

function Library({ onNew, pending, error, resume }: {
  onNew: () => void; pending: boolean; error: string; resume: string | null;
}) {
  const [saved, setSaved] = useState<SavedStory[]>();
  const [loadError, setLoadError] = useState('');
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    function refresh() {
      listStories().then(projects => {
        if (!active) return;
        setSaved(projects.filter(project => !project.empty_shell));
        if (projects.some(project => project.status === 'Creating film')) timer = setTimeout(refresh, 2000);
      }).catch((failure: Error) => { if (active) setLoadError(failure.message); });
    }
    refresh();
    return () => { active = false; clearTimeout(timer); };
  }, []);
  const last = saved?.find((project) => project.project_id === resume) ?? saved?.[0];
  return <section className="container inner-page product-page">
    <div className="page-heading"><div><p className="eyebrow">Your library</p><h1>My stories</h1>
      <p>Pick up a story or start a new local draft.</p></div>
      <button className="button primary" disabled={pending} onClick={onNew}>
        <span aria-hidden="true">+</span> {pending ? 'Creating story…' : 'New story'}
      </button>
    </div>
    {error && <p role="alert">{error}</p>}
    <div className="actions">
      {last && <a className="button quiet" href={`#create/${last.project_id}`}>Resume last story</a>}
    </div>
    <h2>Saved projects</h2>
    {loadError ? <p role="alert">{loadError}</p> : !saved ? <p>Loading saved stories…</p>
      : saved.length === 0 && <p>No saved projects yet.</p>}
      <div className="library-grid saved-project-grid">
      {saved?.map(project => {
        const route = `#create/${project.project_id}`;
        const photos = project.photo_count;
        const videos = project.video_count ?? 0;
        return <article className="story-card" key={project.project_id}>
          {project.current_film_id && project.preview_path && <a className="saved-film-preview" href={`${route}/film`} aria-label={`Watch ${project.title}`}>
            <img src={project.preview_path} alt="" loading="lazy" />
          </a>}
          <div className="story-card-text">
            <p className="eyebrow">{project.status}</p>
            <h3>{project.title}</h3>
            <p>{photos} {photos === 1 ? 'photo' : 'photos'} · {videos} {videos === 1 ? 'video' : 'videos'}
              {project.story_approved && ' · Story approved'}</p>
            {project.revision !== undefined && <details><summary>Project details</summary><p>Revision {project.revision}</p></details>}
            <a className="button quiet" href={project.current_film_id ? `${route}/film` : route}>
              {project.current_film_id ? 'Watch film' : 'Continue editing'} <span aria-hidden="true">↗</span>
            </a>
            {!!project.historical_films?.length && <details>
              <summary>Previous verified films</summary>
              <ul>{project.historical_films.map(film => <li key={film.job_id}>
                <a href={`/api/story-projects/${project.project_id}/mixed/history/${film.job_id}`}>Watch revision {film.revision}</a>
              </li>)}</ul>
            </details>}
            <ProjectMenu project={project} refresh={async () => setSaved((await listStories()).filter(project => !project.empty_shell))} />
          </div>
        </article>;
      })}
    </div>
  </section>;
}

function Gallery({ project, toggle, clear }: { project: Project; toggle: (id: string) => void; clear: () => void }) {
  const [view, setView] = useState<'cinema' | 'files'>('cinema');
  const strip = useRef<HTMLDivElement>(null);
  return <section className="container inner-page gallery-page">
    <a className="breadcrumb" href="#stories">← My stories</a>
    <div className="page-heading"><div><p className="eyebrow">{project.title}</p><h1>Media gallery</h1>
      <p>{import.meta.env.DEV ? 'Choose from the sample stills.' : 'Sample media use an illustrated preview.'} Your selection stays with this draft as you switch views.</p></div>
      <div className="segmented" aria-label="Gallery view">
        <button aria-pressed={view === 'cinema'} onClick={() => setView('cinema')}>Cinema</button>
        <button aria-pressed={view === 'files'} onClick={() => setView('files')}>Files</button>
      </div>
    </div>
    {view === 'cinema' && <div className="strip-actions" aria-label="Scroll the filmstrip">
      <button className="icon-button" aria-label="Previous photos" onClick={() => strip.current?.scrollBy({ left: -450 })}>←</button>
      <button className="icon-button" aria-label="Next photos" onClick={() => strip.current?.scrollBy({ left: 450 })}>→</button>
    </div>}
    <div ref={strip} className={view === 'cinema' ? 'filmstrip' : 'files-list'} aria-label="Sample media">
      {media.map((item) => {
        const selected = project.selected.includes(item.id);
        return <button className="media-item" key={item.id} aria-pressed={selected} onClick={() => toggle(item.id)}>
          <img src={photo(item.id)} alt="" loading="lazy" />
          <span className="media-title">{item.title}</span><span className="media-kind">{item.kind}</span>
          <span className="selection-mark" aria-hidden="true">{selected ? '✓' : '+'}</span>
        </button>;
      })}
    </div>
    <div className="gallery-footer">
      <p role="status"><strong>{project.selected.length}</strong> selected {project.selected.length === 1 ? 'item' : 'items'}</p>
      <div className="actions"><button className="button quiet" onClick={clear} disabled={!project.selected.length}>Clear selection</button>
        <a className="button primary" href="#workspace">Open workspace <span aria-hidden="true">↗</span></a></div>
    </div>
  </section>;
}

function Workspace({ project }: { project: Project }) {
  const player = useRef<HTMLVideoElement>(null);
  const [frame, setFrame] = useState(0);
  const [unavailable, setUnavailable] = useState(false);
  const selectedScene = scenes.findIndex(({ start, end }) => frame >= start && frame < end);
  const seek = (start: number) => {
    if (player.current) player.current.currentTime = start / frameRate;
    setFrame(start);
  };

  return <section className="container inner-page workspace-page">
    <a href="#stories" className="breadcrumb">← My stories</a>
    <div className="page-heading"><div><p className="eyebrow">Story workspace</p><h1>{project.title}</h1>
      <p>Paris V4 · 17 scenes · 13.9 seconds · Local sample</p></div>
      <a className="button quiet" href="#media">Media gallery <span aria-hidden="true">↗</span></a>
    </div>
    <div className="editor-grid">
      <nav className="scene-panel" aria-label="Scene navigation"><h2>Scenes</h2>
        <ol>{scenes.map((scene, index) => <li key={scene.start}>
          <button aria-current={selectedScene === index ? 'true' : undefined}
                  onClick={() => seek(scene.start)}>
            <span className="scene-index">{String(index + 1).padStart(2, '0')}</span>
            <span>{scene.title}<small>{timecode(scene.start)}</small></span>
          </button>
        </li>)}</ol>
      </nav>
      <div className="video-stage">
        <div className="video-frame">
          {import.meta.env.DEV && <video ref={player} src={sampleVideo} poster={photo('finale')} controls playsInline preload="metadata"
                 aria-label="Paris sample video" onError={() => setUnavailable(true)}
                 onTimeUpdate={(event) => setFrame(Math.floor(event.currentTarget.currentTime * frameRate + 0.00001))} />}

        </div>
        <div className="video-meta"><span>Sample preview</span><span>{timecode(Math.min(frame, cuts[cuts.length - 1]))}</span></div>
        {unavailable && <p role="status">Local V4 preview unavailable. Start or restart the local Creator story service.</p>}
      </div>
      <aside className="edit-panel">
        <h2>Read-only sample</h2>
        <p>The titles are part of this video. Scene buttons seek to the verified V4 boundaries.</p>
        {!import.meta.env.DEV && <p>This sample is available only in local development.</p>}
      </aside>
    </div>
  </section>;
}

const protectedCreator = '/creator/';
const protectedStories = '/creator/#stories';

function PublicShowcase() {
  const [screen, setScreen] = useState(currentScreen);
  const main = useRef<HTMLElement>(null);
  const create = () => window.location.assign(protectedCreator);
  useEffect(() => {
    function update() {
      const next = currentScreen();
      if (next !== 'home' && next !== 'explore') {
        window.location.replace(protectedCreator + window.location.hash);
        return;
      }
      setScreen(next);
    }
    update();
    window.addEventListener('hashchange', update);
    return () => window.removeEventListener('hashchange', update);
  }, []);
  useEffect(() => {
    if (screen === 'explore') {
      window.scrollTo(0, 0);
      main.current?.focus({ preventScroll: true });
    } else if (screen === 'home' && window.location.hash !== '#experience') {
      window.scrollTo(0, 0);
    }
  }, [screen]);
  if (screen !== 'home' && screen !== 'explore') return null;
  return <div data-edition={edition}>
    <a className="skip-link" href="#main-content" onClick={(event) => {
      event.preventDefault();
      main.current?.focus();
    }}>Skip to content</a>
    <Header screen={screen} onCreate={create} pending={false} storiesHref={protectedStories} />
    <main ref={main} id="main-content" tabIndex={-1}>
      {screen === 'home' && <MemoryLanding create={create} creating={false} error="" storiesHref={protectedStories} />}
      {screen === 'explore' && <Explore onCreate={create} pending={false} />}
    </main>
  </div>;
}

export function CreatorApp() {
  if (import.meta.env.VITE_UNSPOKEN_PUBLIC_SHOWCASE === '1' && window.location.pathname === '/') {
    return <PublicShowcase />;
  }
  return <ProtectedCreatorApp />;
}

function ProtectedCreatorApp() {
  const [screen, setScreen] = useState<Screen>(currentScreen);
  const [project, setProject] = useState(sample);
  const [lastStory, setLastStory] = useState(() => window.localStorage.getItem('unspoken-last-story'));
  const [creating, setCreating] = useState(false);
  const [creationError, setCreationError] = useState('');
  const [unsaved, setUnsaved] = useState(false);
  const main = useRef<HTMLElement>(null);
  const allowedNavigation = useRef<Screen>(null);
  const creatingRef = useRef(false);
  const [location, setLocation] = useState(() => window.location.hash);
  const explicit = useRef<string | null>(null);
  const scrollPositions = useRef(new Map<string, number>());
  const activeLocation = useRef(location);
  const restoreTop = useRef(0);
  const scrollToExperience = useRef(location === "#experience");

  useEffect(() => {
    const previous = window.history.scrollRestoration;
    window.history.scrollRestoration = 'manual';
    const remember = () => {
      if (window.location.hash === activeLocation.current) scrollPositions.current.set(activeLocation.current, window.scrollY);
    };
    window.addEventListener('scroll', remember, { passive: true });
    return () => {
      window.history.scrollRestoration = previous;
      window.removeEventListener('scroll', remember);
    };
  }, []);

  useEffect(() => {
    const update = () => {
      const destination = currentScreen();
      if (screen.startsWith('create/') && screen !== destination && unsaved && allowedNavigation.current !== destination &&
          !window.confirm('Leave this project and discard unsaved changes?')) {
        window.history.replaceState(null, '', activeLocation.current);
        explicit.current = null;
        return;
      }
      const hash = window.location.hash;
      scrollToExperience.current = hash === '#experience'
        && (explicit.current === hash || !scrollPositions.current.has(hash));
      restoreTop.current = (explicit.current === hash || allowedNavigation.current === destination)
        ? 0 : scrollPositions.current.get(hash) ?? 0;
      allowedNavigation.current = null;
      explicit.current = null;
      activeLocation.current = hash;
      setLocation(hash);
      setScreen(destination);
    };
    window.addEventListener('hashchange', update);
    return () => window.removeEventListener('hashchange', update);
  }, [screen, unsaved]);

  useEffect(() => {
    if (!unsaved) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = true; };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [unsaved]);

  useEffect(() => {
    if (screen.startsWith('create/')) {
      const id = screen.split("/")[1];
      setLastStory(id);
      window.localStorage.setItem('unspoken-last-story', id);
    }
    if (screen === 'home' && scrollToExperience.current) {
      document.getElementById('experience')?.scrollIntoView();
      return;
    }
    const top = restoreTop.current;
    window.scrollTo(0, top);
    if (screen !== 'home') main.current?.focus({ preventScroll: true });
    if (!top || window.scrollY >= top || !main.current || typeof ResizeObserver === 'undefined') return;
    // A restored Library entry may need to wait for its saved cards to load.
    const resize = new ResizeObserver(() => {
      if (document.documentElement.scrollHeight - window.innerHeight >= top) {
        window.scrollTo(0, top);
        resize.disconnect();
      }
    });
    resize.observe(main.current);
    const timer = window.setTimeout(() => resize.disconnect(), 800);
    return () => { resize.disconnect(); window.clearTimeout(timer); };
  }, [screen, location]);

  async function createStory() {
    if (creatingRef.current) return;
    if (screen.startsWith('create/') && unsaved && !window.confirm('Leave this project and discard unsaved changes?')) return;
    creatingRef.current = true;
    setCreating(true);
    setCreationError('');
    try {
      const created = await storyRequest('', {});
      const next = `create/${created.project_id}` as const;
      allowedNavigation.current = next;
      window.location.hash = next;
    } catch (failure) {
      setCreationError(failure instanceof Error ? failure.message : 'Could not create the story.');
    } finally {
      creatingRef.current = false;
      setCreating(false);
    }
  }

  function rememberInternalNavigation(event: React.MouseEvent<HTMLDivElement>) {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    const href = (event.target as Element).closest('a')?.getAttribute('href');
    if (!href?.startsWith('#') || href === '#main-content') return;
    scrollPositions.current.set(activeLocation.current, window.scrollY);
    explicit.current = href;
    if (href === location && href !== '#experience') { explicit.current = null; window.scrollTo(0, 0); }
  }

  return <div data-edition={edition} onClick={rememberInternalNavigation}>
    <a className="skip-link" href="#main-content" onClick={(event) => {
      event.preventDefault();
      main.current?.focus();
    }}>Skip to content</a>
    <Header screen={screen} onCreate={() => void createStory()} pending={creating} />
    <main ref={main} id="main-content" tabIndex={-1}>
      {screen !== 'home' && screen !== 'stories' && creationError && <p className="container" role="alert">{creationError}</p>}
      {screen === 'home' && <MemoryLanding create={() => void createStory()} creating={creating} error={creationError} />}
      {screen === 'explore' && <Explore onCreate={() => void createStory()} pending={creating} />}
      {screen === 'stories' && <Library onNew={() => void createStory()} pending={creating} error={creationError} resume={lastStory} />}
      {screen.startsWith('create/') && <StoryCreation key={screen} projectId={screen.split('/')[1]}
        initialKeep={screen.endsWith('/film')} onDirtyChange={setUnsaved} />}
      {screen === 'media' && <Gallery project={project}
        toggle={(id) => setProject((item) => ({ ...item, selected: item.selected.includes(id)
          ? item.selected.filter((selected) => selected !== id) : [...item.selected, id] }))}
        clear={() => setProject((item) => ({ ...item, selected: [] }))} />}
      {screen === 'workspace' && <Workspace project={project} />}
    </main>
  </div>;
}
