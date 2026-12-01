<script lang="ts">
  import { tick, untrack } from 'svelte';
  import { Button } from '../lib/ui/button';
  import { makePollStore } from '../lib/stores/registry';
  import { usePoll } from '../lib/poll';
  import { combinePolls } from '../lib/pollBadge';
  import StaleBadge from '../lib/ui/StaleBadge.svelte';
  import { currentQuery, currentRoute, currentSub, routeHref } from '../lib/router';
  import { fmtClockUtc } from '../lib/harness';
  import TeamPane from './teams/TeamPane.svelte';
  import {
    GOALS_OFF_TEXT, READ_FORBIDDEN_TEXT, getGoal, goalOptions, refusalText, timed,
    type GoalDetail, type GoalOptions,
  } from '../lib/goals';
  import {
    GOAL_OF_TEAM_LABEL, NO_TEAMS_MORE, NO_TEAMS_TEXT, NO_TEAM_TEXT, START_LABEL, TEAMS_SUBTITLE, TEAM_SETTINGS_LABEL, WAIT_PILL, listLine, readTeam,
    readTeams, teamWord,
    type TeamAnswer, type TeamList, type TeamMessage, type TeamRow,
  } from '../lib/teams';
  import type { ApiAnswerError } from '../lib/api';

  // F124: the goals worked on with a team (GET /teams) beside one team (`#/teams/<ref>`, `?session=<n>` for an earlier
  // session). The list and the goal are read every 15 s; the team shown every 5 s, its log from where it was. While a
  // read fails the last one stays and says since when. With no address the team that waits for the owner is shown,
  // else one that works, else the newest. A narrow screen has one column: the list until a team is picked, then that
  // team with a link back. Text a member or the coordinator wrote is shown as text nodes only.

  type Shown = { ref: string; detail: GoalDetail | null; error: unknown };
  type Page = { list: TeamList; options: GoalOptions; shown: Shown | null };
  type Team = { ref: string; asked: number | null; answer: TeamAnswer | null; missing: boolean; at: number };
  const ENDED_MS = 15_000;
  /** The next read of the team is made whatever is at hand: something changed, or the owner asked. */
  let again = false;
  let last = $state.raw<{ ref: string; asked: number | null; answer: TeamAnswer; at: number } | null>(null);

  /** The team shown and the session picked of it: read by each fetch. */
  let want: string | null = null;
  let picked: number | null = null;
  /** The lines of the log at hand, and the session they are of. */
  let known: { ref: string | null; n: number | null; lines: TeamMessage[] } = { ref: null, n: null, lines: [] };

  const page = usePoll(makePollStore<Page>((signal) => {
    const ref = want;
    return timed(async (sig) => {
      const detail = ref
        ? getGoal(ref, undefined, sig).then(
            (d): Shown => ({ ref, detail: d.enabled ? (d as GoalDetail) : null, error: null }),
            (error: unknown): Shown => ({ ref, detail: null, error }),
          )
        : Promise.resolve(null);
      const [list, options, shown] = await Promise.all([readTeams(sig), goalOptions(sig), detail]);
      return { list, options, shown };
    }, signal);
  }, 15_000));

  const team = usePoll(makePollStore<Team | null>((signal) => {
    const ref = want;
    const asked = picked;
    if (!ref) return Promise.resolve(null);
    // A session that has ended changes seldom: it is read as often as the list.
    const at = last;
    const still = !again && at !== null && at.ref === ref && at.asked === asked && at.answer.session?.ended_at;
    again = false;
    if (still && Date.now() - at.at < ENDED_MS) return Promise.resolve({ ref, asked, answer: at.answer, missing: false, at: at.at });
    return timed(async (sig) => {
      const had = known.ref === ref ? known : { n: null, lines: [] };
      try {
        const answer = await readTeam(ref, asked, had, sig);
        if (ref === want && asked === picked) known = { ref, n: answer.session?.n ?? null, lines: answer.messages };
        return { ref, asked, answer: answer.enabled ? answer : null, missing: false, at: Date.now() };
      } catch (err) {
        if ((err as ApiAnswerError | null)?.status === 404) return { ref, asked, answer: null, missing: true, at: Date.now() };
        throw err;
      }
    }, signal);
  }, 5_000));

  /** The page Refresh: everything this screen shows, the whole log included. */
  const refreshAll = () => {
    known = { ref: null, n: null, lines: [] };
    again = true;
    void page.refresh();
    void team.refresh();
  };

  // No poll while the tab is hidden: both start again, with a fetch at once, when it is shown.
  $effect(() => {
    const seen = () => {
      for (const store of [page, team]) document.hidden ? store.stop() : store.start();
    };
    if (document.hidden) seen(); // opened in a hidden tab
    document.addEventListener('visibilitychange', seen);
    return () => document.removeEventListener('visibilitychange', seen);
  });

  let clock = $state(Date.now());
  $effect(() => {
    const ticking = setInterval(() => (clock = Date.now()), 1000);
    return () => clearInterval(ticking);
  });

  let forbidden = $derived(($page.error as ApiAnswerError | null)?.status === 403);
  let list = $derived($page.data?.list ?? null);
  let options = $derived($page.data?.options ?? { enabled: false });
  let rows = $derived(list?.teams ?? []);

  // ── Which team is shown ────────────────────────────────────────────────────
  let sub = $derived($currentRoute === 'teams' ? $currentSub : '');
  let session = $derived($currentRoute === 'teams' ? $currentQuery.get('session') : null);
  let narrow = $state(false);
  $effect(() => {
    if (typeof matchMedia !== 'function') return;
    const media = matchMedia('(max-width: 1040px)');
    const read = () => {
      narrow = media.matches;
    };
    read();
    media.addEventListener('change', read);
    return () => media.removeEventListener('change', read);
  });
  const LIST_HREF = routeHref('teams');
  const START_HREF = routeHref('goals', 'new', { team: '1' });
  const teamHref = (ref: string) => routeHref('teams', [ref]);

  const firstOf = (all: TeamRow[]) =>
    all.find((r) => r.awaiting_count) ?? all.find((r) => r.open_session !== null) ?? all[0] ?? null;
  /** The team the bare address showed first: it stays when another one starts to wait. */
  let stay = $state<string | null>(null);
  let ref = $derived.by((): string | null => {
    if (sub) {
      try {
        return decodeURIComponent(sub);
      } catch {
        return sub; // an address that does not decode names no team
      }
    }
    if (narrow) return null;
    return (stay && rows.some((r) => r.ref === stay) ? stay : firstOf(rows)?.ref) ?? null;
  });
  let asked = $derived(session !== null && /^\d{1,6}$/.test(session) && Number(session) > 0 ? Number(session) : null);
  $effect(() => {
    const now = ref;
    const n = asked;
    untrack(() => {
      if (now !== null && !sub) stay = now;
      if (now === want && n === picked) return;
      const moved = now !== want;
      want = now;
      picked = n;
      if (moved) void page.refresh();
      void team.refresh();
    });
  });

  // One column: the focus goes to what came into view.
  let lastSub: string | null = null;
  $effect(() => {
    const now = sub;
    const moved = lastSub !== null && lastSub !== now;
    lastSub = now;
    if (!moved || !untrack(() => narrow)) return;
    void tick().then(() => (document.getElementById('team-pane') ?? document.getElementById('team-list'))?.focus());
  });

  // ── What is shown of it: the last good read of this team, of this session ──
  $effect(() => {
    const read = $team.data;
    if (read?.answer) untrack(() => (last = { ref: read.ref, asked: read.asked, answer: read.answer!, at: read.at }));
  });
  /** The team as last read: while another session of it is read, the one shown stays (and so does the focus). */
  let answer = $derived(last && last.ref === ref ? last.answer : null);
  let reading = $derived.by((): string | null => {
    if (!last || last.ref !== ref || last.asked === asked) return null;
    const which = asked === null ? 'the newest session' : `session ${asked}`;
    return $team.error ? `Could not read ${which}. ${refusalText($team.error, 'see')}` : `Reading ${which}…`;
  });
  let missing = $derived($team.data !== null && $team.data.ref === ref && $team.data.asked === asked && $team.data.missing);
  let goodGoal = $state<GoalDetail | null>(null);
  $effect(() => {
    const read = $page.data?.shown;
    if (read?.detail) untrack(() => (goodGoal = read.detail));
  });
  let goal = $derived(goodGoal && goodGoal.ref === ref ? goodGoal : null);
  let goalError = $derived($page.data?.shown && $page.data.shown.ref === ref ? $page.data.shown.error : null);
  const badge = $derived(combinePolls({ list: $page, ...(ref === null ? {} : { team: $team }) }));
  let stale = $derived.by((): string | null => {
    if ($team.error && answer && last) return `Not updated since ${fmtClockUtc(new Date(last.at).toISOString())}. ${refusalText($team.error, 'see')}`;
    if ($page.error && $page.data) return 'Could not read the list again. What is shown is from the last read.';
    return null;
  });

  async function changed() {
    again = true;
    await Promise.all([page.refresh(), team.refresh()]);
  }
