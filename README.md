# claud-todo-demo

## Claude Code usage dashboard

Reads your local Claude Code logs (read-only) and writes one offline `dashboard.html`.
Needs Python 3.8+ and nothing else.

```sh
python usage_dashboard.py          # on Windows you can also use: py usage_dashboard.py
```

Then open `dashboard.html`. Re-run any time for fresh numbers.

- Show what you paid: `--paid 1200` (shown as typed; nothing is calculated from it).
- Logs elsewhere: `--logs PATH`. Other output file: `--out FILE`.
- Claude Code deletes old local logs after about 30 days by default (`cleanupPeriodDays` in `~/.claude/settings.json`).
- Messages the app marks as not typed are left out and reported.
- A streak stays current until a whole day passes with no activity.
- Cross-check the token totals with `npx ccusage@latest daily`.
