# Deploying plex-filer in an LXC on Proxmox

## 1. Create the container (on the Proxmox host)
Ubuntu 24.04 template, **unprivileged**, 1 core, 512 MB RAM, 4 GB disk. Needs outbound HTTPS to api.anthropic.com.

## 2. Mount the media paths into the container
Easiest is bind mounts from the host (adjust CT id and host paths):

    pct set 201 -mp0 /data/stage,mp=/data/stage
    pct set 201 -mp1 /mnt/plex,mp=/mnt/plex

If the shares are NFS/SMB, mount them on the **Proxmox host** and bind-mount as above
(unprivileged containers can't mount network filesystems themselves).

### UID mapping (the usual gotcha)
In an unprivileged CT, container UID N appears as host UID N+100000. The `plexfiler`
user must be able to **read** /data/stage and **write** /mnt/plex. Options:
- Simplest: on the host, `chmod`/ACL the directories so host UID 101000 (CT uid 1000) has access, or
- add a custom idmap in `/etc/pve/lxc/201.conf` mapping CT uid 1000 straight to the host UID that Plex/the downloader use.

Verify inside the CT before going further:

    sudo -u plexfiler touch /mnt/plex/tvshows/.write-test && sudo -u plexfiler rm /mnt/plex/tvshows/.write-test

## 3. Install (inside the CT)

    apt update && apt install -y python3-venv
    useradd -r -m -d /opt/plex-filer plexfiler        # add to the right group for your mounts
    mkdir -p /etc/plex-filer /var/lib/plex-filer
    chown plexfiler: /var/lib/plex-filer
    # with a checkout of this repo in ./plex-filer (once section 7 is set up, CI does this on every push to main):
    install -m 755 plex-filer/deploy/plex-filer-deploy /usr/local/sbin/plex-filer-deploy
    plex-filer-deploy ./plex-filer      # creates the venv, installs code + units
    cp config.example.toml /etc/plex-filer/config.toml
    install -m 600 -o plexfiler /dev/null /etc/plex-filer/env
    echo 'ANTHROPIC_API_KEY=sk-ant-...' > /etc/plex-filer/env

## 4. Email notifications (Gmail)

You get one email per run when something was filed, needs review, or failed. Quiet runs send nothing.
Subject lines: `Plex: 3 new items filed` or `Plex: ATTENTION - 1 error(s), 2 for review`.

### 4a. Create a Gmail app password
Gmail will not accept your normal password for scripts. You need an app password:
1. Sign in at https://myaccount.google.com/security and turn on **2-Step Verification** (required; app passwords don't exist without it).
2. Open https://myaccount.google.com/apppasswords (or search "App passwords" in your Google account settings).
3. Name it `plex-filer` and click **Create**.
4. Google shows a 16-character password like `abcd efgh ijkl mnop`. Copy it now; it is shown only once.
   **Remove the spaces** when you save it.

Notes: if the app-passwords page is missing, 2-Step Verification is off, or the account is a
Workspace account whose admin disabled it, or Advanced Protection is on. Revoke the password
any time from the same page.

### 4b. Store the credentials (inside the CT)
Append to `/etc/plex-filer/env` (mode 600, owned by plexfiler; no quotes, no spaces around `=`):

    SMTP_USER=youraddress@gmail.com
    SMTP_PASSWORD=abcdefghijklmnop

### 4c. Config (optional)
Email is on by default: once the credentials above are in place, mail is sent to `SMTP_USER`.
To deliver elsewhere, set `[notify]` `mail_to` in `/etc/plex-filer/config.toml`. To turn email off,
set `notify_enabled = false`.

### 4d. Send a test email

    sudo -u plexfiler env $(cat /etc/plex-filer/env) \
      /opt/plex-filer/venv/bin/python -m plex_filer -c /etc/plex-filer/config.toml --test-email

Check the inbox (and spam). If it landed in spam, mark it "Not spam" and create a Gmail filter on
subject `Plex:` with **Never send it to Spam**. Mail sent from and to the same address is
sometimes filtered, so check All Mail too.

Troubleshooting: `Username and Password not accepted` means a wrong or space-containing app password
or a typo in `SMTP_USER`; `timed out` means the CT can't reach smtp.gmail.com:587 (firewall/DNS).

## 5. Dry run first (calls Claude, copies nothing, records nothing, sends no email)

    sudo -u plexfiler env $(cat /etc/plex-filer/env) \
      /opt/plex-filer/venv/bin/python -m plex_filer -c /etc/plex-filer/config.toml --dry-run

Read the plan. Compare with what FileBot produced for the same files. Tune `min_confidence` if needed.

## 6. Enable

    systemctl enable --now plex-filer.timer       # units were installed by plex-filer-deploy
    journalctl -u plex-filer -f

## 7. Continuous deployment (self-hosted GitHub Actions runner)

Every push to `main` runs lint and tests on GitHub's servers. If they pass, the `deploy` job runs on a
runner **inside this CT** and calls `plex-filer-deploy`, which:
waits for any filing run in progress (it takes the app's lock) → updates the venv if `requirements.txt` changed →
checks the new code imports → swaps it into `/opt/plex-filer` → reinstalls the systemd units if they changed.
A failed step leaves the running version alone. `/opt/plex-filer/DEPLOYED` records the commit and time.
The runner only connects out to GitHub, so no ports need to be opened.

### 7a. Lock down the repo first (it is public)
On a public repo, a pull request from a fork can edit the workflow to run its own code on your runner. In GitHub:
- **Settings → Actions → General → Approval for running fork pull request workflows** → *Require approval for all external contributors*.
  Then a fork PR runs nothing until you approve it, and you only approve after reading its workflow changes.
- **Settings → Environments → New environment** `production` → *Deployment branches and tags* → *Selected* → add `main`.

### 7b. Install the runner (inside the CT)

    apt install -y curl git
    useradd -r -m -d /opt/actions-runner -s /bin/bash ghrunner

In GitHub: **Settings → Actions → Runners → New self-hosted runner → Linux / x64**. Run the *Download* and
*Configure* commands it shows **as ghrunner** (`sudo -iu ghrunner`), adding `--labels plex-filer` to `config.sh`.
Then, as root:

    cd /opt/actions-runner
    ./bin/installdependencies.sh
    ./svc.sh install ghrunner && ./svc.sh start

### 7c. Let the runner deploy, and nothing else
The runner user gets exactly one root command. The deploy script is copied in by hand rather than taken from the
checkout, so a pushed commit can't change what runs as root. Re-copy it yourself if it changes.

    install -m 755 -o root -g root deploy/plex-filer-deploy /usr/local/sbin/plex-filer-deploy
    echo 'ghrunner ALL=(root) NOPASSWD: /usr/local/sbin/plex-filer-deploy' > /etc/sudoers.d/plex-filer-deploy
    chmod 440 /etc/sudoers.d/plex-filer-deploy && visudo -cf /etc/sudoers.d/plex-filer-deploy

Trust model: the deploy installs `deploy/*.service` from the repo as root, so anyone who can push to `main`
can run commands as root in this CT. The CT is unprivileged, which keeps that away from the Proxmox host.

### 7d. Test it
**Actions → CI/CD → Run workflow** on `main`. Check the deploy log, then `cat /opt/plex-filer/DEPLOYED`.

## 8. Web dashboard

`http://<ct-ip>:8085/` shows:
- **Overview:** review count, the last and next run, errors from the past week, recent activity.
- **Runs:** every run, and for each run what happened to every file (with Claude's answer) plus its full log.
- **Review:** the review queue, with buttons for each fix:
  - file it where Claude suggested
  - file it under a name you type (the destination is previewed as you type)
  - retry it (renamed first, for movies)
  - send a TV-folder movie to the movie filer
  - delete it

  A retried file is picked up on the very next run.
- **Pending:** videos in the source folders not handled yet, and why (still downloading, queued, sample, or stuck).
- **Search:** where a file went. It searches the run history and the ledger of everything ever handled.

Fixes take the filer's lock, so they never race a run. If a run is in progress, you're asked to try again in a minute.

### 8a. Install
The unit is installed by `plex-filer-deploy`, but **re-copy the deploy script first**, because it now installs
and restarts the dashboard (see 7c):

    install -m 755 -o root -g root deploy/plex-filer-deploy /usr/local/sbin/plex-filer-deploy
    plex-filer-deploy ./plex-filer          # or push to main and let CI run it
    echo 'WEB_PASSWORD=pick-a-password' >> /etc/plex-filer/env
    systemctl enable --now plex-filer-web.service
    journalctl -u plex-filer-web -f

Log in with any user name and `WEB_PASSWORD`. Without it, anyone who can reach port 8085 can file and
delete review items. To keep it on the CT only, set `web_bind = "127.0.0.1"` and use an SSH tunnel or a
reverse proxy. The port and address are in the `[web]` section of the config.

### 8b. "Run now" button (optional)
This button starts `plex-filer.service` without waiting for the timer. The `plexfiler` user needs permission
to do that, and only that. A polkit rule grants it:

    apt install -y polkitd
    install -m 644 deploy/50-plex-filer.rules /etc/polkit-1/rules.d/
    sudo -u plexfiler systemctl start --no-block plex-filer.service   # should not ask for a password

## Operations
- Review queue: easiest from the dashboard (section 8). On disk, `/data/stage/review/<date>/` holds the file plus `<file>.json` with Claude's guess and why it was rejected.
  The run's email lists each file with the problem, Claude's guess and reasoning, and ready-to-paste commands
  for each fix (file it at the suggested path, retry, or delete). File it by hand, or re-queue it after fixing the cause: for TV, `touch` the original in the source dir;
  for movies (whose source copy has been deleted), move the file back into `/data/stage/movies` and `touch` it.
- Movie source is drained (`delete_movie_source = true`): once a movie is filed, found to be a duplicate,
  quarantined for review, or judged junk, it is deleted from `/data/stage/movies`, and release folders left
  holding only clutter (`.nfo`, `.srt`, `.jpg`, ...) are removed. A folder with anything else in it (e.g. `.rar`
  parts) or anything newer than `age_minutes` is left alone. The source is only deleted after the copy
  has been verified. On the first run after enabling this, movies filed by earlier runs are also cleared out.
- TV source is never drained (it is the seeding dir). Existing destination = duplicate, skipped.
- Deploys: see the Actions tab. Roll back with `git revert` and push (or *Run workflow* on an older commit).
- API outage: affected files are not recorded in the ledger, so the next run retries them.
