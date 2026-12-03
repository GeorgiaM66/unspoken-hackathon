import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { afterEach, expect, it, vi } from 'vitest';
import { NarrationReview, sampleToSeconds, secondsToSample } from './NarrationReview';

afterEach(cleanup);

it('shows My Voice upload before narration approval and gates acceptance', async () => {
  const storyTarget=document.createElement('div');
  const state={revision:2,state_sha256:'before',media_sha256:'media',evidence:[],script:null};
  const request=vi.fn().mockResolvedValue(state);
  const props={projectId:'e'.repeat(32),revision:2,storyTarget,mixed:true as const,voiceChoice:'mine' as const};
  render(<NarrationReview {...props} request={request} />);
  expect(await screen.findByLabelText('Choose a recording')).toHaveAttribute('type','file');
  expect(screen.queryByRole('button',{name:'Accept recording'})).not.toBeInTheDocument();
});

it('shows free voice samples before script approval with generation off', async () => {
  const request=vi.fn().mockResolvedValue({revision:2,state_sha256:'draft',media_sha256:'media',
    script:null,evidence:[],preferred_voice:'coral',voice_previews:['coral','cedar','marin']});
  render(<NarrationReview projectId={'f'.repeat(32)} revision={2} request={request} mixed voiceChoice="ai" />);
  expect(await screen.findByRole('radio',{name:'Coral'})).toBeChecked();
  for(const voice of ['Coral','Cedar','Marin']) {
    expect(screen.getByRole('button',{name:`Preview ${voice} sample`})).toBeEnabled();
  }
  expect(screen.queryByRole('button',{name:'Generate my voiceover'})).not.toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(1);
});

it('prepares a draft and requires an explicit script review before approval', async () => {
  const original = { revision: 5, state_sha256: 'source', media_sha256: 'media', evidence: [
    { reference_id: 'story-1', text: 'I made tea.' },
  ], script: null };
  const draft = { ...original, state_sha256: 'draft-state', script: { sha256: 'script', plan: {
    review_status: 'unreviewed', segments: [{ claims: [{ claim_id: 'claim-1', text: 'I made tea.',
      evidence_references: [{ reference_id: 'story-1' }] }] }],
  } } };
  const request = vi.fn().mockResolvedValueOnce(original).mockResolvedValueOnce(draft)
    .mockResolvedValueOnce({ ...draft, available_direction: { id: 'conversational_v2', instructions: 'Read verbatim.' },
      script: { ...draft.script, plan: { ...draft.script.plan, review_status: 'user_confirmed' } } });
  render(<NarrationReview projectId={'a'.repeat(32)} revision={5} request={request} />);
  fireEvent.click(await screen.findByRole('button', { name: 'Prepare narration draft' }));
  const approval = await screen.findByRole('button', { name: 'Approve narration' });
  expect(approval).toBeDisabled();
  fireEvent.click(screen.getByRole('checkbox', { name: /confirm it reflects my story/i }));
  fireEvent.click(approval);
  expect(await screen.findByText('Narration approved')).toBeVisible();
  expect(request.mock.calls[2][1]).toEqual({ revision: 5, state_sha256: 'draft-state', confirmed: true, script_sha256: 'script' });
  expect(screen.queryByRole('button', { name: 'Attach WAV' })).not.toBeInTheDocument();
});

