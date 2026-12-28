---
name: agensh
description: Run a task with a team of ${HARNESS_NAME} agents (Agensh). The team works in one Gitea repository, talks on Mattermost and shares what it learns on a shared context board; this skill starts those, launches the workers, sends them the user's request as their kickoff, and returns the team's result when every worker has finished. Use it when the user asks for an agent team, several agents or Agensh to do a task, or to go on with an earlier Agensh task.
---

# Agensh: one task, a team of agents

Agensh runs a task with a team of worker agents. Each worker is a ${HARNESS_NAME} session of its own on this
system, started as the user, with the user's own login and configuration. The team coordinates through three
services that this skill starts on this host:

- **Gitea** holds the team's repository (`<task>/main`). It is long-running: it stays up between tasks and
  keeps every task's repository, so the user can look at the current task and at every earlier one.
- **Mattermost** is the team's chat. Every run gets a new, empty one.
- **The shared context board** is the team's memory: short notes every worker reads. A new task
  starts with an empty board; a task that is continued starts with the notes it left.

You are the team's launcher, not one of its workers: you start the run, wait for it and report its result.
Everything is done with one command, `${AGENSH}`.

## 1. Write the request

The workers see nothing of your conversation. Write what the user asked for into a file, in the user's own
words where you can, with everything a worker needs to do the task without asking: the goal, what is in and
out of scope, constraints, how the result will be judged, and the files or commands that matter. This text
is sent to every worker as its kickoff message. It is the task.

## 2. Start the run

```bash
${AGENSH} start --harness ${HARNESS} --task <name> --request-file <file>
```

- `--task <name>` names the task: lower-case letters, digits and hyphens, at most 32 characters
  (`fix-login-timeout`). Its Gitea organization, its repository and its board are kept under this name.
- **A new task** gets a clean state: a new organization and repository in Gitea, an empty board, a new chat.
  When you are in a git repository (or pass `--repo <dir>`), the team's repository starts from that
  repository's `HEAD`, so commit what the team should see; `--no-repo` starts from an empty repository.
- **To go on with an earlier task**, pass its name and `--continue`: the team gets the task's Gitea
  repository as the last run left it and the board's earlier notes, and a new chat. Use this when the user
  refers to earlier Agensh work ("continue", "also add", "fix what the team did"); `${AGENSH} tasks` lists
  the tasks there are. The request you send is the new kickoff, so say in it what is to be done now.
- **Team size.** Pass `--workers <n>` only when the user named a number of agents. Without it the team has
  the default size.
- Optional: `--hours <h>` ends the run after that time whatever the workers are doing (their kickoff says
  how long the run is; add `--skills deadline` so that they are told again as the end approaches). The
  workers have the model and the reasoning effort of this session; pass `--model <model>` or `--effort
  <level>` only when the user named another for the team. `start` prints which they got.

`start` returns once the team is running. It starts Gitea if it is not running, a new Mattermost and the
board, creates the workers' accounts, launches the workers and sends each of them the request as a direct
message. It prints the task's repository URL, where Gitea and the run's Mattermost are and whether both answer,
and where the run keeps its files.

If `start` says that the run did not start, tell the user the reason it gives. Do not do the task yourself in
the team's place unless the user says so.

## 3. Tell the user where to watch the team

You must put the two sign-in links that `start` printed, Gitea's and Mattermost's, into the chat: in a message of
your own to the user, before you wait. That `start` printed them is not enough: what a command prints is folded away
in the user's interface, and they do not see it there. Give each link whole and unchanged, on a line of its own:

```
Gitea: <the sign-in link that start printed for Gitea>
Mattermost: <the sign-in link that start printed for Mattermost>
```

A link opens the sign-in page with the user's account filled in, and
they only press the button. Do this every time and do not leave it for the final report: the Mattermost is
gone when the run ends. The same goes for any link the user asks for later (`status` and `gitea status` print them
again): into the chat with it. The links hold the password behind the `#`: they are for this user, in this
conversation. Do not write them into a file, a commit, an issue or the team's request, and name the servers
by their plain addresses everywhere else, the final report included. Say as well
that `${AGENSH} watch <name>`, in a terminal of the user's own, shows the team's agents live: one line each,
with what the agent has claimed and the tokens it has used, and below them what the agents said last.

## 4. Wait for the workers to finish

A run lasts until every worker has retired with nothing left to do, or until the workers that are left have been
idle for a few minutes; they are then stopped. That can take from minutes to hours.
Wait with

```bash
${AGENSH} wait <name> --timeout 540
```

and repeat it until it exits with status 0. While it waits, it prints a line for each agent: what the agent has claimed on
the board (`Exploring...` before its first claim, `retired` once its session is over) and the tokens it has used. An agent
that takes a retired one's place gets a line of its own.

