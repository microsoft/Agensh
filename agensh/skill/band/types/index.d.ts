// What the band keeps for the session: what `agensh bar --json` last said of the runs the session started
// (agensh/bar.py, record).

export type BarAgent = {
  name: string
  state: 'starting' | 'working' | 'idle' | 'failing' | 'retired'
  text: string
  quiet: boolean
  used: string
  error?: string
}

// What an agent said, as the box below the agents shows it: `[worker 2]: ...`.
export type BarMessage = {
  worker: string
  text: string
}

// Where the user looks at the run's work, its repository in Gitea: the plain address, and the link that signs them in there.
export type BarGitea = {
  address: string
  link: string
}

export type BarRun = {
  task: string
  run: string
  headline: string
  agents: BarAgent[]
  summary: string
  used: string
  messages: BarMessage[]
  gitea?: BarGitea | null
  hides_links?: boolean
}

export type Bar = { home: string; runs: BarRun[] }

declare module 'claude-code' {
  interface PluginState {
    agensh: { bar: Shaped<Bar | null> }
  }
}
