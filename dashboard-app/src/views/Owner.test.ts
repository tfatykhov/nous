import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import Owner from './Owner.svelte';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it('warns before entry, sends the code only in the POST body and explains password recovery', async () => {
  const fetcher = vi.fn().mockResolvedValue(Response.json({ password: 'invented-password' }));
  vi.stubGlobal('fetch', fetcher);
  render(Owner, { props: { stage: 'new' } });
  expect(screen.getByText(/On plain HTTP/)).toBeTruthy();
  expect(screen.getByText(/No model chosen yet/)).toBeTruthy();
  expect(fetcher).not.toHaveBeenCalled();
  await fireEvent.input(screen.getByLabelText('One-time code'), { target: { value: ' sample-code ' } });
  await fireEvent.click(screen.getByText('Create owner sign-in'));
  expect(await screen.findByText('invented-password')).toBeTruthy();
  expect(screen.getByText('docker compose exec nous python -m nous.owner_login reset')).toBeTruthy();
  expect(fetcher.mock.calls[0][0]).toBe('/owner/login');
  expect(fetcher.mock.calls[0][1]).toMatchObject({ method: 'POST', body: JSON.stringify({ secret: 'sample-code' }) });
  expect(screen.queryByLabelText('One-time code')).toBeNull();
});

it('clears a rejected password and keeps the sign-in screen separate from setup', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({ error: 'Sign-in refused.' }, { status: 403 })));
  render(Owner, { props: { stage: 'login' } });
  expect(screen.queryByText('Set up Nous')).toBeNull();
  const input = screen.getByLabelText('Owner password') as HTMLInputElement;
  await fireEvent.input(input, { target: { value: 'unaccepted' } });
  await fireEvent.click(screen.getByText('Sign in'));
  expect((await screen.findByRole('alert')).textContent).toContain('Sign-in refused.');
  expect(input.value).toBe('');
});
