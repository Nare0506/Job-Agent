# Share your dashboard with a friend, view only

A live, view-only copy of the dashboard behind a password. Every minute it is made again from the
dashboard itself, so new results, design changes and new charts show up there without any extra step.
An open page refreshes itself.

It has no controls, and none of the agent's code runs behind it, so nothing can be started or
submitted from it. Your resume, cover letters, contact details, saved answers, match reasons, notes,
recruiters' addresses, email drafts and run output are never sent to it. The real dashboard stays private.

1. **Open the door.** In [Google Cloud](https://console.cloud.google.com/compute/instances), click
   your server, **Edit**, tick **Allow HTTPS traffic**, then **Save**.
2. **Turn the page on.** On the server, from a checkout that has this folder:
   `bash share/jobastra-share.sh install`. It prints the link, username and password.

Later, on the server:

| Command | What it does |
| --- | --- |
| `jobastra-share off` | Takes the page off the internet |
| `jobastra-share on` | Puts it back, with the same password |
| `jobastra-share password` | Asks for a new password, or makes a random one; the old one stops working |

After 10 wrong passwords in 10 minutes, an address is blocked for an hour.

The page lives in `/opt/jobastra-share` and `/var/www/jobastra-share` and changes nothing in the
`job-agent` folder. How it works is described at the top of `jobastra-share.sh` and `export.py`.

## When you add a section to the dashboard

A new section stays hidden on the shared page until `export.py` says what may be shown. Add it to
`SECTIONS` and `PUBLIC` there (pick only fields a stranger may see), or to `HIDDEN`. A test in
`tests/test_share.py` fails until one of the two is done. The server uses this folder's `export.py`
after a `git pull`, so nothing has to be installed again.
