import { fileSize, mediaDuration } from './mediaFormat';
import { useEffect, useRef, useState } from 'react';

export type Media = { asset_id: string; kind: 'photo' | 'video'; name: string; bytes?: number; source_end?: string };
export type DurationLimit = 'auto' | '15' | '30' | '60';
export type Editing = { excerpt_start?: number; ending_asset?: string; ending_start?: number; base_job?: string; shot_index?: number; shot_asset?: string; shot_start?: number; music_volume?: number; voice_volume?: number; caption_update?: boolean };
export type FilmVersion = {
  job_id: string; version: number; created_at?: string | null; frames?: number | null;
  soundtrack?: string; voiceover?: string; can_edit_timing?: boolean; rendered_alignment?: string | null; changes?: string[];
};
export type Collection = { version: number; revision: number; assets: Media[]; approval: string | null; selected_asset_ids?: string[]; used_asset_ids?: string[]; voiceover?: boolean; voice_mode?: string; duration_limit?: DurationLimit | null; duration_frames?: number | null; transitions?: boolean | null; editing?: Editing; analysed_asset_ids?: string[]; withdrawn_observation_ids?: string[]; failed_analysis_asset_ids?: string[]; current_film?: string | null; film_history?: FilmVersion[]; history: { job_id: string; revision: number }[] };
type UploadItem = { id: number; file: File; replacing?: string; status: "queued" | "uploading" | "failed"; error?: string };
type Requester = <T>(path: string, body?: object, uploadHeaders?: Record<string, string>) => Promise<T>;

