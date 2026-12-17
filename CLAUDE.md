# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Git workflow

- Two long-lived branches: `dev`, where work happens, and `n3ppy`, the default branch and what the server runs. Merging into `n3ppy` deploys it.
- Always work on the `dev` branch. Before making changes, check the current branch (`git branch --show-current`) and switch to `dev` if not already on it.
- Never commit or push to `n3ppy`. The user reviews work on `dev` and merges it into `n3ppy` themselves, which deploys it.

## Commit messages

- Use conventional commit prefixes: `feat:`, `fix:`, `docs:`, `ref:`, `perf:`, `test:`, `chore:`, etc.
- Keep commit messages brief — a single short subject line only, no description/body.
- Uses tages for milestones speced in PLAN (M1, M2, M3 etc...)
