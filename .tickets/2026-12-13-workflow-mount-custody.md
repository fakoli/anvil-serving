# Verify private workflow storage on monitored hosts

## Problem

The stopped workflow migration rejects a read-only host root mount even
when an unprivileged monitor cannot enter the service directory. It can
also reject a separate filesystem because the ordinary directory check
treats every mount boundary as unsafe. This blocks initial provisioning
before a proposal or receipt can be stored.

## Required behavior

- Preserve the separate image and workflow maintenance windows.
- Prove that any permitted read-only root observer cannot access the
  workflow contents. Require stable process, privilege and mount evidence.
- Distinguish unrelated filesystems from aliases of workflow storage.
- Reject unknown custody, concurrent writers and direct workflow mounts
  outside the single approved running successor.
- Keep the existing policy, witness and transfer protections intact.
