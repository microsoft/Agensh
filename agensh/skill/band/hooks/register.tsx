// The agents of a running Agensh team, above the prompt of the Claude Code session that started it: one line
// for each agent, as `agensh bar --json --session <id>` says it (agensh/bar.py), and below them a box with
// what they said last. The first line has the run's Gitea at its right, as a link that signs the user in.
//
// Every session of the user's loads this module, and a team is shown where it was started alone: the session's
// id is the one Claude Code gives the commands it runs, which `agensh start` records with the run.
//
// The command is asked every few seconds while a run of this session's is going. While none is, only the
// directory the runs are kept in is looked at, and the command is asked again when a run was added there, and
// once a minute. A session nobody is at asks nothing: a team's own workers are such sessions.

import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Bar, BarAgent, BarMessage, BarRun } from '../types'
import { AGENSH } from './installed'

const shown = atom({ plugin: 'agensh', key: 'bar' } as const, null, {
  shape: 'bar-3',
})

// How often the band looks, how many looks apart the command is asked while no run is going, and how many
// lines the band takes at most: for the agents, and more for the box of their messages (its two edges, and five
// messages), as far as that leaves half of the window; four agents and the whole box have room in any.
const LOOK_MS = 2000
const IDLE_LOOKS = 30
const MOST_ROWS = 12
const EDGES = 2
const BOX_ROWS = 7
const LEAST_ROWS = 13
const TITLE = '╭─ latest messages '

const MARKS = { working: '●', idle: '○', failing: '▲', retired: '·', starting: '◌' } as const
const COLORS = { working: 'success', failing: 'warning' } as const

const isText = (value: unknown): value is string => typeof value === 'string'

// What the command printed, when it is a bar: anything else is no bar (an older launcher, an error).
const parse = (text: string): Bar | null => {
  let value: unknown
  try {
    value = JSON.parse(text)
  } catch {
    return null
  }
  const bar = value as Partial<Bar> | null
  if (bar === null || typeof bar !== 'object' || !isText(bar.home) || !Array.isArray(bar.runs)) {
    return null
  }
  const runs = bar.runs.filter(
    (run): run is BarRun =>
      run !== null &&
      typeof run === 'object' &&
      isText(run.task) &&
      isText(run.headline) &&
      isText(run.summary) &&
      isText(run.used) &&
      Array.isArray(run.messages) &&
      run.messages.every(
        message => message !== null && typeof message === 'object' && isText(message.worker) && isText(message.text),
      ) &&
      Array.isArray(run.agents) &&
      run.agents.every(
        agent =>
          agent !== null &&
          typeof agent === 'object' &&
          isText(agent.name) &&
          isText(agent.text) &&
          isText(agent.used) &&
          isText(agent.state) &&
          agent.state in MARKS,
      ),
  )

  return { home: bar.home, runs }
}

// The agents that have a line when there is room for `rows` of them: the retired ones give way first, the
// oldest first, then the last of the others.
const fitting = (agents: readonly BarAgent[], rows: number) => {
  const kept = [...agents]
  let retired = 0
  let more = 0
  const needed = () =>
    kept.length + kept.filter(agent => agent.state === 'failing').length + (retired + more > 0 ? 1 : 0)
  for (const agent of agents) {
    if (needed() <= rows) {
      break
    }
    if (agent.state === 'retired') {
      kept.splice(kept.indexOf(agent), 1)
      retired += 1
    }
  }
  while (kept.length > 1 && needed() > rows) {
    kept.pop()
    more += 1
  }
  const parts = [retired > 0 ? `${retired} retired` : '', more > 0 ? `${more} more` : ''].filter(Boolean)

  return { kept, hidden: parts.length > 0 ? `… ${parts.join(' and ')} not shown (agensh status lists every agent)` : '' }
}

// The lines the agents of a run need, with the run's own and the team's.
const needs = (run: BarRun) => run.agents.length + run.agents.filter(agent => agent.state === 'failing').length + 2

// The newest messages that the box has room for in `rows` that it shares with the agents: these have the lines they
// need first, up to half of them, and four at least (the run's, an agent's, how many are not shown, the team's).
const latest = (run: BarRun, rows: number): readonly BarMessage[] => {
  const room = Math.max(0, rows - Math.min(needs(run), Math.max(4, Math.ceil(rows / 2))) - EDGES)

  return room === 0 ? [] : run.messages.slice(-room)
}

