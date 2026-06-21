# moderate_delete — moderated deletion driven by a `delete` comment

## Purpose

Let trusted reviewers flag files for deletion by leaving a `delete` comment in Google Drive, then gate the actual removal through a human approval column in a Google Sheet. Approved files are moved to the **trash** (reversible), never hard-deleted. Every deletion is recorded in the Sheet's `deleted` tab and a CSV report.

Three actions:

- `scan` — walk the Drive, find files whose comment (or reply) matches `comment_trigger`, and upsert candidates into the `pending` tab.
- `apply` — trash `pending` rows a human approved (`approve` = `yes`/`да`); dry-run by default, `--apply` performs the trashing.
- `report` — rebuild the CSV report from the `deleted` tab.

## When to use

- A team wants a lightweight "comment to request deletion, manager approves" workflow without granting delete rights broadly.
- You need an auditable, reversible bulk-cleanup with a paper trail in a shared Sheet.

## Prerequisites

- A Google Sheet whose ID goes in `commands.moderate_delete.sheet_id`. The service account needs **Editor** access on that Sheet (it creates the `pending`/`deleted` tabs on first run).
- The service account needs the **Content manager** role (or higher) on the Shared Drive to trash files.
- An extra OAuth scope `https://www.googleapis.com/auth/spreadsheets` is requested only for the Sheets service (isolated from the Drive service); no change to the Drive scope.

## Inputs

Config block `commands.moderate_delete`:

| Key | Default | Use |
|-----|---------|-----|
| `sheet_id` | — (required) | Google Sheet ID for the `pending`/`deleted` tabs |
| `comment_trigger` | `(?i)^\s*delete\s*$` | Regex matched against comment content (case-insensitive `delete`) |
| `allowed_commenter_names` | `[]` | Trusted commenters by `displayName` (best-effort, case-insensitive). Empty = no name filter, rely on the `approve` gate |
| `scan_roots` | `[]` | Folder ids to scan; empty = whole drive |
| `max_per_run` | `200` | Safety cap on deletions per `apply` run |
| `report_csv` | `deletions-report.csv` | CSV report filename, written to `output.dir` |
| `use_activity_api` | `false` | Strict mode: resolve the trigger-comment author's identity via Drive Activity API + People API |
| `allowed_commenter_domains` | `[]` | Trusted author email domains (strict mode). Empty = domain filter disabled |

### Strict domain filter (`use_activity_api: true`)

The Comments API does not return the author's email, so `displayName` stays best-effort. Strict mode resolves the **real email of the specific trigger comment's author** and keeps a candidate only if the email domain is in `allowed_commenter_domains`.

- Resolution goes through Drive Activity API v2 (the author `knownUser` is matched by `legacyCommentId`/`legacyDiscussionId`) and People API (author email → domain, the part after `@`, lower-cased).
- Strict mode only resolves **top-level comments**. A `delete` written as a *reply* is keyed by its own reply id, which Drive Activity does not expose as a `legacyCommentId`/`legacyDiscussionId`, so it never resolves and is excluded (safe, fail-closed). Put the `delete` trigger in a top-level comment when strict mode is on.
- External and **unresolved** authors are excluded strictly: if there is no activity, no `knownUser`, no email, or no directory access, the candidate never reaches the Sheet (the reason is logged).
- Filter order in `scan`: `comment_trigger` → (if set) `allowed_commenter_names` (displayName) → (if strict mode and domains are configured) domain check.
- With `use_activity_api: false` behaviour is unchanged: no Activity/People calls are made, only the best-effort name filter + the `approve` gate apply.
- Drive Activity API has latency: activity for a fresh comment may not appear immediately, so a very new comment can temporarily fail to resolve (and the candidate is excluded until the next scan).

Cloud setup for strict mode:

- enable the **Drive Activity API** and **People API** in the Google Cloud project;
- grant the service account the isolated scopes `https://www.googleapis.com/auth/drive.activity.readonly` and `https://www.googleapis.com/auth/directory.readonly` (existing drive/spreadsheets scopes are unchanged);
- configure domain-wide delegation so calls run as `delegated_user`.

CLI flags:

| Flag | Applies to | Description |
|------|-----------|-------------|
| `--dry-run` | `scan` | Log candidates without writing to the Sheet |
| `--apply` | `apply` | Actually trash approved files (default is dry-run) |
| `--config <path>` | all | Config (Drive + Sheet auth) |
| `--debug` | all | Verbose logging |

## Command line

```bash
# 1. Collect candidates into the pending tab
python -m drive_audit.commands --config data/config.yml moderate_delete scan

# Preview scan without writing to the Sheet
python -m drive_audit.commands --config data/config.yml moderate_delete scan --dry-run

# 2. A human sets approve=yes on rows in the pending tab, then preview the apply (dry-run)
python -m drive_audit.commands --config data/config.yml moderate_delete apply

# 3. Trash the approved rows for real
python -m drive_audit.commands --config data/config.yml moderate_delete apply --apply

# Rebuild the CSV report from the deleted tab
python -m drive_audit.commands --config data/config.yml moderate_delete report
```

## Sheet schema

`pending` tab columns:

`file_id, comment_id, name, path, created, modified, size, commenter, comment, link, status, approve`

- `status` starts as `pending`; `apply` rewrites it to `trashed`, `no_access`, or `error`.
- `approve` is the **human gate** — set it to `yes` or `да` to authorise deletion. Set `rejected` in `status` (or leave `approve` empty) to keep a file.
- Upsert key is `(file_id, comment_id)`, so re-running `scan` never duplicates a row and never resurrects a row already in a terminal status (`trashed`/`rejected`).

`deleted` tab columns:

`file_id, name, path, created, modified, deleted_at, approved_by, commenter`

- Dates are read from fresh file metadata **before** trashing, so they reflect the live file.

## Outputs

| Artefact | Description |
|----------|-------------|
| `data/moderate_delete.log` | Per-action log (scan counts, dry-run/apply decisions, totals) |
| Sheet `pending` tab | Candidates and their status/approval |
| Sheet `deleted` tab | One row per trashed file |
| `data/<report_csv>` | CSV mirror of the `deleted` records (default `deletions-report.csv`) |
| Google Drive | Approved files moved to trash (reversible) |

## Safety model

- **Reversible:** files are trashed (`trashed=true`), not hard-deleted; restore from Drive's trash if needed.
- **Dry-run by default:** `apply` only logs unless `--apply` is passed.
- **Human gate:** only rows with `approve` = `yes`/`да` and `status` = `pending` are actioned.
- **Folder guard:** folders are never trashed (marked `no_access`).
- **Permission guard:** files where `capabilities.canTrash` is false are skipped and marked `no_access`.
- **Per-run cap:** at most `max_per_run` rows per `apply`.

## Pitfalls

- A stale `pending` row can point at a file that moved or changed since the scan; `apply` re-reads metadata first, but rescan before a large apply.
- `allowed_commenter_names` matches `displayName` best-effort — it can be spoofed or ambiguous, so the `approve` column is the real authorisation, not the name filter.
- The strict domain filter (`use_activity_api: true`) excludes external and unresolved authors; because of Drive Activity API latency, very fresh comments may temporarily fail to resolve. The domain filter narrows candidates but does not replace the human `approve` gate.
- The service account must have Editor on the Sheet *and* Content manager on the drive; missing either surfaces as API errors / `no_access`.
- Never put a real `sheet_id`, drive id, or email in committed config — use `<GOOGLE_SHEET_ID>` / `user@example.com` placeholders.
