# IREV upload tracker

I built this to keep a timed record of what INEC uploads to its result viewing portal, IReV, for the 2027 general elections. It reads only the public portal API. It does not log in, does not scan the portal, and does not send anything to it.

The page shows:

- how many polling unit result sheets are on the portal for each election, against the number of polling units in that election
- the time each check ran, so a slow upload can be shown clearly
- new sheets as they appear, and sheets that later change to a different image for the same polling unit

## What it can show

- polling units with no sheet on IReV, and how long after voting that stays true
- sheets that appear late
- sheets that are replaced after upload, with both image links kept
- a timeline of upload counts, kept in `docs/data/timeline.csv`

## What it cannot show

- whether the figures written on a sheet are correct. Reading handwritten figures reliably is not something this tool tries to do. A person has to check the image.
- who uploaded a sheet
- ward, local government and state collation forms. INEC publishes only polling unit sheets (EC8A) on IReV. INEC has said it cannot publish those levels for the 2027 election.

## How it runs

`track.py` uses only the Python standard library.

```
python3 track.py                # one tracking run
python3 track.py --include-mock # include INEC mock exercises, for testing the tool
```

A GitHub Action in `.github/workflows/track.yml` runs the script every 5 minutes and commits the data files under `docs/data/`. GitHub Pages serves the page from `docs/`.

Files written by each run:

- `docs/data/status.json` - current counts per election
- `docs/data/events.json` - new and replaced sheets, with times and links
- `docs/data/timeline.csv` - count history
- `docs/data/state.json` - what has already been seen, so a sheet is reported once

## Limits to be honest about

- GitHub's scheduled jobs can run late when it is busy. Times in the files are when the tracker actually checked.
- Counts come from the portal's per-election stats, and detail comes from its latest-uploads feed, which returns the most recent 100 documents.
- If the portal changes its address or API, the tracker stops and says so in the log.

Emmanuel Awoyo
