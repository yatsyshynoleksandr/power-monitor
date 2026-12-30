### [v1.4.6](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.4.6) (2026-12-30)

*Change :*

- the emergency outage warning now says that the planned schedule may not apply. Emergency outages do
  not always cancel it

### [v1.4.5](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.4.5) (2026-12-30)

*Add :*

- the history of today's schedule shows when emergency outages started and ended
- today's schedule is published during emergency outages even when no outages are planned

### [v1.4.4](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.4.4) (2026-12-30)

*Add :*

- today's schedule shows a warning about emergency outages when the mirror reports them from its
  backup source

*Fix :*

- the schedule is published when the mirror uses its backup source. This source has no DTEK update
  time, so `lastUpdated` is used
- the `ETag` is saved only after the schedule is processed. Before, a processing error was hidden by
  the next `304` response
- the `ETag` saved by an older version is dropped, so the schedule is read again after the upgrade

### [v1.4.3](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.4.3) (2026-12-22)

*Fix :*

- false "⚠️ Дані могли застаріти" / source alerts: one failing region marks the mirror's whole
  pipeline run as failed, although the other regions are still published. Now the result of our
  region's own job is checked (`DTEK_HEALTH_URL` is a list of finished runs), and a newly published
  schedule also proves that the mirror is alive
- an unavailable GitHub API for `DTEK_STALE_HOURS`+ no longer looks like a dead mirror

### [v1.4.2](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.4.2) (2026-12-22)

*Fix :*

- false "⚠️ Дані могли застаріти" / source alerts: the mirror now commits a region only when its
  schedule changes, so `lastUpdated` means "last change". Freshness is now the time of the mirror's
  last successful GitHub Actions run (checked every 30 min, `DTEK_HEALTH_URL`, derived from
  `DTEK_SOURCE_URL` by default); a failing health check itself is only logged

### [v1.4.1](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.4.1) (2026-12-05)

*Add :*

- warn in the chat once when the DTEK schedule source fails or stops updating for
  `DTEK_ALERT_HOURS` (default 3), and once more when it recovers (state survives restarts)

*Change :*

- docs: the schedule source moved to `uapowerguardkit/outage-data-ua`

### [v1.4.0](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.4.0) (2026-11-11)

*Add :*

- pin the DTEK schedule messages of today and later (silently); a day's message is unpinned after
  its midnight, so in the evening both today's and tomorrow's schedules are pinned (`DTEK_PIN`)

*Change :*

- log timestamps in `TIMEZONE` (Europe/Kyiv) instead of the container's UTC

### [v1.3.0](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.3.0) (2026-11-09)

*Add :*

- DTEK outage schedule for one queue (`DTEK_SOURCE_URL`, `DTEK_GROUP`): one message per date,
  silently edited on every change with an appended history (time + diff); old messages are kept
- daily report: planned outage time ("🗓 За графіком без світла") next to the actual one
- quiet hours (`QUIET_HOURS`, default `22-8`): messages without sound; the 09:00 report always rings

### [v1.2.1](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.2.1) (2026-11-09)

*Security :*

- stop logging HTTP request URLs (httpx/httpcore INFO logs): the Telegram API URL contains the
  bot token, which ended up in the log file and container logs. Rotate the token if logs were shared.

### [v1.2.0](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.2.0) (2026-11-09)

*Fix :*

- day/week boundaries and the report time now use local time (`TIMEZONE`, default `Europe/Kyiv`)
  instead of the container's UTC; DST-aware
- a daily report covers exactly 00:00–00:00 (no more "23г 59хв 59с" / "1д 3с"): periods close
  exactly at local midnight and an iteration crossing it is split between the two days
- no proportional "normalization" any more: downtime is credited to the last known state
- reports that were due while the monitor was down are sent later instead of being lost
- a confirmed state change is dated to its first observation, not to the end of the debounce
- grammar: "Інтернет зник (світла немає)"

*Change :*

- `REPORT_HOUR` default 7 → 9 (local time); reports are sent exactly on the hour
- clearer emoji: 📵 internet down / 📶 internet back
- daily report shows a single date with the weekday, e.g. "19.09 (пт)"
- `<0.1%` / `>99.9%` instead of a misleading `0.0%` / `100.0%`
- internet outage count in reports; "Перерва в моніторингу" in the startup message
- durations up to 48h shown in hours ("24г")
- stats file format v2 (old files are migrated automatically)

*Add :*

- `HEALTHCHECK` (heartbeat file), unit tests, multi-arch image (amd64 + arm64)

### [v1.1.0](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.1.0) (2026-07-17)

*Add :*

- optional webhook push of power/internet state to the Mango Home dashboard
  (`MANGO_WEBHOOK_URL` / `MANGO_WEBHOOK_TOKEN`): on every state change, on startup,
  and as a ~1-minute heartbeat

### [v1.0.0](https://github.com/yatsyshynoleksandr/power-monitor/tree/v1.0.0) (2026-06-12)

*Add :*

- init power-monitor application