it('preserves cited edits through split, merge, omit, restore, and cancelled discard', async () => {
  const evidence = [
    { reference_id: 'story-1', text: 'I made tea.', source: 'user_text' },
    { reference_id: 'story-2', text: 'I watched the rain.', source: 'user_text' },
  ];
  const claims = evidence.map(item => ({ claim_id: item.reference_id, text: item.text,
    evidence_references: [{ reference_id: item.reference_id }] }));
  const original = { revision: 5, state_sha256: 'source', media_sha256: 'media', evidence,
    available_direction: { id: 'conversational_v2', instructions: 'Read verbatim.' },
    script: { sha256: 'script', plan: { review_status: 'user_confirmed', segments: [{ claims }] } } };
  const request = vi.fn().mockResolvedValueOnce(original).mockResolvedValueOnce({ ...original,
    script: { sha256: 'revised', plan: { review_status: 'unreviewed', segments: [{ claims: claims.slice(0, 1) }] } } });
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
  const onDirtyChange = vi.fn();
  try {
    render(<NarrationReview projectId={'b'.repeat(32)} revision={5} request={request} onDirtyChange={onDirtyChange} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Edit narration' }));
    const save = screen.getByRole('button', { name: 'Save changes' });
    expect(save).toBeDisabled();
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Start a new paragraph here' }));
    expect(screen.getByText('Editing · Unsaved changes')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Merge with previous paragraph' }));
    expect(save).toBeDisabled();
    const omit = () => fireEvent.click(screen.getByRole('button', { name: 'Omit: I watched the rain.' }));
    omit();
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    expect(screen.getByRole('region', { name: 'Omitted statements' })).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    fireEvent.click(screen.getByRole('button', { name: 'Reset to original' }));
    expect(confirm).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole('button', { name: 'Restore: I watched the rain.' }));
    expect(save).toBeDisabled();
    omit();
    fireEvent.click(save);
    expect(await screen.findByText('Changes saved · Review and approve this version')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Approve narration' })).toBeDisabled();
    await waitFor(() => expect(onDirtyChange).toHaveBeenLastCalledWith(false));
    expect(request.mock.calls[1][1]).toEqual({ revision: 5, state_sha256: 'source',
      segments: [[{ reference_id: 'story-1', text: 'I made tea.' }]] });
  } finally {
    confirm.mockRestore();
  }
});

it('round-trips exact 48 kHz boundary samples through editable seconds', () => {
  for (const sample of [245280,277313,635520,859440,1204991]) {
    expect(secondsToSample(sampleToSeconds(sample,48000),48000,1204992)).toBe(sample);
  }
  for (const value of ['', '0', '25.104', '-1', '1e-4']) {
    expect(secondsToSample(value,48000,1204992)).toBeNull();
  }
});

it('requires an explicit ambiguous timing choice and previews the saved audio without changing its voice', async () => {
  const texts = ['I opened the door.', 'I heard the rain.', 'I made tea.'];
  const claims = texts.map((text,index) => ({claim_id:`claim-${index}`,text,
    evidence_references:[{reference_id:`source-${index}`}]}));
  const state={revision:3,state_sha256:'state',media_sha256:'media',evidence:[],
    script:{sha256:'script',plan:{review_status:'user_confirmed',segments:[{claims}]}},
    available_direction:{id:'creator_spontaneous_v3',instructions:'Read verbatim.'},
    audio:{sha256:'saved',origin:'authorized_ai_voice',generation:{voice:'marin'},samples:1204992,sample_rate:48000},
    alignment:{sha256:'timing',result:{audio_fidelity_status:'unverified',boundaries:[
      {after_claim_id:'claim-0',estimated_sample:277313,candidate_sample:245280,status:'estimated',confirmation:null},
      {after_claim_id:'claim-1',estimated_sample:637160,candidate_sample:635520,status:'silence_suggested',confirmation:null},
    ]}}};
  const request=vi.fn().mockResolvedValueOnce(state).mockResolvedValue({...state,preferred_voice:'cedar'});
  const play=vi.spyOn(HTMLMediaElement.prototype,'play').mockResolvedValue(undefined);
  const pause=vi.spyOn(HTMLMediaElement.prototype,'pause').mockImplementation(()=>{});
  try {
    render(<NarrationReview projectId={'b'.repeat(32)} revision={3} request={request} mixed voiceChoice="ai" />);
    await screen.findByRole('heading',{name:'Listen to your voiceover'});
    fireEvent.click(screen.getByRole('radio',{name:/Cedar/}));
    expect(await screen.findByText(/saved Marin recording is still in use/)).toBeVisible();
    expect(request.mock.calls[1]).toEqual([`/${'b'.repeat(32)}/narration/voice-choice`,{revision:3,voice:'cedar'}]);
    const advanced=screen.getByText('Fine-tune your captions');
    const disclosure = advanced.closest('details')!;
    disclosure.open = true;
    fireEvent(disclosure, new Event('toggle'));
    const audio=screen.getByLabelText('Authorized narration recording') as HTMLAudioElement;
    fireEvent.click(screen.getByRole('button',{name:'Preview transition'}));
    expect(play).toHaveBeenCalledOnce();
    expect(audio.currentTime).toBeCloseTo(4.527);
    audio.currentTime=7.1;
    fireEvent.timeUpdate(audio);
    expect(pause).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole('checkbox',{name:/spoken words match/}));
    const confirm=screen.getByRole('button',{name:'Save timing'});
    expect(confirm).toBeDisabled();
    expect(screen.getByRole('button',{name:'Use this voiceover'})).toBeEnabled();
    fireEvent.keyDown(screen.getAllByRole('slider',{name:/Boundary after phrase/})[0],{key:'ArrowRight'});
    fireEvent.click(confirm);
    expect(request.mock.calls[2][1]).toMatchObject({fidelity:'user_verified',boundaries:[
      ['claim-0',282113],['claim-1',635520],
    ]});
  } finally {
    play.mockRestore();
    pause.mockRestore();
  }
});

it('plays private samples exclusively, without generation, and confirms a candidate before starting timing', async () => {
  const state = {revision:2,state_sha256:'current',media_sha256:'media',evidence:[],preferred_voice:'coral',
    voice_previews:['coral','cedar','marin'], available_direction:{id:'natural',instructions:'Read verbatim.'},
    script:{sha256:'script',plan:{review_status:'user_confirmed',approval_scope:'final',segments:[]}},
    direction:{preset:{id:'natural',instructions:'Read verbatim.'}},
    candidates:[{voice:'coral',request_sha256:'candidate',transcript:'I made tea.',seconds:4}]};
  const promoted={...state,state_sha256:'after-promotion',audio:{sha256:'audio',samples:192000,sample_rate:48000,
    origin:'authorized_ai_voice',generation:{voice:'coral'}}};
  const request=vi.fn().mockResolvedValueOnce(state).mockResolvedValueOnce(promoted).mockResolvedValueOnce(promoted);
  const play=vi.spyOn(HTMLMediaElement.prototype,'play').mockImplementation(function (this: HTMLMediaElement) {
    fireEvent.play(this);
    return Promise.resolve();
  });
  const pause=vi.spyOn(HTMLMediaElement.prototype,'pause').mockImplementation(()=>{});
  try {
    render(<NarrationReview projectId={'c'.repeat(32)} revision={2} request={request} mixed voiceChoice="ai" />);
    expect(await screen.findByRole('radio',{name:'Coral'})).toBeChecked();
    fireEvent.click(screen.getByRole('button',{name:'Preview Coral sample'}));
    expect(screen.getByRole('button',{name:'Pause Coral sample'})).toBeVisible();
    fireEvent.click(screen.getByRole('button',{name:'Preview Cedar sample'}));
    expect(screen.getByRole('button',{name:'Pause Cedar sample'})).toBeVisible();
    expect(play.mock.instances[0]).toBe(play.mock.instances[1]);
    expect(request).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('button',{name:'Generate my voiceover'})).not.toBeInTheDocument();
    const use=screen.getByRole('button',{name:'Use this voiceover'});
    expect(use).toBeDisabled();
    fireEvent.click(screen.getByRole('checkbox',{name:/spoken words match/}));
    fireEvent.click(use);
    await waitFor(() => expect(request).toHaveBeenCalledTimes(3));
    expect(request.mock.calls[1][1]).toEqual({request_sha256:'candidate',confirmed:true});
    expect(request.mock.calls[2][1]).toEqual({revision:2,state_sha256:'after-promotion',confirmed:true});
  } finally {
    play.mockRestore();
    pause.mockRestore();
  }
});

