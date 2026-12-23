# Share your dashboard with a friend, view only

A copy of the dashboard behind a password: the totals, charts, job sites, daily runs and job list.
It has no controls, and none of the agent's code runs behind it, so nothing can be started or
submitted from it. Your resume, cover letters, contact details, saved answers, match reasons, notes
and run output are never sent to it. The real dashboard stays private.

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

The page is separate from the agent: it lives in `/opt/jobastra-share` and `/var/www/jobastra-share`,
updates every 2 minutes, and changes nothing in the `job-agent` folder. To update the page itself,
run `bash share/jobastra-share.sh update`, which keeps the link and password. How it works is described at the top of `jobastra-share.sh`.
