# Site maintenance

The administration dashboard includes visitor statistics and a Backup and Restore page. Geography is optional and uses a local city database. Counts estimate browsers, and visit details expire after 90 days.

Create and verify an encrypted backup before downloading it. Keep the recovery key separately. On a fresh installation, the setup wizard can import a verified backup and restore the site administrator, database, and uploaded files. Test restores in an independent installation before relying on a backup.

For availability testing, start an independent Compose project with both `compose.yaml` and `compose.recovery.yaml`. The recovery override is intended for fresh installations. Keep the original project and volumes until the result is verified.

Run `npm test`, `npm run test:server`, and `npm run build` to check a source change.
