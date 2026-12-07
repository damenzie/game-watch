# Game Watch UK

Twice a day a GitHub Action runs `scripts/update.py`, which writes `docs/data.json`.
`docs/index.html` (served by GitHub Pages) reads that file.

## Setup
1. Create a new GitHub repo and upload everything in this folder (keep the paths).
2. Settings > Pages > Deploy from branch > `main` and folder `/docs`.
3. Actions tab > "Update Game Watch" > Run workflow. Open the run log and look for `[warn]` lines.
4. Optional phone alerts: install the ntfy app, pick a private topic name, then add it as a repo secret called `NTFY_TOPIC` (Settings > Secrets and variables > Actions).
5. Put games you care about in `watchlist.json`, e.g. `{"titles": ["Hades II"], "min_discount": 30}`.

## Notes
- Epic, Steam, Game Pass and CheapShark endpoints are unofficial and can change. Each source fails on its own without stopping the rest.
- Game Pass arrivals/departures are detected by comparing daily snapshots of the catalogue; the first run only records a baseline.
- Leaving dates come from Xbox Wire (best-effort parse) plus the hand-edited `docs/manual.json`.
- CheapShark prices are in US dollars; Steam prices are in pounds.
