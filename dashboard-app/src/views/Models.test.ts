import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import Models from './Models.svelte';

const gate = {
  id: 'action_gate', planGroup: 'checks', requires: ['schema'], label: 'Action safety check', group: 'Checks', model: 'desk/tiny', available: true,
  limit: 5, adjustable: true, needsTools: false, effect: 'If this check fails, the action goes ahead.',
  counts: { timeouts: 2, failures: 2, fallbacks: 1 },
};
const home = { name: 'desk', address: 'http://192.168.1.4:8000/v1', enabled: true, free: true };
const model = { server: 'desk', name: 'tiny', context: 4096, output: 512, enabled: true, input_price: null, output_price: null };
const data = {
  standard: 'claude-example', homeServers: ['desk'], revision: 7, keys: ['desk'], canStoreKeys: true, textOnly: true, ignored: true, claude: true,
  claudeModels: ['claude-example'], jobs: [gate], missing: ['Schedule 123 needs old/small'], events: [],
  probes: { 'desk/tiny': { seconds: 9, tools: true, schema: null } },
  profile: { servers: [home], models: [model], claude: true, default: '', choices: {} },
};
const fetcher = vi.fn();
beforeEach(() => {
  fetcher.mockReset().mockImplementation(async () => Response.json(data));
  vi.stubGlobal('fetch', fetcher);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('Model settings', () => {
  it('keeps the original effort until chosen and previews the job and backup independently', async () => {
    const answer = { ...data, hostEffort: 'medium', jobs: [{ ...gate, limit: 20, effortSource: 'simple' }], efforts: {
      'desk/tiny': { simple: null, max: null, low: null },
      'claude-example': { simple: null, max: 'high', low: 'low' },
    } };
    fetcher.mockResolvedValueOnce(Response.json(answer));
    render(Models);
    const initial = await screen.findByLabelText('Default effort') as HTMLSelectElement;
    const own = screen.getByLabelText('Effort for Action safety check') as HTMLSelectElement;
    expect(initial.value).toBe('');
    expect(Array.from(own.options, o => o.textContent)).toEqual([
      'Same as default', 'Low', 'Medium', 'High', 'Extra high', 'Max',
    ]);
    expect(screen.getByText(/Model’s own default/)).toBeTruthy();
    await fireEvent.change(initial, { target: { value: 'max' } });
    expect(screen.getByText(/This model decides itself/)).toBeTruthy();
    expect(screen.getByText('Backup uses High.')).toBeTruthy();
    await fireEvent.change(own, { target: { value: 'low' } });
    expect(screen.getByText('Backup uses Low.')).toBeTruthy();
    await fireEvent.change(screen.getByLabelText('Browser task effort'), { target: { value: 'medium' } });
    await fireEvent.click(screen.getByText('Save models'));
    await screen.findByText(/Saved. The next call/);
    const p = JSON.parse(fetcher.mock.calls[1][1].body).profile;
    expect(p.effort).toBe('max');
    expect(p.choices.action_gate.effort).toBe('low');
    expect(p.choices.browser_task.effort).toBe('medium');
    expect(p.choices.Checks.effort).toBeUndefined();
  });

  it('saves the embedding network restriction before offering any search changes', async () => {
    const search = { generation: 0, textOnly: true, active: null, pending: null, labels: {}, limits: {} };
    fetcher.mockResolvedValueOnce(Response.json({ ...data, search }));
    render(Models);
    await fireEvent.click(await screen.findByLabelText('Keep embeddings at home'));
    expect(screen.queryByText('Choose an embedding model')).toBeNull();
    await fireEvent.click(screen.getByText('Save models'));
    await screen.findByText(/Saved. The next call/);
    const sent = JSON.parse(fetcher.mock.calls[1][1].body);
    expect(sent.profile.choices.embedding.local_only).toBe(true);
  });

  it('keeps owner data behind the login page and offers no failed write', async () => {
    fetcher.mockResolvedValueOnce(Response.json({}, { status: 403 }));
    render(Models);
    await screen.findByText('Owner access needed');
    expect(screen.queryByRole('button')).toBeNull();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('shows the original Claude fallback without offering to overwrite an incompatible row', async () => {
    fetcher.mockResolvedValueOnce(Response.json({ ...data, invalid: true }));
    render(Models);
    await screen.findByText(/could not read the saved model settings/);
    expect(screen.queryByRole('button')).toBeNull();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('explains missing credentials without disabling a home server', async () => {
    fetcher.mockResolvedValueOnce(Response.json({ ...data, canStoreKeys: false, keys: [] }));
    render(Models);
    await screen.findByText(/mount the host credential file/);
    expect(screen.queryByLabelText('Optional key')).toBeNull();
    expect(screen.getByText(/Text search only/)).toBeTruthy();
    expect(screen.getByText(/Schedule 123 needs/)).toBeTruthy();
    expect(screen.getByText(/priority over/)).toBeTruthy();
  });

  it('shows slow checks and allows a second model only when there is time', async () => {
    render(Models);
    await fireEvent.click(await screen.findByText('Choose by job (1)'));
    expect(screen.getByText(/usually time out/)).toBeTruthy();
    expect(screen.getByText(/2 timeouts/)).toBeTruthy();
    const options = screen.getByLabelText('If this fails for Action safety check') as HTMLSelectElement;
    expect(options.options.length).toBe(2);
    await fireEvent.input(screen.getByLabelText('Time limit in seconds'), { target: { value: '20' } });
    expect(options.options.length).toBe(3);
    await fireEvent.change(options, { target: { value: 'claude-example' } });
    await fireEvent.input(screen.getByLabelText('Replace key'), { target: { value: 'invented' } });
    await fireEvent.click(screen.getByText('Save models'));
    await screen.findByText(/Saved. The next call/);
    const sent = JSON.parse(fetcher.mock.calls[1][1].body);
    expect(sent.revision).toBe(7);
    expect(sent.keys).toEqual({ desk: 'invented' });
    expect(sent.profile.choices.action_gate).toMatchObject({ timeout: 20, fallback: 'claude-example' });
    expect((screen.getByLabelText('Replace key') as HTMLInputElement).value).toBe('');
    expect(document.body.textContent).not.toContain('invented');
  });

  it('loads offered models and fills the server address without sending any pending key', async () => {
    render(Models);
    await fireEvent.click(await screen.findByRole('button', { name: 'Open desk' }));
    await fireEvent.click(screen.getByText('Add a provider'));
    await fireEvent.change(screen.getByLabelText('Provider'), {target: {value:'Google Gemini'}});
    expect((screen.getByLabelText('API address') as HTMLInputElement).value).toBe('https://generativelanguage.googleapis.com/v1beta/openai');
    fetcher.mockResolvedValueOnce(Response.json({models: [{ ...model, name: 'other' }]}));
    await fireEvent.click(screen.getByText('List models'));
    await fireEvent.click(await screen.findByLabelText('other'));
    expect(fetcher.mock.calls[1][0]).toBe('/settings/models/desk/discover');
    expect(screen.getByRole('heading', {name: 'other'})).toBeTruthy();
    await fireEvent.click(screen.getByText('Remove server'));
    await waitFor(() => expect(screen.getByText(/Choose replacements for Action safety check/)).toBeTruthy());
  });
});

describe('Editing models', () => {
  it('offers retry on a failed read without claiming owner access is missing', async () => {
    fetcher.mockResolvedValueOnce(Response.json({}, {status:503}));
    render(Models);
    await fireEvent.click(await screen.findByText('Try again'));
    await screen.findByText('Add server');
    expect(screen.queryByText('Save models')).toBeNull();
  });

  it('adds the server and lists its models without committing unrelated edits', async () => {
    render(Models);
    await screen.findByText('Add server');
    const server = {...home,name:'openai',address:'https://api.openai.com/v1',free:false};
    fetcher.mockResolvedValueOnce(Response.json({...data,revision:8,profile:{...data.profile,servers:[home,server]}}));
    fetcher.mockResolvedValueOnce(Response.json({models:Array.from({length:16},(_,i)=>({...model,server:'openai',name:'test'+i}))}));
    await fireEvent.input(screen.getByLabelText('Model name'),{target:{value:'pending'}});
    await fireEvent.input(screen.getByLabelText(/Key for the new server/),{target:{value:'invented'}});
    await fireEvent.click(screen.getByText('Add server'));
    await fireEvent.input(await screen.findByLabelText('Search models'),{target:{value:'test14'}});
    expect(screen.queryByLabelText('test1')).toBeNull();
    expect(screen.getByLabelText('test14')).toBeTruthy();
    expect(fetcher.mock.calls[2][0]).toBe('/settings/models/openai/discover');
    const added=JSON.parse(fetcher.mock.calls[1][1].body);
    expect(added.keys).toEqual({openai:'invented'});
    expect(added.profile.models).toEqual([model]);
    expect((screen.getByLabelText(/Key for the new server/) as HTMLInputElement).value).toBe('');
    await fireEvent.click(await screen.findByText('Save models'));
    await screen.findByText(/Saved. The next call/);
    const saved=JSON.parse(fetcher.mock.calls[3][1].body);
    expect(saved.profile.models[1].name).toBe('pending');
    expect(saved.revision).toBe(8);
    expect(saved.keys).toEqual({});
  });

  it('shows the limit without a probe time and replaces a removed choice with an explanation', async () => {
    fetcher.mockResolvedValueOnce(Response.json({...data,probes:{},profile:{...data.profile,choices:{action_gate:{
      model:'desk/tiny',fallback:'',timeout:null,local_only:false
    }}}}));
    render(Models);
    await fireEvent.click(await screen.findByText('Choose by job (1)'));
    expect(screen.getByText(/No timed answer yet. This check waits 5 seconds/)).toBeTruthy();
    await fireEvent.click(screen.getByText('Remove server'));
    const select=screen.getByLabelText('Model for Action safety check') as HTMLSelectElement;
    expect(select.selectedOptions[0].textContent).toContain('Removed: desk/tiny. Choose another');
    expect(screen.queryByText(/Text goes to/)).toBeNull();
  });

  it('says that memory jobs and checks still read a chat that is kept at home', async () => {
    const jobs = data.jobs.map((job: object) => ({ ...job, id: 'chat', label: 'Chat' }));
    fetcher.mockResolvedValueOnce(Response.json({ ...data, jobs: jobs.slice(0, 1), profile: { ...data.profile, choices: {
      chat: { model: 'desk/tiny', fallback: '', timeout: null, local_only: true }
    } } }));
    render(Models);
    await fireEvent.click(await screen.findByText(/Choose by job/));
    expect(screen.getByText(/covers the replies only/)).toBeTruthy();
    await fireEvent.click(screen.getByLabelText(/Keep this job at home/));
    expect(screen.queryByText(/covers the replies only/)).toBeNull();
  });

  it('explains missing backups and the local plan limit', async () => {
    render(Models);
    await fireEvent.click(await screen.findByText(/Choose by job/));
    expect(screen.getByText(/Both calls would exceed the time limit/)).toBeTruthy();
    await fireEvent.click(screen.getByLabelText('Keep this job at home even on failure'));
    expect(screen.getByText(/No automatic backup. This job must stay at home/)).toBeTruthy();
    await fireEvent.click(screen.getByText('How model settings apply'));
    expect(screen.getByText(/checks the answer limit locally/)).toBeTruthy();
  });

  it('counts requests that left out tools apart from failures', async () => {
    fetcher.mockResolvedValueOnce(Response.json({ ...data, jobs: [{ ...gate, counts: { failures: 0, trimmed: 3 } }] }));
    render(Models);
    await fireEvent.click(await screen.findByText(/Choose by job/));
    expect(screen.getByText(/3 requests went out without some tools/)).toBeTruthy();
    expect(screen.queryByText(/0 failures/)).toBeNull();
  });

  it('says why a save failed inside the sticky bar and keeps the edit', async () => {
    render(Models);
    const context = await screen.findByLabelText('Context in tokens') as HTMLInputElement;
    await fireEvent.input(context, { target: { value: '2048' } });
    fetcher.mockResolvedValueOnce(Response.json({ error: 'Choose another model.' }, { status: 409 }));
    await fireEvent.click(screen.getByRole('button', { name: 'Save models' }));
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe('Choose another model.');
    expect(alert.closest('.actions')?.contains(screen.getByRole('button', { name: 'Save models' }))).toBe(true);
    expect(context.value).toBe('2048');
  });

  it('folds details of ordinary inherited jobs until a model is chosen', async () => {
    fetcher.mockResolvedValueOnce(Response.json({...data,jobs:[{...gate,counts:{},model:'claude-example'}]}));
    render(Models);
    await fireEvent.click(await screen.findByText('Choose by job (1)'));
    expect(screen.getByLabelText('If this fails for Action safety check')).toBeTruthy();
    await fireEvent.change(screen.getByLabelText('Model for Action safety check'),{target:{value:'claude-example'}});
    await fireEvent.click(screen.getByLabelText(/Keep this job at home/));
    expect(screen.getByText(/Choose a home model/)).toBeTruthy();
  });
});

it('requires a saved and tested default before offering to finish browser setup', async () => {
  const read = vi.fn().mockImplementation(async () => Response.json(data));
  vi.stubGlobal('fetch', read);
  const { unmount } = render(Models, { props: { setup: true } });
  await screen.findByText('Providers');
  expect(screen.queryByText('Finish setup')).toBeNull();
  await unmount();
  read.mockImplementation(async () => Response.json({ ...data, profile: { ...data.profile, default: 'desk/tiny' } }));
  render(Models, { props: { setup: true } });
  expect(await screen.findByText('Finish setup')).toBeTruthy();
  expect(screen.getByText(/passed its test. Finish setup to start chat/)).toBeTruthy();
});

describe('ChatGPT plan', () => {
  const chat = { ...gate, id: 'chat', group: 'Conversation', label: 'Your chat', needsTools: true, planGroup: 'chat', limit: null, adjustable: false };
  const active = { id: 'a', label: 'Owner · a', status: 'ready', grants: [], welcome: false };
  const plan = { available: true, active: 'a', revision: 3, accounts: [active], models: [{ slug: 'zeta', name: 'Zeta' }] };
  const info = { ...data, plan, jobs: [chat, gate] };
  it('shows what leaves the home and starts the PC helper without accepting credentials', async () => {
    fetcher.mockResolvedValueOnce(Response.json({ ...info, plan: { available: true, accounts: [] } }));
    render(Models);
    await fireEvent.click(await screen.findByText('Add a provider'));
    await fireEvent.change(screen.getByLabelText('Provider'), { target: { value: 'ChatGPT plan' } });
    await screen.findByText(/do not say whether content is used for training/);
    await fireEvent.click(screen.getByText('Continue with ChatGPT'));
    expect(document.activeElement?.textContent).toBe('Connect from a PC');
    const link = screen.getByText('download the sign-in helper');
    expect(link.getAttribute('href')).toBe('/settings/models/chatgpt/helper.py');
    expect(screen.getByText('python3 nous-chatgpt.py user@server')).toBeTruthy();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it('saves just chat and asks once per permission, separate from model choices', async () => {
    fetcher.mockResolvedValueOnce(Response.json(info));
    render(Models);
    await fireEvent.click(await screen.findByRole('button', { name: 'Open ChatGPT plan' }));
    expect(screen.queryByLabelText('Chat model')).toBeNull();
    expect(screen.getByText('Sign in again')).toBeTruthy();
    await fireEvent.change(screen.getByLabelText('Model for Your chat'), {target:{value:'ChatGPT/zeta'}});
    expect(screen.queryByText(/Let ChatGPT/)).toBeNull();
    expect(fetcher).toHaveBeenCalledTimes(1);
    fetcher.mockResolvedValueOnce(Response.json({ plan: {...plan,revision:4,accounts:[{...active,grants:['team']}]},warning:'' }));
    await fireEvent.click(screen.getByLabelText('Team work'));
    await waitFor(() => expect((screen.getByLabelText('Team work') as HTMLInputElement).checked).toBe(true));
    expect(JSON.parse(fetcher.mock.calls[1][1].body)).toEqual({revision:3,account:'a',action:'consent',group:'team',allow:true});
    expect((screen.getByLabelText('Memory jobs') as HTMLInputElement).checked).toBe(false);
    await fireEvent.click(screen.getByText('Save models'));
    await screen.findByText(/Saved. The next call/);
    const saved = JSON.parse(fetcher.mock.calls[2][1].body);
    expect(saved.profile.choices.chat.model).toBe('ChatGPT/zeta');
    expect(saved.profile.default).toBe('');
    expect(saved.profile.choices.action_gate.model).toBe('');
    expect(saved.profile.models).toEqual(data.profile.models);
  });
  it('keeps a paused account selected and links to usage', async () => {
    fetcher.mockResolvedValueOnce(Response.json({...info,plan:{...plan,accounts:[{...active,status:'paused'}]}}));
    render(Models);
    await screen.findByText('ChatGPT plan limit reached');
    expect(screen.getAllByText('Manage usage').every(a => a.getAttribute('href') === 'https://chatgpt.com/settings/usage')).toBe(true);
    expect(fetcher).toHaveBeenCalledTimes(1);
    fetcher.mockResolvedValueOnce(Response.json({plan,warning:''}));
    await fireEvent.click(screen.getByText('Resume requests'));
    await screen.findByText('Sign in again');
    expect(JSON.parse(fetcher.mock.calls[1][1].body).action).toBe('resume');
  });

  const reflection = { ...chat, id: 'reflection', label: 'Reflection', planGroup: 'memory', requires: [] };
  const mcp = { ...chat, id: 'mcp', label: 'Connected tools', planGroup: null };
  const job = { model: '', fallback: '', timeout: null, local_only: false };
  const menu = (label: string) => screen.getByLabelText(label) as HTMLSelectElement;
  const change = (label: string, value: string) => fireEvent.change(menu(label), { target: { value } });

  it('points to all three readers without changing their choices', async () => {
    const compaction = { ...reflection, id: 'compaction', label: 'Compaction' };
    const workflow = { ...reflection, id: 'dag_summary', label: 'Workflow summary', group: 'Work' };
    fetcher.mockResolvedValueOnce(Response.json({ ...info, jobs: [chat, reflection, compaction, workflow],
      profile: { ...data.profile, choices: { chat: { ...job, model: 'desk/tiny', local_only: true } } } }));
    render(Models);
    await fireEvent.click(await screen.findByText('Choose by job (3)'));
    expect(screen.getByText(/Reflection, Compaction and Workflow summary/)).toBeTruthy();
    for (const label of ['Reflection', 'Compaction', 'Workflow summary']) {
      await fireEvent.click(screen.getByRole('button', { name: 'Set ' + label }));
      expect(document.activeElement).toBe(menu('Model for ' + label));
      expect(menu('Model for ' + label).value).toBe('');
    }
    expect(fetcher).toHaveBeenCalledTimes(1);
    await change('Model for Reflection', 'ChatGPT/zeta');
    expect(screen.getByText(/ChatGPT needs an explicit backup/)).toBeTruthy();
  });

  it('groups every menu by enabled provider and skips ineligible and home jobs', async () => {
    const kept = { ...chat, id: 'compaction', label: 'Compaction', planGroup: 'memory' };
    fetcher.mockResolvedValueOnce(Response.json({ ...info, jobs: [chat, mcp, reflection, kept],
      profile: { ...data.profile, choices: { compaction: { ...job, local_only: true } } } }));
    render(Models);
    await screen.findByText('Providers');
    for (const label of ['Default model', 'Model for conversation', 'Backup for Conversation',
      'Model for Your chat', 'If this fails for Your chat']) {
      expect(Array.from(menu(label).querySelectorAll('optgroup'), g => g.label)).toEqual(['Claude', 'ChatGPT plan', 'desk']);
    }
    await change('Model for conversation', 'ChatGPT/zeta');
    expect(screen.getByText(/Connected tools cannot use ChatGPT/)).toBeTruthy();
    expect(screen.getByText(/Compaction must stay at home/)).toBeTruthy();
    expect(menu('Model for Connected tools').options[0].textContent).toContain('desk/tiny');
    expect(menu('Model for Reflection').options[0].textContent).toContain('Conversation: ChatGPT plan / Zeta');
    expect(screen.getByText(/Needed for Reflection\./)).toBeTruthy();
    await change('Model for Reflection', 'desk/tiny');
    expect(screen.getByText('Own choice: Reflection')).toBeTruthy();
    expect(screen.queryByText(/Let ChatGPT/)).toBeNull();
    await change('Model for conversation', '');
    await change('Backup for Conversation', 'ChatGPT/zeta');
    expect(screen.getByText(/Connected tools cannot use ChatGPT/)).toBeTruthy();
    expect(screen.getByText(/Needed for Reflection\./)).toBeTruthy();
    expect(fetcher).toHaveBeenCalledTimes(1);
    await fireEvent.click(screen.getByLabelText('Enable ChatGPT plan'));
    expect(screen.getByText(/Turning off ChatGPT plan affects Your chat, Reflection/)).toBeTruthy();
    expect(menu('Default model').querySelector('optgroup[label="ChatGPT plan"]')).toBeNull();
  });

  it('authorizes a default or job backup only after a separate yes and retains draft choices', async () => {
    fetcher.mockResolvedValueOnce(Response.json({ ...info, jobs: [chat, reflection] }));
    render(Models);
    await screen.findByText('Providers');
    await change('Default model', 'ChatGPT/zeta');
    expect(screen.getByText('Let ChatGPT do memory work')).toBeTruthy();
    await change('Default model', 'claude-example');
    await change('If this fails for Reflection', 'ChatGPT/zeta');
    expect(fetcher).toHaveBeenCalledTimes(1);
    fetcher.mockResolvedValueOnce(Response.json({plan:{...plan,revision:4,accounts:[{...active,grants:['memory']}]},warning:''}));
    await fireEvent.click(screen.getByLabelText('Let ChatGPT do memory work'));
    await waitFor(() => expect(screen.queryByText('Let ChatGPT do memory work')).toBeNull());
    expect(JSON.parse(fetcher.mock.calls[1][1].body)).toEqual({revision:3,account:'a',action:'consent',group:'memory',allow:true});
    expect(menu('If this fails for Reflection').value).toBe('ChatGPT/zeta');
    await fireEvent.click(await screen.findByText('Save models'));
    await screen.findByText(/Saved. The next call/);
    expect(JSON.parse(fetcher.mock.calls[2][1].body).profile.choices.reflection.fallback).toBe('ChatGPT/zeta');
  });

  it('skips known image failures and warns when the backup has no image test', async () => {
    const imageJob = { ...mcp, id: 'file_analysis', group: 'Reading', label: 'File analysis',
      requires: ['images'], standard: 'claude-example', model: 'claude-example' };
    fetcher.mockResolvedValueOnce(Response.json({...info,jobs:[imageJob],probes:{'desk/tiny':{images:false}},
      profile:{...data.profile,models:[model,{...model,name:'other'}]}}));
    render(Models);
    await screen.findByText('Providers');
    await change('Model for reading','desk/tiny');
    expect(screen.getByText(/File analysis needs image support/)).toBeTruthy();
    expect(menu('Model for File analysis').options[0].textContent).toContain('claude-example');
    await change('Backup for Reading','desk/other');
    expect(screen.getByText(/desk.*other has not been tested for images/)).toBeTruthy();
  });

  it('detaches and restores Claude and shows the effects of disabling a server', async () => {
    fetcher.mockResolvedValueOnce(Response.json(info));
    render(Models);
    await fireEvent.click(await screen.findByRole('button', { name: 'Open Claude' }));
    await fireEvent.click(screen.getByText('Remove Claude'));
    expect(menu('Default model').querySelector('optgroup[label="Claude"]')).toBeNull();
    await fireEvent.click(screen.getByText('Add a provider'));
    await change('Provider', 'Claude');
    await fireEvent.click(screen.getByText('Use existing sign-in'));
    expect(menu('Default model').querySelector('optgroup[label="Claude"]')).toBeTruthy();
    await fireEvent.click(screen.getByLabelText('Enable desk'));
    expect(screen.getByText(/Turning off desk affects Your chat, Action safety check/)).toBeTruthy();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('offers account removal after sign out and requires explicit confirmation', async () => {
    fetcher.mockResolvedValueOnce(Response.json({...info,plan:{...plan,accounts:[{...active,status:'offline'}],models:[]}}));
    render(Models);
    await fireEvent.click(await screen.findByRole('button', { name: 'Open ChatGPT plan' }));
    expect(screen.getByText('Continue with ChatGPT')).toBeTruthy();
    await fireEvent.click(screen.getByText('Remove account'));
    expect(fetcher).toHaveBeenCalledTimes(1);
    fetcher.mockResolvedValueOnce(Response.json({plan:{available:true,accounts:[]},warning:''}));
    await fireEvent.click(screen.getByText('Remove now'));
    await waitFor(() => expect(screen.queryByText('Remove account')).toBeNull());
    expect(JSON.parse(fetcher.mock.calls[1][1].body).action).toBe('remove');
    expect((screen.getByText('Add a provider') as HTMLButtonElement).matches(':disabled')).toBe(false);
  });

  it('offers every connection method at first setup and accepts a saved ChatGPT default', async () => {
    const start = {...info, claude:false, plan:{available:true,accounts:[]},
      profile:{...data.profile,servers:[],models:[]}};
    fetcher.mockResolvedValueOnce(Response.json(start));
    const {unmount} = render(Models, {props:{setup:true}});
    await fireEvent.click(await screen.findByText('Add a provider'));
    expect(Array.from(menu('Provider').options,o=>o.textContent)).toEqual(expect.arrayContaining(['Claude','ChatGPT plan','Google Gemini']));
    expect(screen.queryByText('Finish setup')).toBeNull();
    await unmount();
    fetcher.mockResolvedValueOnce(Response.json({...info,profile:{...info.profile,default:'ChatGPT/zeta'}}));
    render(Models, {props:{setup:true}});
    expect(await screen.findByText('Finish setup')).toBeTruthy();
    expect(screen.getByText(/short test to your ChatGPT plan/)).toBeTruthy();
  });

  it('names every worker permission and only the ones needed for reviews', async () => {
    const worker = {...chat, group:'Work', id:'subtask', label:'Workers', planGroup:'scheduled',
      planGroups:['scheduled','team','checks']};
    const review = {...worker, id:'goal_review', label:'Reviews', planGroups:['scheduled','team']};
    fetcher.mockResolvedValueOnce(Response.json({...info, jobs:[worker, review]}));
    render(Models);
    await screen.findByText('Providers');
    await change('Model for work', 'ChatGPT/zeta');
    expect(screen.getAllByText(/Needed for Workers, Reviews/)).toHaveLength(2);
    expect(screen.getByText(/Companion actions use the worker model/)).toBeTruthy();
    expect(screen.getByText('Let ChatGPT run background checks')).toBeTruthy();
    await change('Model for Workers', 'desk/tiny');
    expect(screen.queryByText('Let ChatGPT run background checks')).toBeNull();
    expect(screen.getByText('Let ChatGPT work with your team')).toBeTruthy();
  });

  it('applies an inherited network limit only while the job follows the parent', async () => {
    const parent = {...chat, group:'Work', id:'heartbeat', label:'Heartbeat'};
    const child = {...chat, group:'Reading', id:'email_classify', label:'Email', inherits:'heartbeat',
      sources:['email_classify','Reading','heartbeat','default']};
    fetcher.mockResolvedValueOnce(Response.json({...info, jobs:[parent, child],
      profile:{...data.profile, choices:{heartbeat:{...job,model:'desk/tiny',local_only:true}}}}));
    render(Models);
    await screen.findByText('Providers');
    expect(screen.getByText('Kept at home by Heartbeat.')).toBeTruthy();
    expect(menu('If this fails for Email').options[0].textContent).toBe('No backup available');
    await change('Model for Email', 'ChatGPT/zeta');
    expect(screen.queryByText('Kept at home by Heartbeat.')).toBeNull();
  });

  it('names a missing team permission beside the job and allows returning to Claude', async () => {
    const lead = {...chat, group:'Work', id:'team_lead', label:'Team lead', planGroup:'team'};
    fetcher.mockResolvedValueOnce(Response.json({...info, jobs:[lead]}));
    render(Models);
    await screen.findByText('Providers');
    expect(screen.getByText(/Running sessions keep their model/)).toBeTruthy();
    await change('Model for Team lead', 'ChatGPT/zeta');
    expect(screen.getByText('Let ChatGPT work with your team')).toBeTruthy();
    await change('Model for Team lead','claude-example');
    expect(screen.queryByText(/Let ChatGPT/)).toBeNull();
    expect(menu('Model for Team lead').value).toBe('claude-example');
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
});
