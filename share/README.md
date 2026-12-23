# Share your results with a friend

A view-only web page with a password. Your friend sees each job's date, company, title, match
score, job site and result. They can't start runs, and your resume, contact details, notes and
job links are never sent to the page. The dashboard itself stays private.

1. **Open the door.** In [Google Cloud](https://console.cloud.google.com/compute/instances), click
   your server, **Edit**, tick **Allow HTTPS traffic**, then **Save**.
2. **Turn the page on.** On the server, from a checkout that has this folder:
   `bash share/jobastra-share.sh install`. It prints the link, username and password.

Later, on the server:

| Command | What it does |
| --- | --- |
| `jobastra-share off` | Takes the page off the internet |
| `jobastra-share on` | Puts it back, with the same password |
| `jobastra-share password` | Makes a new password; the old one stops working |

The page is separate from the agent: it lives in `/opt/jobastra-share` and `/var/www/jobastra-share`,
updates every 2 minutes, and changes nothing in the `job-agent` folder. To update the page itself,
run the install command again. How it works is described at the top of `jobastra-share.sh`.
