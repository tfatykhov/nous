import { apiRequest } from './api';

export type Server = { name: string; address: string; enabled: boolean; free: boolean };
export type Model = {
  server: string; name: string; enabled: boolean; context: number | null; output: number | null;
  input_price: number | null; output_price: number | null;
};
export type Choice = { effort?: string; model: string; fallback: string; timeout: number | null; local_only: boolean };
export type Profile = { effort?: string; servers: Server[]; models: Model[]; claude: boolean | null; chatgpt: boolean; default: string; choices: Record<string, Choice> };
export type Job = {
  effortSource?: 'runner' | 'utility' | 'simple';
  id: string; group: string; label: string; model: string; available: boolean; limit: number | null;
  standard: string; sources: string[]; planGroup: string | null; requires: ('tools' | 'images' | 'schema')[];
  planGroups?: string[]; inherits?: string | null;
  explicitBackup?: boolean; backup: string | null; adjustable: boolean; needsTools: boolean; effect: string;
  counts: { timeouts?: number; failures?: number; fallbacks?: number; trimmed?: number };
};
export type Probe = { seconds: number | null; tools: boolean | null; schema: boolean | null; images?: boolean | null; stream?: boolean | null };
export type SearchChoice = {
  server: string; model: string; limit: number; query_prefix: string; document_prefix: string;
};
export type SearchSpec = SearchChoice & { address: string; width: number; shorten: boolean };
type Legacy = { legacy: string };
export type SearchState = {
  generation: number; active: SearchSpec | null; pending: SearchSpec | Legacy | null; previous: boolean;
  back?: SearchSpec | Legacy | null; resend?: number; attempt?: string | null;
  since: string | null; total: number; built: number; error: string | null; textOnly: boolean;
  watching: boolean; managed?: string[]; labels: Record<string, string>; limits: Record<string,number>; environment: boolean;
};
export const permissions = [
  ['scheduled', 'Scheduled work and goals', 'run scheduled work and goals'],
  ['team', 'Team work', 'work with your team'],
  ['checks', 'Background checks', 'run background checks'],
  ['memory', 'Memory jobs', 'do memory work'],
];
export type Plan = {
  available: boolean; active?: string | null; revision?: number;
  accounts: { id: string; label: string; grants: string[]; welcome: boolean;
    status: 'ready' | 'offline' | 'limited' | 'paused' | 'ineligible' }[];
  models?: { slug: string; name: string }[];
};
export const managePlan = (revision: number, account: string, action: string, change = {}) =>
  apiRequest<{ plan: Plan; warning: string }>('/settings/models/chatgpt', 'POST', { revision, account, action, ...change });
type Levels = Record<string, string | null>;
export type Answer = {
  hostEffort?: string;
  efforts?: Record<string, Levels & { tools?: Levels }>;
  standard: string; homeServers: string[]; plan?: Plan;
  search?: SearchState;
  invalid?: boolean; revision: number; profile: Profile; jobs: Job[]; keys: string[]; canStoreKeys: boolean; claude: boolean;
  probes: Record<string, Probe>; claudeModels: string[]; textOnly: boolean; ignored: boolean; missing: string[];
  events: { at: string; purpose: string; model: string; fallback: string | null; reason: string }[];
  browser: string; judge: string; embedding: string;
};
export const readModels = () => apiRequest<Answer>('/settings/models');
export const saveModels = (revision: number, profile: Profile, keys: Record<string, string>, test?: string) =>
  apiRequest<Answer>('/settings/models', 'PUT', { revision, profile, keys, test });
export const discover = (name: string) =>
  apiRequest<{ models: Model[] }>(`/settings/models/${encodeURIComponent(name)}/discover`, 'POST');
export const presets: Record<string,string> = {
  OpenAI: 'https://api.openai.com/v1',
  OpenRouter: 'https://openrouter.ai/api/v1',
  'Google Gemini': 'https://generativelanguage.googleapis.com/v1beta/openai',
  Ollama: 'http://PRIVATE-IP:11434/v1',
  vLLM: 'http://PRIVATE-IP:8000/v1',
  Other: '',
};
export const id = (m: Model) => m.server + '/' + m.name;
export const empty = (): Choice => ({ model: '', fallback: '', timeout: null, local_only: false });
export const result = (v: boolean | null) => v == null ? 'Unknown' : v ? 'Yes' : 'No';
export const seconds = (n: number) => n < .1 ? 'under 0.1 seconds' : `${Number(n.toFixed(1))} seconds`;
export const price = (m: Model, free: boolean) => free ? 'Free at home' :
  m.input_price == null || m.output_price == null ? 'Price unknown' :
  `${m.input_price} dollars in, ${m.output_price} dollars out per million tokens`;