export function MixedMedia({ projectId, revision, request, onChange, visionAvailable = false, previewOnly = false, hostedVision = false, onUploadState }: {
  projectId: string; revision: number; request: Requester; onChange: (state: Collection) => void; visionAvailable?: boolean; previewOnly?: boolean; hostedVision?: boolean; onUploadState?: (busy: boolean, failures: boolean) => void;
}) {
  const route = `/${projectId}/mixed`;
  const [state, setState] = useState<Collection>();
  const picker = useRef<HTMLInputElement>(null);
  const replacementTarget = useRef<string | undefined>(undefined);
  const serial = useRef(0);
  const uploading = useRef(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const [uploads, setUploads] = useState<UploadItem[]>([]);
  const inProgress = uploads.filter(item => item.status !== 'failed').length;
  const [progress, setProgress] = useState('');
  const [visionMessage, setVisionMessage] = useState('');
  const [batch, setBatch] = useState<{total:number; saved:number; failed:number; active:boolean; replacing:boolean}>();
  const [error, setError] = useState('');
  const dialog = useRef<HTMLDialogElement>(null);
  const [preview, setPreview] = useState<Media>();
  const [details, setDetails] = useState(false);
  const [opened, setOpened] = useState<string>();
  const [selected, setSelected] = useState<string[]>([]);
  const [visionBatches, setVisionBatches] = useState<{number: number; photos: number; frames: number; status: string}[]>();
  const [review, setReview] = useState<{request_sha256: string; input_token_estimate:number; completion_cap:number; attempt_status:string; dispatch_enabled?:boolean; batchNumber?: number; derivatives: {asset_id:string; source_time:string|null; preview:string}[]}>();
  const selection = state?.assets.filter(asset => selected.includes(asset.asset_id)) ?? [];
  useEffect(() => { setReview(undefined); setVisionBatches(undefined); }, [revision, state?.version, selected]);
  const filmSelected = state?.selected_asset_ids ?? state?.assets.map(asset => asset.asset_id) ?? [];
  const selecting = useRef(false);
  const [savingSelection, setSavingSelection] = useState(false);
  const [selectionFeedback, setSelectionFeedback] = useState('');
  const [unsavedSelection, setUnsavedSelection] = useState<string[]>();
  async function selectForFilm(selected: string[]) {
    if (!state || selecting.current || uploading.current || progress) return;
    selecting.current = true;
    setSavingSelection(true);
    setSelectionFeedback('Saving selection…');
    setError('');
    try {
      accept(await request<Collection>(`${route}/selection`, {revision, version: state.version, selected}));
      setUnsavedSelection(undefined);
      setSelectionFeedback('Selection saved.');
    } catch {
      setUnsavedSelection(selected);
      setSelectionFeedback('Your selection could not be saved. The checkboxes show the last loaded selection.');
    } finally {
      selecting.current = false;
      setSavingSelection(false);
    }
  }

  async function reviewObservation(asset_id: string, confirmed: boolean) {
    if (!state || selecting.current || uploading.current || progress) return;
    selecting.current = true;
    setSavingSelection(true);
    setError('');
    try {
      accept(await request<Collection>(`${route}/review-observation`, {revision, version: state.version, asset_id, confirmed}));
    } catch {
      setError('The observation choice could not be saved. Reload this project before trying again.');
    } finally {
      selecting.current = false;
      setSavingSelection(false);
    }
  }
  async function loadVisionBatches() {
    if (uploading.current || progress) return;
    setError('');
    setProgress('Preparing reviews for the selected memories…');
    try {
      const result = await request<{batches: NonNullable<typeof visionBatches>}>(`${route}/vision/prepare`, {revision});
      setVisionBatches(result.batches);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Could not prepare visual reviews.');
    } finally { setProgress(''); }
  }
  async function analyse(confirmed: boolean, batchNumber = review?.batchNumber) {
    if (uploading.current || progress || (!hostedVision && !selection.length) || (confirmed && !review)) return;
    setError('');
    setVisionMessage('');
    setProgress(confirmed ? 'Looking at your selected media…' : 'Preparing images for your review…');
    try {
      const fields = hostedVision ? {revision, batch: batchNumber} : {revision, assets: selection.map(({asset_id, kind}) => kind === 'video'
        ? {asset_id, timestamp: '0'} : {asset_id})};
      if (confirmed && review) {
        accept(await request<Collection>(`${route}/vision/analyse`, {...fields, reviewed_sha256: review.request_sha256, confirmed:true}));
        setSelected([]);
        setVisionMessage(hostedVision ? 'Visual analysis saved for this batch.' : 'Visual analysis saved for the selected files.');
      } else {
        const prepared = await request<NonNullable<typeof review>>(`${route}/vision/prepare`,fields);
        setReview({...prepared, batchNumber});
        setVisionMessage('Image previews are ready for review.');
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Could not review visual details.');
    } finally { setProgress(''); }
  }
  function openPreview(media: Media) {
    setPreview(media);
    dialog.current?.showModal();
  }
  function accept(next: Collection) {
    setState(next);
    onChange(next);
  }
  useEffect(() => {
    let current = true;
    void request<Collection>(route).then(next => { if (current) accept(next); })
      .catch(error => { if (current) setError(error.message); });
    return () => { current = false; };
  }, [route, revision]);
  function chooseFiles(replacing?: string) {
    replacementTarget.current = replacing;
    if (picker.current) {
      picker.current.multiple = !replacing;
      picker.current.click();
    }
  }

  async function upload(items: UploadItem[], refresh = false) {
    if (!state || uploading.current || progress || !items.length) return;
    uploading.current = true;
    onUploadState?.(true, uploads.some(item => item.status === 'failed'));
    setUploads(previous => [...previous.filter(item => !items.some(next => next.id === item.id)), ...items]);
    const counts = {total:items.length,saved:0,failed:0,active:true,replacing:!!items[0].replacing};
    const updateBatch = () => { if (mounted.current) setBatch({...counts}); };
    updateBatch();
    let current = state;
    const fail = (item: UploadItem, message: string) => {
      counts.failed++;
      updateBatch();
      setUploads(previous => previous.map(row => row.id === item.id ? { ...row, status: 'failed', error: message } : row));
    };
    try {
      if (refresh) {
        current = await request<Collection>(route);
        accept(current);
      }
      for (const item of items) {
        if (!mounted.current) break;
        const {file, replacing} = item;
        setUploads(previous => previous.map(row => row.id === item.id ? {...row, status:'uploading'} : row));
        const photo = /\.(jpg|jpeg|png)$/i.test(file.name);
        const video = /\.(mp4|mov)$/i.test(file.name);
        const remaining = current.assets.filter(asset => asset.asset_id !== replacing);
        if ((!photo && !video) || !file.size || file.size > (photo ? 25_000_000 : 200_000_000)) {
          fail(item, `${fileSize(file.size)}. Use JPG or PNG up to 25 MB, or MP4 or MOV up to 200 MB.`);
          continue;
        }
        if (remaining.length >= 25 || remaining.reduce((sum, asset) => sum + (asset.bytes ?? 0), file.size) > 1_000_000_000) {
          fail(item, 'This file would exceed 25 assets or 1 GB.');
          continue;
        }
        try {
          current = await request<Collection>(`${route}/upload`,file,{
            'X-Project-Revision': String(revision), 'X-Media-Version': String(current.version),
            'X-Media-Name': encodeURIComponent(file.name),
            ...(replacing ? { 'X-Replace-Asset': replacing } : {}),
          });
          if (!mounted.current) break;
          accept(current);
          counts.saved++;
          updateBatch();
          setUploads(previous => previous.filter(row => row.id !== item.id));
        } catch (failure) {
          if (mounted.current) fail(item, failure instanceof Error ? failure.message : 'Could not upload this file.');
        }
      }
    } catch (failure) {
      for (const item of items) if (mounted.current) fail(item, failure instanceof Error ? failure.message : 'Could not reload the collection.');
    } finally {
      uploading.current = false;
      counts.active=false;
      updateBatch();
    }
  }

  useEffect(() => {
    onUploadState?.(inProgress > 0, uploads.some(item => item.status === 'failed'));
  }, [inProgress, uploads, onUploadState]);
  useEffect(() => () => onUploadState?.(false, false), [onUploadState]);

  function selectFiles(files: File[]) {
    const replacing = replacementTarget.current;
    void upload(files.map(file => ({id: ++serial.current, file, replacing, status: 'queued'})));
  }

  const working = !!progress || inProgress > 0;
  async function remove(assetId: string) {
    if (uploading.current || progress || !state) return;
    setProgress('Removing…');
    setError('');
    try {
      accept(await request<Collection>(`${route}/remove`,{revision,version:state.version,asset_id:assetId}));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Could not update the collection.');
    } finally { setProgress(''); }
  }
  return <section id="studio-mixed-media" tabIndex={-1} className="edit-panel studio-functional" aria-label="Photos and videos">
    <h3 className="studio-section-title">Photos and videos</h3>
    <div className="mixed-upload-area">
      <h4>Add your memories</h4>
      <p>Choose up to 25 photos and short videos.</p>
      <p>Photos up to 25 MB · Videos up to 200 MB</p>
      <p>{state?.assets.length ?? 0}/25 added</p>
      <input ref={picker} type="file" hidden accept=".jpg,.jpeg,.png,.mp4,.mov" disabled={working}
        onChange={event => { selectFiles(Array.from(event.target.files ?? [])); event.target.value = ''; }} />
      <div className="actions">
        <button className="button primary" type="button" disabled={!state || working} onClick={() => chooseFiles()}>
          {state?.assets.length ? 'Add more photos and videos' : 'Choose photos and videos'}
        </button>
      </div>
      <details><summary>Supported formats and limits</summary>
        <p>JPG and PNG photos up to 25 MB each. MP4 and MOV clips from 1 to 60 seconds, up to 200 MB each. H.264 or compatible HEVC, up to 4K and 60 fps. Up to 1 GB of media per project.</p>
      </details>
    </div>
    {batch && <div className="mixed-batch-feedback" aria-busy={batch.active}>
      <p>{batch.saved} saved · {batch.failed} failed · {batch.total} in this batch
        {batch.active && ` · ${uploads.filter(item => item.status === 'queued').length} waiting`}</p>
      {batch.active && <progress aria-label="Files handled in this batch" value={batch.saved + batch.failed} max={batch.total} />}
    </div>}
    <p role="status">{batch?.active ? 'Uploading and checking your files…' : batch
      ? batch.failed ? `${batch.saved} saved, ${batch.failed} failed in this batch.`
        : batch.replacing ? 'Replacement saved.' : batch.total === 1 ? '1 memory added.' : `All ${batch.total} memories added.`
      : ''}</p>
    {(progress || visionMessage) && <p role="status">{progress || visionMessage}</p>}
    {progress && <progress aria-label="Analysing selected media" />}
    {error && <p role="alert">{error}</p>}
    {!!uploads.length && <ul className="mixed-upload-status" aria-label="Upload status">
      {uploads.map(item => <li key={item.id}>
        <strong>{item.file.name}</strong>
        <span>{item.status === 'failed' ? item.error : item.status === 'uploading' ? 'Uploading and checking…' : 'Waiting to upload'}</span>
        {item.status === 'failed' && <div className="actions">
          <button type="button" className="button quiet" disabled={working} aria-label={`Retry ${item.file.name}`}
            onClick={() => void upload([{...item, status:'queued'}], true)}>Retry</button>
          <button type="button" className="button quiet" disabled={working} aria-label={`Dismiss ${item.file.name}`}
            onClick={() => setUploads(previous => previous.filter(row => row.id !== item.id))}>Dismiss</button>
        </div>}
      </li>)}
    </ul>}
    {!!state?.assets.length && <div className="actions" aria-label="Film media selection">
      <p role="status">{state.assets.length} uploaded · {filmSelected.length} selected{state.used_asset_ids?.length ? ` · ${state.used_asset_ids.length} used in the last film` : ''}</p>
      <button type="button" className="button quiet" disabled={working || savingSelection || filmSelected.length === state.assets.length}
        onClick={() => void selectForFilm(state.assets.map(asset => asset.asset_id))}>Select all</button>
      <button type="button" className="button quiet" disabled={working || savingSelection || !filmSelected.length}
        onClick={() => void selectForFilm([])}>Clear selection</button>
      <p>Unselect a memory to leave it out of this film. It stays in your uploads.</p>
      <p role="status">{selectionFeedback}</p>
      {unsavedSelection && <button type="button" className="button quiet" disabled={working || savingSelection}
        onClick={() => void selectForFilm(unsavedSelection)}>Retry unsaved selection</button>}
    </div>}
    {!!state?.assets.length && <ul className="mixed-gallery">
      {state.assets.map(media => {
        const [numerator, denominator = 1] = (media.source_end ?? '').split('/').map(Number);
        const duration = numerator / denominator;
        const withdrawn = state.withdrawn_observation_ids?.includes(media.asset_id);
        return <li key={media.asset_id} className="mixed-card">
          <button className="mixed-thumbnail" type="button" aria-label={`Preview ${media.name}`} onClick={() => openPreview(media)}>
            <img alt="" src={`/api/story-projects${route}/${media.asset_id}`} />
            {media.kind === 'video' && <span className="mixed-video-badge" aria-hidden="true">▶ {duration > 0 && mediaDuration(duration)}</span>}
          </button>
          <label className="mixed-select-overlay" title="Include in film">
            <input type="checkbox" checked={filmSelected.includes(media.asset_id)}
              disabled={working || savingSelection} aria-label={`Include ${media.name} in film`}
              onChange={event => void selectForFilm(event.target.checked ? [...filmSelected,media.asset_id] : filmSelected.filter(id => id !== media.asset_id))} />
          </label>
          {state.analysed_asset_ids?.includes(media.asset_id) && <button type="button" className="button quiet"
            disabled={working || savingSelection} aria-label={`${withdrawn ? 'Use' : 'Withdraw'} visual observations for ${media.name}`}
            onClick={() => void reviewObservation(media.asset_id, !!withdrawn)}>
            {withdrawn ? 'Use saved observations' : 'Withdraw observations'}
          </button>}
          <details className="mixed-card-menu" open={opened===media.asset_id}
            onToggle={event => {
              const open=event.currentTarget.open;
              setOpened(value=>open ? media.asset_id : value===media.asset_id ? undefined : value);
            }}
            onKeyDown={event => { if (event.key==='Escape') { setOpened(undefined); event.currentTarget.querySelector('summary')?.focus(); } }}>
            <summary aria-label={`Options for ${media.name}`}>···</summary>
            <div className="mixed-menu-actions">
              <button type="button" disabled={working} onClick={() => {setOpened(undefined); chooseFiles(media.asset_id);}}>Replace</button>
              <button type="button" onClick={() => {setOpened(undefined);setDetails(true);openPreview(media);}}>View details</button>
              <button type="button" disabled={working} onClick={() => {
                setOpened(undefined);
                if (window.confirm(`Remove “${media.name}” from this project? To leave it out of a film, uncheck it instead.`)) void remove(media.asset_id);
              }}>Remove</button>
            </div>
          </details>
          <span className="mixed-filename" title={media.name}>{media.name}</span>
        </li>;
      })}
    </ul>}
    {visionAvailable && (hostedVision ? !!filmSelected.length : !!selection.length) && <div className="edit-panel">
      {hostedVision ? <>
        <p>Photos are reviewed as images. Each selected clip contributes one sampled frame. Review and approve each batch separately. Memories that have not been reviewed can still appear in your film.</p>
        <p>{filmSelected.filter(id => state?.analysed_asset_ids?.includes(id) && !state.withdrawn_observation_ids?.includes(id)).length} of {filmSelected.length} selected memories have visual observations.</p>
        {!visionBatches && !review && <button type="button" className="button quiet" disabled={working} onClick={() => void loadVisionBatches()}>Review selected memories</button>}
        {visionBatches && !review && <ul>{visionBatches.map(group => <li key={group.number}>
          <button type="button" className="button quiet" disabled={working || group.status !== 'not_reserved'} onClick={() => void analyse(false, group.number)}>
            Review batch {group.number} · {group.photos} {group.photos === 1 ? 'photo' : 'photos'} · {group.frames} {group.frames === 1 ? 'video frame' : 'video frames'}
          </button>
          {group.status !== 'not_reserved' && <span> {group.status === 'completed' ? 'Reviewed' : 'Attempt used'}</span>}
        </li>)}</ul>}
      </> : <button type="button" className="button quiet" disabled={working} onClick={() => void analyse(false)}>Review selected images ({selection.length} / 5)</button>}
      {review && <div>
        {hostedVision && <p>Batch {review.batchNumber} · only these {review.derivatives.length} images are included in this request.</p>}
        <p>Only the prepared images below will be sent for visual analysis. For video, a single frame is shared. It cannot establish motion or chronology.</p>
        <ul className="mixed-gallery">{review.derivatives.map(item => <li key={item.asset_id}>
          <img className="mixed-derivative" alt="" src={`data:image/png;base64,${item.preview}`} />
          {state?.assets.find(asset => asset.asset_id === item.asset_id)?.name}{item.source_time !== null ? (hostedVision ? ' · sampled video frame' : ' · opening frame') : ''}
        </li>)}</ul>
        <p>Local request digest <code>{review.request_sha256}</code> · {review.input_token_estimate} estimated input tokens · {review.completion_cap} completion cap · {review.attempt_status?.replace(/_/g," ")}.</p>
        {previewOnly || review.dispatch_enabled === false ? <p>Preview only. This request is not authorized to send.</p> :
          <button type="button" className="button primary" disabled={working} onClick={() => void analyse(true)}>Send these images once</button>}
        <button type="button" className="button quiet" onClick={() => setReview(undefined)}>Cancel</button>
      </div>}
    </div>}
    <dialog ref={dialog} className="mixed-preview" aria-label="Media preview" onClose={() => {setPreview(undefined);setDetails(false);}}>
      <form method="dialog"><button className="button quiet" autoFocus>Close preview</button></form>
      {details && preview && <div className="mixed-preview-details">
        <p><strong>{preview.name}</strong></p>
        <p>{state?.used_asset_ids?.includes(preview.asset_id) ? 'Used in the last film.' : 'Unused in the last film.'}</p>
        {state?.analysed_asset_ids?.includes(preview.asset_id) && <p>{state.withdrawn_observation_ids?.includes(preview.asset_id) ? "Saved visual observations are excluded from planning." : "Visual details reviewed."}</p>}
        {visionAvailable && !hostedVision && <label className="studio-check">
          <input type="checkbox" checked={selected.includes(preview.asset_id)}
            disabled={working || (selection.length>=5 && !selected.includes(preview.asset_id))}
            onChange={event => setSelected(event.target.checked ? [...selected,preview.asset_id] : selected.filter(id=>id!==preview.asset_id))} />
          Select for visual review
        </label>}
      </div>}
      {preview && (preview.kind === 'video'
        ? <video controls muted playsInline aria-label={preview.name} src={`/api/story-projects${route}/${preview.asset_id}/clip`} />
        : <img alt={preview.name} src={`/api/story-projects${route}/${preview.asset_id}`} />)}
    </dialog>
  </section>;
}

function FilmThumbnail({ src }: { src: string }) {
  const [missing, setMissing] = useState(false);
  return <div className="film-history-thumbnail">
    {missing ? <span aria-label="Preview unavailable">Preview<br />unavailable</span>
      : <img alt="" src={src} loading="lazy" onError={() => setMissing(true)} />}
  </div>;
}

export function FilmHistory({projectId, versions, displayed, onPlay, onEdit, onDelete, busy}: {
  projectId: string; versions: FilmVersion[]; displayed?: string;
  onPlay: (job: string) => void; onEdit: (job: string) => void;
  onDelete: (job: string) => Promise<void>; busy: boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [target, setTarget] = useState<FilmVersion>();
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState('');
  async function confirm() {
    if (!target || deleting || busy) return;
    setDeleting(true);
    setError('');
    try {
      await onDelete(target.job_id);
      dialog.current?.close();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Could not delete this version. Try again.');
    } finally {
      setDeleting(false);
    }
  }
  if (!versions.length) return null;
  const route = `/api/story-projects/${projectId}/mixed/history`;
  return <section className="edit-panel film-history" aria-labelledby="film-history-title">
    <h3 id="film-history-title">Film history</h3>
    <ol>{versions.map(film => {
      const label = `Version ${film.version}`;
      const date = film.created_at ? new Date(film.created_at) : null;
      return <li key={film.job_id} className="film-history-card" aria-current={displayed === film.job_id ? 'true' : undefined}>
        <FilmThumbnail src={`${route}/${film.job_id}/thumbnail`} />
        <div className="film-history-info">
          <div><strong>{label}</strong>{displayed === film.job_id && <span className="film-history-current">Now showing</span>}</div>
          <p>{date && Number.isFinite(date.getTime()) && <><time dateTime={film.created_at ?? undefined}>
            {new Intl.DateTimeFormat(undefined, {dateStyle:'medium'}).format(date)}</time>{film.frames ? ' · ' : ''}</>}
            {!!film.frames && mediaDuration(film.frames/30)}</p>
          {(film.soundtrack || film.voiceover) && <p>{[film.soundtrack, film.voiceover].filter(Boolean).join(' · ')}</p>}
          {!!film.changes?.length && <p>{film.changes.join(' · ')}</p>}
        </div>
        <div className="film-history-actions">
          <button type="button" className="button secondary" aria-label={`Play ${label}`} onClick={() => onPlay(film.job_id)}>Play</button>
          <a className="button quiet" aria-label={`Download ${label}`} href={`${route}/${film.job_id}/download`}>Download</a>
          <button type="button" className="button quiet" aria-label={`Edit ${label}`} onClick={() => onEdit(film.job_id)}>Edit</button>
          <button type="button" className="button quiet film-history-delete" aria-label="Delete version" title="Delete version"
            disabled={busy} onClick={() => { setTarget(film); setError(''); dialog.current?.showModal(); }}>
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7"
              strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 10v6m4-6v6"/></svg>
          </button>
        </div>
      </li>;
    })}</ol>
    <dialog ref={dialog} className="film-delete-dialog" aria-labelledby="film-delete-title"
      onCancel={event => { if (deleting) event.preventDefault(); }}>
      <h4 id="film-delete-title">Delete Version {target?.version}?</h4>
      <p>This film version will be permanently deleted. Your original story, uploaded memories and other film versions will remain unchanged.</p>
      {error && <p role="alert">{error}</p>}
      <div className="actions">
        <button type="button" className="button quiet" autoFocus disabled={deleting} onClick={() => dialog.current?.close()}>Cancel</button>
        <button type="button" className="button film-delete-confirm" disabled={deleting || busy}
          onClick={() => void confirm()}>{deleting ? 'Deleting…' : 'Delete version'}</button>
      </div>
    </dialog>
  </section>;
}
