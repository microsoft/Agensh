"""What belongs to one benchmark: its runner, its prompts and its skill pack (tasks/<benchmark>/skill_pack.py),
and beside them what the benchmarks' runners share (host.py on the host, entry.py in a team's container).

A package so that a skill config can build on a benchmark's pack by name
(`from tasks.programbench.skill_pack import config`, `from tasks.deepswe.skill_pack import config`), with
the checkout's root on the import path.
"""