Its exit status says how the run stands:

| Status | The run | What to do |
|---|---|---|
| 0 | has ended | go on with step 5 |
| 3 | goes on, and the team is working | wait again |
| 4 | goes on, but the team stands still | find out why (below) |
| 5 | goes on, but errors have stopped one or more workers | find out what is wrong (below) |
| any other | has failed, with the reason it prints | tell the user the reason, then go on with step 5 |

**Status 4: the team stands still.** Every worker that is left has ended its turn without retiring, and nothing had happened
for five seconds. The run has asked them why, and asks again; often they then go on or retire. Before you wait again, read what
the workers said last (it is printed; `${AGENSH} messages <name>` has all of it, also what they answered), and compare it
with the request and with what is on the team's `main`. Then:

- They go on or retire: wait again.
- A worker waits for an answer that nobody is left to give, or has misunderstood what is left to do: say what is to be done
  with `${AGENSH} tell <name> --file <file>`, and wait again.
- Only the user can answer the question: ask the user.
- The task is done: end the run with `${AGENSH} stop <name>`.

**Status 5: errors have stopped workers.** They have `▲` or `!` before their lines. `wait` prints what their harness said and
where its logs are. Each worker is tried again by itself, but read these logs before you wait again. Then:

- It passes by itself (a provider that is busy): wait again.
- Only the user can mend it (a login that has run out, a budget that is spent, a model that they may not use): tell them what
  the harness said and what they can do.
- It is about one worker's session: use `${AGENSH} tell`, or replace the worker with `${AGENSH} add <name> 1` and then
  `${AGENSH} remove <name> <worker>`.

**While the team works**, do not do its work yourself. When the user

- adds something or changes their mind, write that into a file, in the user's own words, and pass it on with
  `${AGENSH} tell <name> --file <file>`. Every worker is interrupted, whatever it is doing, and goes on with its work with
  the message before it.
- asks for more agents or for fewer, and only then, change the size of the team with `${AGENSH} add <name> <n>` or
  `${AGENSH} remove <name> <worker>`. Tell the user what a removed worker had not merged, which `remove` prints.
- asks you to stop the team, run `${AGENSH} stop <name>`. The workers are stopped, and what is on the team's `main` so far
  becomes the result.

## 5. Return the result

When `wait` exits with 0 it prints the result; `${AGENSH} result <name>` prints it again. The result is the
team's `main` branch:

- if the task started from a git repository, the branch `agensh/<name>` in that repository holds it (the
  working tree is not touched): review it with `git log` and `git diff HEAD...agensh/<name>`, and merge it
  only if the user asked for that. When that branch is checked out or has commits of the user's own, it is
  left as it is and the result names the ref that holds the team's `main` instead;
- otherwise it is a checkout whose path the result names.

Report to the user what the team did (the result lists the merged pull requests, the team's own notes, and
each agent's last claim and the tokens it used), where the result is, how the run ended, and the Gitea URL
where the repository, its pull requests and issues can be read. Check the result against the request before you call it done: if something is missing, say so,
and offer to continue the task.

**Then clean up**, also when the run failed or was stopped. Agensh stops the workers' own processes, but not the containers,
`systemd --user` units and tmux windows that they started. Look for those that came up during the run (`docker ps -a`,
`systemctl --user list-units`, `tmux list-windows -a`). Remove one only when the workers' messages or session records show
that a worker started it, and the request did not ask to keep it. Leave everything else, images and volumes too. Tell the
user what you removed and what you are not sure about.

## Other commands

```bash
${AGENSH} status <name>     # the team's agents now (each one's claim and tokens), and where its Gitea and Mattermost are
${AGENSH} watch <name>      # the same lines, live, until the run ends: for a terminal of the user's own
${AGENSH} messages <name>   # what the agents said, whole, in every run of the task, also after its end
${AGENSH} tell <name> --file <file>   # a message from the user to every worker, which interrupts it
${AGENSH} add <name> <n>    # more agents for the team while it works: `add <name> 4` is four more
${AGENSH} remove <name> <worker>      # one agent less, at once (`worker5`); nobody takes its place
${AGENSH} tasks             # every task, with its repository URL and its runs
${AGENSH} gitea status      # where Gitea is, and the user's sign-in link for it
${AGENSH} gitea start       # start Gitea alone (start does this itself); `gitea stop` stops it
${AGENSH} help              # the commands; `<command> --help` lists a command's options
```

## Notes

- The commands talk to services on this host and keep their state under `${AGENSH_HOME}`. If your shell runs in
  a sandbox that blocks either, run them outside it.
- One run at a time per task; different tasks can run side by side.
- Workers run with the user's permissions and without asking: start a team only for a task the user
  asked a team to do.