it('requires both consent choices before submitting the exact authorized voice request', async () => {
  const state = {revision:2,state_sha256:'current',media_sha256:'media',evidence:[],preferred_voice:'coral',
    script:{sha256:'script',plan:{review_status:'user_confirmed',approval_scope:'final',segments:[]}},
    direction:{preset:{id:'natural',instructions:'Read verbatim.'}}};
  const request=vi.fn().mockResolvedValueOnce(state)
    .mockResolvedValueOnce({revision:2,state_sha256:'current',request_sha256:'reviewed',status:'not_reserved',
      dispatch_enabled:true,reservation_micro_usd:55000})
    .mockResolvedValueOnce({status:'ready'})
    .mockResolvedValueOnce({...state,candidates:[{voice:'coral',request_sha256:'reviewed',transcript:'I made tea.',seconds:4}]});
  render(<NarrationReview projectId={'d'.repeat(32)} revision={2} request={request} mixed voiceChoice="ai" speechEnabled />);
  fireEvent.click(await screen.findByRole('button',{name:'Review voiceover request'}));
  const generate=await screen.findByRole('button',{name:'Generate my voiceover'});
  expect(generate).toBeDisabled();
  fireEvent.click(screen.getByRole('checkbox',{name:/send the exact approved script/i}));
  expect(generate).toBeDisabled();
  fireEvent.click(screen.getByRole('checkbox',{name:/authorize one billable/i}));
  fireEvent.click(generate);
  expect(await screen.findByRole('heading',{name:'Listen to your new voiceover'})).toBeVisible();
  expect(request.mock.calls[2][1]).toEqual({voice:'coral',revision:2,state_sha256:'current',
    reviewed_sha256:'reviewed',confirmed:true,billing_authorized:true});
});

it('surfaces automatic timing failure beside Use this voiceover without opening advanced inputs', async () => {
  const state={revision:3,state_sha256:'state',media_sha256:'media',evidence:[],
    script:{sha256:'script',plan:{review_status:'user_confirmed',segments:[{claims:[
      {claim_id:'claim',text:'I made tea.',evidence_references:[{reference_id:'source'}]},
    ]}]}},
    available_direction:{id:'creator_spontaneous_v3',instructions:'Read verbatim.'},
    audio:{sha256:'saved',origin:'authorized_ai_voice',generation:{voice:'marin'},samples:1204992,sample_rate:48000}};
  const request=vi.fn().mockResolvedValueOnce(state)
    .mockRejectedValueOnce(new Error('We could not fit readable captions. Adjust timing in Advanced timing settings.'));
  render(<NarrationReview projectId={'b'.repeat(32)} revision={3} request={request} mixed voiceChoice="ai" />);
  fireEvent.click(await screen.findByRole('checkbox',{name:/spoken words match/}));
  fireEvent.click(screen.getByRole('button',{name:'Use this voiceover'}));
  const alert=await screen.findByRole('alert');
  expect(alert.closest('section')).toHaveAccessibleName('Listen to your voiceover');
  expect(alert).toHaveTextContent('Advanced timing settings');
  expect(screen.queryByRole('button',{name:'Review film settings'})).not.toBeInTheDocument();
});