// How much of a run's line is what it is, at least, where its Gitea stands beside it.
const HEAD_COLUMNS = 34

// What Claude Code makes a link of: an address of the web, or one of this host by its name.
const target = (link: string) => link.replace(/^http:\/\/127\.0\.0\.1(?=[:/])/, 'http://localhost')
const isTarget = (link: string) => /^(https:\/\/|http:\/\/localhost[:/])/.test(link)

// The run's Gitea as it stands on its line, as far as there is room for it: by its address, behind which is the link that
// signs the user in, or by its name alone; and where the terminal hides no link, by the link itself.
const place = (run: BarRun, width: number) => {
  if (!run.gitea) {
    return null
  }
  const { address, link } = run.gitea
  const isHidden = run.hides_links === true && isTarget(target(link))
  const choices = isHidden
    ? [{ label: 'Gitea: ', text: address }, { label: '', text: 'Gitea' }]
    : [{ label: 'Gitea: ', text: link }, { label: 'Gitea: ', text: address }]
  const chosen = choices.find(({ label, text }) => HEAD_COLUMNS + 2 + label.length + text.length <= width)

  return chosen === undefined ? null : { ...chosen, link: isHidden ? target(link) : null }
}

// What the band knows between two looks. A reload starts it over: the next look asks again. `sessions` are
// the ids this window has had: a `/clear` goes on under a new one, and the team started before it stays.
const watch = { isReading: false, isGoing: false, looks: 0, runsSeen: -1, sessions: [] as string[] }

async function ask($: EngineInterface) {
  if (watch.isReading) {
    return
  }
  watch.isReading = true
  try {
    const session = await $.session.id()
    if (!watch.sessions.includes(session)) {
      watch.sessions.push(session)
    }
    const { exitCode, stdout } = await $.process.run(
      [AGENSH, 'bar', '--json', ...watch.sessions.flatMap(id => ['--session', id])],
      { timeoutMs: 20_000 },
    )
    const bar = exitCode === 0 ? parse(stdout) : null
    watch.isGoing = bar !== null && bar.runs.length > 0
    const said = JSON.stringify(bar)
    await update($, shown, last => (JSON.stringify(last) === said ? last : bar))
  } catch {
    // The command is not there, or did not end in time: nothing is shown, and it is asked again later.
    watch.isGoing = false
    await update($, shown, last => (last === null ? last : null))
  } finally {
    watch.isReading = false
  }
}

// Whether a run was added where the runs are kept since the last look.
async function hasNewRun($: EngineInterface) {
  const bar = await read($, shown)
  if (bar === null) {
    return false
  }
  try {
    const { mtimeMs } = await $.fs.stat(`${bar.home}/runs`)
    const isNew = watch.runsSeen >= 0 && mtimeMs !== watch.runsSeen
    watch.runsSeen = mtimeMs

    return isNew
  } catch {
    // No run has ever been started here: the directory's first appearance is a new run too.
    watch.runsSeen = 0

    return false
  }
}