</script>

<header class="view-head">
  <div>
    <h1 class="page-h1" tabindex="-1">Teams</h1>
    <p class="subtitle">{TEAMS_SUBTITLE}</p>
  </div>
  <div class="head-right">
    <StaleBadge state={badge} />
    <Button variant="outline" size="lg" class="px-4 max-md:min-h-11" onclick={refreshAll} disabled={$page.loading}>{$page.loading ? 'Loading…' : 'Refresh'}</Button>
  </div>
</header>

{#if forbidden}
  <section class="notice" role="status">
    <h2>Sign in to see teams</h2>
    <p>{READ_FORBIDDEN_TEXT}</p>
  </section>
{:else if list && !list.enabled}
  <section class="notice" role="status">
    <h2>{GOALS_OFF_TEXT}</h2>
    <p>A team works on a goal, so nothing about teams is shown while they are off.</p>
  </section>
{:else if list && rows.length === 0 && !sub}
  <section class="card none" role="status">
    <h2>{NO_TEAMS_TEXT}</h2>
    <p>{NO_TEAMS_MORE}</p>
    {#if list.off}<p class="off">{list.off} <a href={routeHref('limits', 'team')}>{TEAM_SETTINGS_LABEL}</a></p>{/if}
    <div class="actions">
      <Button href={START_HREF} size="lg" variant={list.off ? 'outline' : 'default'} class="px-4 max-md:min-h-11">{START_LABEL}</Button>
    </div>
  </section>
{:else if list}
  {#if stale}<p class="stale" role="alert">{stale}</p>{/if}
  <div class="split" class:picked={sub !== ''}>
    <nav class="card list" id="team-list" tabindex="-1" aria-label="Teams">
      <Button href={START_HREF} variant="outline" size="lg" class="w-full max-md:min-h-11">{START_LABEL}</Button>
      {#if list.off}<p class="off">{list.off} <a href={routeHref('limits', 'team')}>{TEAM_SETTINGS_LABEL}</a></p>{/if}
      <ul>
        {#each rows as row (row.id)}
          {@const word = teamWord(row)}
          <li>
            <a class="item" href={teamHref(row.ref)} aria-current={row.ref === ref ? 'page' : undefined}>
              <span class="item-name">{row.title}</span>
              <span class="item-line">{listLine(row)}</span>
              <span class="item-state"><span class="status-pill {WAIT_PILL[word.tone]}">{word.text}</span></span>
            </a>
          </li>
        {/each}
      </ul>
      {#if (list.total ?? rows.length) > rows.length}<p class="list-note">Showing the newest {rows.length} of {list.total}.</p>{/if}
    </nav>

    {#if ref !== null}
      <div class="detail" id="team-pane" tabindex="-1" role="group" aria-label={goal?.title ?? ref}>
        <a class="back" href={LIST_HREF}>All teams</a>
        {#if missing}
          <section class="card" role="status">
            <p class="empty">{asked === null ? `There is no goal ${ref} here.` : `${ref} has no session ${asked} with a team.`} Choose a team from the list.</p>
          </section>
        {:else if answer && !answer.team && answer.sessions.length === 0}
          <section class="card" role="status">
            <p class="empty">{NO_TEAM_TEXT} <a class="to-goal" href={routeHref('goals', ['g', ref])}>{GOAL_OF_TEAM_LABEL}</a></p>
          </section>
        {:else if goal && answer}
          {#key goal.id}
            <TeamPane {goal} {answer} {options} now={clock} {reading} onChanged={changed} />
          {/key}
        {:else if $team.error && !answer}
          <section class="card" role="alert"><p class="empty">Could not load {ref}: {refusalText($team.error, 'see')}</p></section>
        {:else if goalError}
          <section class="card" role="alert"><p class="empty">Could not load {ref}: {refusalText(goalError, 'see')}</p></section>
        {:else}
          <p class="empty">Loading…</p>
        {/if}
      </div>
    {/if}
  </div>
{:else if $page.error}
  <div class="notice" role="alert">Could not load the teams: {refusalText($page.error, 'see')}</div>
{:else}
  <p class="empty">Loading…</p>
{/if}

<style>
  .view-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; flex-wrap: wrap; margin-bottom: 1.25rem; }
  .head-right { display: flex; align-items: center; gap: 0.75rem; flex-wrap: wrap; }
  .subtitle { font-size: 0.8125rem; color: var(--muted); margin: 0; }
  h2 { font-size: 0.9375rem; font-weight: 650; margin: 0 0 0.375rem; }
  .notice { padding: 0.875rem 1rem; border-radius: var(--card-radius-sm); background: var(--warn-bg);
    border: 1px solid var(--warn-border); font-size: 0.8125rem; margin-bottom: 1rem; }
  .notice p { margin: 0; }
  .card { background: var(--surface); border: var(--card-border); border-radius: var(--card-radius); box-shadow: var(--card-shadow);
    padding: 1.125rem 1.25rem; min-width: 0; }
  .none { max-width: 40rem; }
  .none p { font-size: 0.875rem; color: var(--muted); margin: 0; max-width: 60ch; }
  .none .actions { margin-top: 0.875rem; }
  .off { font-size: 0.75rem; color: var(--warn-text); margin: 0.625rem 0 0; }
  .none .off { font-size: 0.8125rem; color: var(--warn-text); margin-top: 0.5rem; }
  .off a { color: var(--accent-text); }
  .stale { font-size: 0.8125rem; color: var(--warn-text); margin: 0 0 0.75rem; overflow-wrap: anywhere; }

  .split { display: grid; grid-template-columns: 17rem minmax(0, 1fr); gap: 1.25rem; align-items: start; }
  .detail { min-width: 0; }
  .list { position: sticky; top: 1.5rem; padding: 0.75rem; max-height: calc(100vh - 3rem); overflow-y: auto; }
  .list ul { list-style: none; margin: 0.625rem 0 0; padding: 0; display: flex; flex-direction: column; gap: 2px; }
  .list .off { margin: 0.625rem 0.625rem 0; }
  .item { display: flex; flex-direction: column; gap: 0.1875rem; padding: 0.5625rem 0.625rem; border-radius: var(--radius-sm);
    color: var(--text); text-decoration: none; transition: background var(--transition); }
  .item:hover { background: var(--wash); }
  .item[aria-current='page'] { background: var(--bg); }
  .item:focus-visible, .back:focus-visible { outline: 2px solid var(--focus-ring); outline-offset: 2px; }
  .item-name { font-size: 0.875rem; font-weight: 600; line-height: 1.35; overflow-wrap: anywhere; }
  .item-line, .list-note { font-size: 0.75rem; color: var(--muted); }
  .list-note { margin: 0.5rem 0.625rem 0; }
  .item-state { display: flex; margin-top: 0.125rem; }
  .back { display: none; align-items: center; min-height: 2.75rem; margin-bottom: 0.25rem; font-size: 0.875rem;
    color: var(--accent-text); text-decoration: none; border-radius: var(--radius-sm); }
  .back:hover { text-decoration: underline; }
  .empty { color: var(--muted); font-size: 0.875rem; text-align: center; padding: 1rem 0; margin: 0; overflow-wrap: anywhere; }
  .to-goal { color: var(--accent-text); }
  .list:focus, .detail:focus, .page-h1:focus { outline: none; }
  @media (max-width: 1040px) {
    .split { grid-template-columns: minmax(0, 1fr); }
    .list { position: static; max-height: none; }
    .split.picked .list { display: none; }
    .back { display: inline-flex; }
  }
  @media (max-width: 768px) {
    .item { min-height: 2.75rem; }
  }
</style>
