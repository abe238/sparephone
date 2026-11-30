# Recipe: page the owner when a health check fails (cron)

One line in the crontab of the user who runs the phone service. It checks a URL every five minutes and pages
once when the check fails; the pager's own limit (3 pages an hour) stops it repeating.

```cron
*/5 * * * * curl -fsS -m 10 https://example.com/health >/dev/null || { ~/sparephone/bin/sparephone page --severity high --choice "restart it" --choice "leave it" "The example health check is failing" | grep -qx "restart it" && systemctl --user restart example.service; }
```

Read it from the left: the page runs only when `curl` fails; `grep -qx` is true only when the confirmed phrase is
exactly `restart it`; the restart runs only then. No answer, a refusal or a busy line print nothing, so nothing
is restarted.

Notes:

- cron has a bare environment: use full paths, and make sure `HOME` is the user's (the pager finds its settings
  and state under it).
- A check that keeps failing pages at most three times an hour (`pages_per_hour`), and never during quiet hours
  unless it is `--severity high`. Set `quiet_hours` in `pager.toml` if nights should be quiet.
- The pager's own exit code is lost in the pipe; write a small script (as in `docs/PAGER.md`) if you need to tell no answer from refused.
- Untested on a real call.