async function look($: EngineInterface) {
  watch.looks += 1
  if (watch.isGoing || watch.looks % IDLE_LOOKS === 0 || (await hasNewRun($))) {
    await ask($)
  }
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    if (e.isInteractive) {
      void ask($)
      $.clock.every(LOOK_MS, () => void look($))
    }

    return next(e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const bar = await read($, shown)
    if (e.props.hasSurvey || bar === null || bar.runs.length === 0) {
      return next(e)
    }
    const { Box, Link, Text } = $.ui.resolve(e)
    // Each run has its own line and its team's, and one agent's at least: as many runs as there is room
    // for so, and a line for the rest. The agents share what is left.
    const isTalking = bar.runs.some(run => run.messages.length > 0)
    const half = Math.floor((e.viewport?.rows ?? 0) / 2)
    const most = isTalking ? Math.max(LEAST_ROWS, Math.min(MOST_ROWS + BOX_ROWS, half)) : MOST_ROWS
    const rows = Math.min(most, e.props.maxRows)
    const runs = bar.runs.slice(0, Math.max(1, Math.floor((rows - (bar.runs.length * 3 > rows ? 1 : 0)) / 3)))
    const more = bar.runs.length - runs.length
    const share = Math.floor((rows - (more > 0 ? 1 : 0)) / runs.length)
    const width = e.props.bodyColumns

    return (
      <Box flexDirection="column" width={e.props.bodyColumns}>
        {runs.map(run => {
          const messages = latest(run, share)
          const { kept, hidden } = fitting(run.agents, Math.max(1, share - 2 - (messages.length > 0 ? messages.length + EDGES : 0)))
          const names = Math.min(30, Math.max(0, ...kept.map(agent => agent.name.length)))
          const gitea = place(run, width)

          return (
            <Box flexDirection="column">
              <Box flexDirection="row">
                <Box flexGrow={1} flexShrink={1}>
                  <Text dimColor wrap="truncate-end">
                    {run.headline}
                  </Text>
                </Box>
                {gitea !== null && (
                  <Box flexDirection="row" flexShrink={0}>
                    <Text dimColor>
                      {'  '}
                      {gitea.label}
                    </Text>
                    {gitea.link !== null && Link !== undefined ? <Link href={gitea.link} label={gitea.text} /> : <Text>{gitea.text}</Text>}
                  </Box>
                )}
              </Box>
              {kept.map(agent => (
                <Box flexDirection="column">
                  <Box flexDirection="row">
                    <Box flexShrink={0}>
                      <Text color={COLORS[agent.state as keyof typeof COLORS]} dimColor={agent.state === 'retired' || agent.state === 'starting'}>
                        {' '}
                        {MARKS[agent.state]}{' '}
                      </Text>
                      <Text dimColor={agent.quiet} wrap="truncate-end">
                        {agent.name.slice(0, names).padEnd(names)}
                        {'  '}
                      </Text>
                    </Box>
                    <Box flexGrow={1} flexShrink={1}>
                      <Text dimColor={agent.quiet} wrap="truncate-end">
                        {agent.text}
                      </Text>
                    </Box>
                    {agent.used !== '' && (
                      <Box flexShrink={0}>
                        <Text dimColor={agent.quiet}>
                          {'  '}
                          {agent.used}
                        </Text>
                      </Box>
                    )}
                  </Box>
                  {agent.state === 'failing' && (
                    <Text color="warning" wrap="truncate-end">
                      {'    ⎿ '}its prompts fail, and are tried again: {agent.error ?? ''}
                    </Text>
                  )}
                </Box>
              ))}
              {hidden !== '' && (
                <Text dimColor wrap="truncate-end">
                  {'   '}
                  {hidden}
                </Text>
              )}
              <Box flexDirection="row">
                <Box flexGrow={1} flexShrink={1}>
                  <Text dimColor wrap="truncate-end">
                    {' '}
                    {run.summary}
                  </Text>
                </Box>
                {run.used !== '' && (
                  <Box flexShrink={0}>
                    <Text dimColor>
                      {'  '}
                      {run.used}
                    </Text>
                  </Box>
                )}
              </Box>
              {messages.length > 0 && (
                <Box flexDirection="column">
                  <Text dimColor wrap="truncate-end">
                    {TITLE}
                    {'─'.repeat(Math.max(0, width - TITLE.length - 1))}╮
                  </Text>
                  {messages.map(message => (
                    <Box flexDirection="row">
                      <Box flexShrink={0}>
                        <Text dimColor>{'│ '}</Text>
                      </Box>
                      <Box flexGrow={1} flexShrink={1}>
                        <Text wrap="truncate-end">
                          [worker {message.worker}]: {message.text}
                        </Text>
                      </Box>
                      <Box flexShrink={0}>
                        <Text dimColor>{' │'}</Text>
                      </Box>
                    </Box>
                  ))}
                  <Text dimColor wrap="truncate-end">
                    ╰{'─'.repeat(Math.max(0, width - 2))}╯
                  </Text>
                </Box>
              )}
            </Box>
          )
        })}
        {more > 0 && (
          <Text dimColor wrap="truncate-end">
            {' '}… {more} more {more === 1 ? 'run' : 'runs'} of this session (agensh bar lists them)
          </Text>
        )}
      </Box>
    )
  })
}
