# Team rules

This file is the rule book for every worker on this project. It is written once
by `clk_harness.team_rules.write_rules` into `.clk/rules/AGENTS.md` and linked
into each worker's checkout under the name its own CLI reads (`CLAUDE.md`,
`GEMINI.md`, or `AGENTS.md` when neither applies).

## Replies between agents

Keep them terse: answer first, no greeting, no recap. Drop filler words and keep
every fact. Paths, commands, numbers and errors stay exact. Never drop a negation.

## Coding changes

Make the smallest change that fully solves the task. Reuse what already exists
instead of adding a second way to do the same thing. Finish every caller, test
and fixture the change touches. Tests and documentation are still required; a
smaller change does not mean a thinner one.

## Never

Never write a key value into a file, log, card or command: reference the variable
name only. Never touch secrets, credentials or another machine's files.
