import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import Models from './Models.svelte';

const gate = {
  id: 'action_gate', label: 'Action safety check', group: 'Checks', model: 'desk/tiny', available: true,
  limit: 5, adjustable: true, needsTools: false, effect: 'If this check fails, the action goes ahead.',
  counts: { timeouts: 2, failures: 2, fallbacks: 1 },
};
const home = { name: 'desk', address: 'http://192.168.1.4:8000/v1', enabled: true, free: true };
const model = { server: 'desk', name: 'tiny', context: 4096, output: 512, enabled: true, input_price: null, output_price: null };
const data = {
  revision: 7, keys: ['desk'], canStoreKeys: true, textOnly: true, ignored: true, claude: true,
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
    const options = screen.getByLabelText('If this fails') as HTMLSelectElement;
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
    await screen.findByText('List models');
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
    expect(screen.queryByLabelText('If this fails')).toBeNull();
    await fireEvent.change(screen.getByLabelText('Model for Action safety check'),{target:{value:'claude-example'}});
    await fireEvent.click(screen.getByLabelText(/Keep this job at home/));
    expect(screen.getByText(/Choose a home model/)).toBeTruthy();
  });
});

it('requires a saved and tested default before offering to finish browser setup', async () => {
  const read = vi.fn().mockImplementation(async () => Response.json(data));
  vi.stubGlobal('fetch', read);
  const { unmount } = render(Models, { props: { setup: true } });
  await screen.findByText('Servers and models');
  expect(screen.queryByText('Finish setup')).toBeNull();
  await unmount();
  read.mockImplementation(async () => Response.json({ ...data, profile: { ...data.profile, default: 'desk/tiny' } }));
  render(Models, { props: { setup: true } });
  expect(await screen.findByText('Finish setup')).toBeTruthy();
  expect(screen.getByText(/passed its test. Finish setup to start chat/)).toBeTruthy();
});

describe('ChatGPT plan', () => {
  const chat = { ...gate, id: 'chat', group: 'Conversation', label: 'Chat', needsTools: true };
  const active = { id: 'a', label: 'Owner · a', status: 'ready', grants: [], welcome: false };
  const plan = { available: true, active: 'a', revision: 3, accounts: [active], models: [{ slug: 'zeta', name: 'Zeta' }] };
  const info = { ...data, plan, jobs: [chat, gate] };
  it('shows what leaves the home and starts the PC helper without accepting credentials', async () => {
    fetcher.mockResolvedValueOnce(Response.json({ ...info, plan: { available: true, accounts: [] } }));
    render(Models);
    await screen.findByText(/do not say whether content is used for training/);
    await fireEvent.click(screen.getByText('Continue with ChatGPT'));
    const link = screen.getByText('download the sign-in helper');
    expect(link.getAttribute('href')).toBe('/settings/models/chatgpt/helper.py');
    expect(screen.getByText('python3 nous-chatgpt.py user@server')).toBeTruthy();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it('saves just chat and asks once per permission, separate from model choices', async () => {
    fetcher.mockResolvedValueOnce(Response.json(info));
    render(Models);
    await fireEvent.change(await screen.findByLabelText('Chat model'), {target:{value:'ChatGPT/zeta'}});
    expect(screen.getAllByText(/Using ChatGPT plan/).length).toBeGreaterThan(0);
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
    await screen.findByLabelText('Chat model');
    expect(JSON.parse(fetcher.mock.calls[1][1].body).action).toBe('resume');
  });
});
