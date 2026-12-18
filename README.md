# mav-onity-sftp-to-Sharepoint

SAM stack and Lambda name: `mav-sftp-sharepointsync`.


Replaces the rclone job `Sync-SFTPtoSharePoint.ps1` (`MAVSFTP:/` → SharePoint `MAV_Reporting/fromSFTP`) with a scheduled Lambda.

```
AWS Transfer s-310544df976641ce8, user sftpfileuser1 ──► s3://mav-sftpfile-s3-1/sftpfileuser1/
                                                              │  (read-only, recursive)
EventBridge Scheduler (15 min) ──► Lambda mav-sftp-sharepointsync ──► Graph ──► MAV_Reporting/fromSFTP
                                         │                                       (never overwrites)
                                         └─ DynamoDB ledger, CloudWatch alarms ──► SNS mav-sftp-sharepointsync-alerts
```

The function shares the Entra app `mav-rocket-ldf-sp-sync` and its certificate (`/rocket-sharepointsync/entra-cert`) with `rocket-sharepointsync` ([mav-rocketLDF-Load](https://github.com/nvafi-bellwetherco/mav-rocketLDF-Load)). Cert creation and rotation stay with that repo's keygen function.

| Path | What it is |
|---|---|
| `src/sync/` | Lambda package (`sync.app.handler`) |
| `template.yaml`, `samconfig.toml` | SAM stack `mav-sftp-sharepointsync` (us-west-2) |
| `tests/` | pytest + moto + responses, no network: `make venv test lint` |
| `docs/design.md` | How each rclone option maps to the Lambda, and the deploy steps |
| `docs/deploy-log.md` | What was deployed and when |

Invoke events: `{}` (scheduled), `{"dry_run": true}`, `{"max_age_hours": 168}` (catch-up), `{"full": true}`.
