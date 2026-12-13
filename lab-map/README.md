# lab-map — public "state of the lab" page

`lab.toml` (hand-kept, public-safe) + live status from the M920q → one self-contained
HTML page → pushed to the GitHub Pages repo at `/lab/` after every commit to this repo
(`lab-map.path`, 90 s settle) and every Sunday 09:30 (`lab-map.timer`). Running containers that
`lab.toml` doesn't list appear automatically under "Also running"; timestamp-only changes aren't pushed.

Live sources (all best-effort): TCP probes per host (vult reports Fedora vs Windows/gaming),
`docker ps` (green dot = container seen), `tailscale status --json` (online/offline only),
Prometheus `up`. Tailscale IPs, users, tags and domains are never rendered; the build refuses
to write a page containing a 100.64/10 address.

## Install (M920q)
1. `ssh-keygen -t ed25519 -f ~/.ssh/site_deploy -N ""` → add the .pub as a **write** deploy key on the Pages repo.
2. `sudo install -m 0640 -o root -g havok lab-map/publish.env.example /etc/lab-map.env` and edit it.
3. Add both units in `host/m920q/` to `host/manifest/m920q.txt`, commit, `sudo host/install.sh apply`.
4. First run by hand (accepts GitHub's host key): `lab-map/publish.sh`
5. `sudo systemctl enable --now lab-map.timer lab-map.path`

## Day to day
- Edit `lab.toml` when hardware/plans change (roadmap, restore-test dates, UPS).
- Preview without publishing: `python3 lab-map/build.py --out /tmp/lab.html`
- Debug data: `cat ~/.local/state/lab-map/live.json`
- Manual run: `sudo systemctl start lab-map.service; journalctl -u lab-map -n 30`
