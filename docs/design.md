# mav-sftp-sharepointsync: replaces the rclone job `Sync-SFTPtoSharePoint.ps1`

**Source:** `s3://mav-sftpfile-s3-1/sftpfileuser1/`, recursive. This is the home of the Transfer user `sftpfileuser1` on server `s-310544df976641ce8`, the rclone remote `MAVSFTP:/`. The Lambda reads S3 directly and uses no SFTP login.
**Target:** MSRAssetVehicle → `Shared Documents/MAV_Reporting/fromSFTP` (rclone remote `Sharepoint-fromSFTP:`). This is the same site and library as Rocket, so the app already has write access. `SpDriveId` defaults to that library. `SpFolderItemId` still needs to be resolved.
**Stack:** `template.yaml`, in us-west-2, account 970547369735.

It uses the same code (`src/sync`), the same Entra app (`mav-rocket-ldf-sp-sync`) and the same certificate (`/rocket-sharepointsync/entra-cert`) as `rocket-sharepointsync`. Rotating the cert with `rocket-sharepointsync-keygen` covers both functions. This stack has no keygen of its own.

## rclone behaviour → Lambda behaviour

| rclone | Lambda |
|---|---|
| `copy MAVSFTP:/ …` (recursive, source left intact) | `RECURSIVE=true`. The relative path is mirrored under the target folder, and Graph creates missing sub-folders. Read-only IAM on the source prefix |
| Step 1 `lsf` + `--exclude-from`: skip names already in SharePoint | `CONFLICT_BEHAVIOR=fail`. Graph returns 409 if the name exists. The file is recorded DONE with `syncResult=exists` and is never overwritten. No per-run listing of SharePoint is needed |
| `--max-age 1d`: don't re-copy files Power Automate archived out of `fromSFTP/miscfiles` | `MAX_AGE_HOURS=48`: older objects are never considered, even on a full scan. On top of that, the ledger keeps a copied file from being copied again after it is archived, which rclone could not do within its 1-day window |
| `--ignore-size` (SharePoint inflates Office files) | A stored size ≥ the source size is accepted for OOXML types, now including `.xlsb`. Other types must match exactly |
| `--onedrive-chunk-size 20Mi` | Simple PUT under 4 MiB, otherwise an upload session in 20 MiB chunks. The Lambda runs at 1024 MB with a 900 s timeout. A file that can't finish in the time left (assuming 5 MB/s) is left for the next run, where it goes first |
| `--retries 5`, `--low-level-retries 20`, `--tpslimit 4` | Four in-call retries honouring `Retry-After`. Uploads run one at a time. The next 15-minute run is the retry, and a file is marked FAILED after 5 attempts (Errors alarm) |
| `--dry-run` | Invoke with `{"dry_run": true}` to get counts and up to 20 sample keys, with no claims and no uploads |
| log file on a desktop | CloudWatch Logs (30 days), with an Errors alarm and a staleness alarm → SNS `mav-sftp-sharepointsync-alerts` |

Differences from rclone:
- `.filepart`, `.tmp` and `.part` files, and zero-byte objects, are skipped (same as Rocket).
- Characters that SharePoint rejects (`"*:<>?\|#%`) become `_`. If two source paths map to the same SharePoint path (ignoring case), both are skipped and an alert is raised.
- A re-dropped file (same name, new content) is uploaded only if that name is no longer in SharePoint, as with rclone. It never replaces the copy that is already there.
- Catch-up after an outage longer than 48 h: invoke with `{"max_age_hours": 168}`.

## Code provenance

`src/sync` was copied from `nvafi-bellwetherco/mav-rocketLDF-Load` (commit 86b853f), with these additions: `RECURSIVE`, `CONFLICT_BEHAVIOR`, `MAX_AGE_HOURS`, `EXCLUDE_PREFIXES` and `METRIC_NAMESPACE`, per-segment path sanitising and encoding, `.xlsb` added to the OOXML size rule, and `syncResult` on DONE ledger items. The library defaults match Rocket's behaviour. This job's values are set in `template.yaml`. The Rocket repo and its live stack are not changed.

## Deploy (approval-gated, same pattern as infra/deploy-log.md)

1. Deploy with `SpFolderItemId=PENDING`, then invoke `{"action":"resolve_folder","path":"MAV_Reporting/fromSFTP"}`. This read-only call returns the folder id and its sub-folder names. Update the stack with that id.
2. `make build`, then package to `rocket-sharepointsync-artifacts-970547369735/mav-sftp-sharepointsync/`.
3. Create a change set with `SyncEnabled=false`, `TenantId`/`ClientId` copied from `rocket-sharepointsync`, `SpFolderItemId`. `AlertEmail` defaults to awsalerts@mav.fund. Review it, then execute.
4. Dry run `{"dry_run": true}` and compare it with `Sync-SFTPtoSharePoint.ps1 -DryRun`.
5. Stop the rclone scheduled task, run one live invoke, and check SharePoint.
6. Update with `SyncEnabled=true` (enables the schedule and alarm actions) and confirm the SNS email.
