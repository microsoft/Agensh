<h1 align="center">Agensh: A Decentralized, Scalable Multiagent Harness</h1>

<p align="center">
  <a href="https://aka.ms/Agensh-v1-5"><img src="https://img.shields.io/badge/Agensh%201.5-Blog%20Post-blue?logo=githubpages" alt="Agensh 1.5 Blog Post"></a>
  <a href="https://aka.ms/Agensh"><img src="https://img.shields.io/badge/Agensh%201.0-Project%20Page-yellow?logo=githubpages" alt="Agensh 1.0 Project Page"></a>
  <a href="https://arxiv.org/abs/2609.26781"><img src="https://img.shields.io/badge/Agensh%201.0-Paper-red?logo=arxiv" alt="Agensh 1.0 Paper"></a>
</p>

### News

🎉 **2026-12-15:** We release **Agensh 1.5** with its [blog post](https://agens-blog.github.io/blog/agensh-1-5/).

⚙️ **2026-10-29:** **Agensh** now supports [Copilot](https://github.com/github/copilot-cli), [Codex](https://github.com/openai/codex), [Claude Code](https://github.com/anthropics/claude-code), and [Pi](https://github.com/earendil-works/pi) as single-agent backends.

🚀 **2026-10-24:** We open-sourced **Agensh**, including the harness, experiment launch
scripts, and [reproduction guide](REPRODUCE.md).

📢 **2026-09-22:** We published the **Agensh** [preprint](https://arxiv.org/abs/2609.26781) on arXiv.

## Overview

**Agensh is a self-organized multi-agent harness that scales to 1,024 agents.**
Agents discover and claim sub-tasks, share findings, verify results and
merge progress asynchronously, without a central orchestrator. A shared
workspace, message interface and shared context connect each agent's local
progress to the team.

We evaluated Agensh on the five hardest ProgramBench tasks
using GPT-5.6-sol with high reasoning effort, a six-hour budget and no Internet access.
Agents rebuild reference programs from behavioral observations and bundled
documentation. Across the 5 evaluated tasks, the mean final test-pass rate rises
from **19.31% with 1 agent** to **28.78% with 128 agents**, an improvement of
approximately **49% relative**. Larger teams also reach comparable pass rates
sooner. On **Pandoc**, the final test-pass rate rises from **33.89% with 1 agent**
to **50.94% with 128 agents** and **55.06% with 1,024 agents** under the same
six-hour budget. We find that self-organized peer coordination, integration
workflows and specialized roles gradually emerge as the team grows.

With GPT-6.1-sol at high reasoning effort, the six-hour Pandoc test-pass
rate rises from **56.19% with 1 agent** to **79.59% with 32 agents**, a relative
improvement of **41.64%**.

![Pandoc scaling results for GPT-5.6-sol and GPT-6.1-sol at high reasoning effort, with emergent coordination workflows and specialized roles](demo/pandoc_results.png)

## Watch 1,024 agents work together

[![Animated replay of 1,024 agents cooperating through Gitea, Mattermost and shared context](demo/agensh_demo_1024.gif)](https://agens-harness.github.io/project/replay.html)

## Agensh 1.5

**Agensh 1.5 further shows that multi-agent intelligence advances the cost-performance Pareto frontier.**
We evaluated it on the five hardest ProgramBench tasks with Claude Opus 5.5 (xhigh,
Claude Code harness) and GPT 6.1 Sol (high, Codex harness), each running a single
agent or a team of 16 agents. Every run gets the same 96 agent-hours (1 agent for
96h, 16 agents for 6h), and the Pareto frontiers are calculated from the test-pass
rate and the token budget spent at each sixth of those agent-hours. Agensh improves both the
cost-performance Pareto frontier and time-performance Pareto frontier compared to a
single agent.

![Two panels of mean test-pass rate over the five hardest ProgramBench tasks against token budget for Agensh 1.5 with 1 and 16 agents, at each sixth of a 96 agent-hour budget: GPT 6.1 Sol on the left, Claude Opus 5.5 on the right. In each, a green curve, labelled 16 agents, connects the model's Pareto frontier of its 16-agent checkpoints, over a light gray curve, labelled 1 agent, through its single agent's checkpoints, with the area under it shaded.](demo/pareto-mean.svg)

![Two panels of mean test-pass rate over the five hardest ProgramBench tasks against wall time (hours, linear scale) for Agensh 1.5 with 1 and 16 agents, at each sixth of a 96 agent-hour budget: GPT 6.1 Sol on the left, Claude Opus 5.5 on the right. In each, a green curve, labelled 16 agents, connects the model's time-performance Pareto frontier of its 16-agent checkpoints, from 1 to 6 hours, left of a gray curve, labelled 1 agent, through its single agent's checkpoints, from 16 to 96 hours, with the area under it shaded.](demo/pareto-time.svg)

## How it works

![Agensh cooperation loop: gather context, claim a sub-task, take action, verify results and merge progress asynchronously through shared workspace, messaging and context](demo/loop.png)

**Agensh defines the multi-agent cooperation loop.**
Workers concurrently gather context, claim sub-tasks, take action, verify results
and merge progress in a self-organized manner, repeating until the user’s goal
is achieved. All workers proceed asynchronously and share progress through the
infrastructure.
[Gitea](https://about.gitea.com/) provides the shared workspace,
[Mattermost](https://mattermost.com/) provides the messaging interface, and the
shared context mechanism is adapted from [DeLM](https://github.com/yuzhenmao/DeLM).
We support [Copilot](https://github.com/github/copilot-cli), [Codex](https://github.com/openai/codex),
[Claude Code](https://github.com/anthropics/claude-code), and [Pi](https://github.com/earendil-works/pi) as underlying single-agent harnesses.

## Repository structure

The codebase is organized into three levels.

| Directory | Contains | Guide |
|---|---|---|
| [`core/`](core/README.md) | Shared multi-agent infrastructure | [core/README.md](core/README.md) |
| [`skills/`](skills/README.md) | Custom plugins | [skills/README.md](skills/README.md) |
| [`tasks/`](tasks/README.md) | Task-specific scripts | [tasks/README.md](tasks/README.md) |

## Reproducing the experiments

See [Reproduction guide](REPRODUCE.md): end-to-end reproduction guide for Agensh 1.5
ProgramBench and DeepSWE-Hard experiments (smoke, multi-agent and single-agent runs, and canonical/Harbor scoring).

## Citation

If you use Agensh in your work, please cite:

```bibtex
@article{zhan2026agensh,
  title   = {Agensh: Scaling Organizational Intelligence to 1,024 Agents},
  author  = {Zhan, Zhihao and Song, Ting and Dong, Li and Huang, Shaohan and Lian, Jianxun and Xia, Yan and Wei, Furu},
  journal = {arXiv preprint arXiv:2609.26781},
  year    = {2026},
  url     = {https://arxiv.org/abs/2609.26781}
}
```

## License and contributing

Code is licensed under the [MIT License](LICENSE). See the
[contribution guidelines](REPRODUCE.md#contributing),
[security policy](SECURITY.md),
[support information](REPRODUCE.md#security-and-support), and
[trademark guidance](REPRODUCE.md#trademarks).
