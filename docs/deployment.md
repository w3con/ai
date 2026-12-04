# Maintaining and deploying the toolkit

Use this guide when maintaining the toolkit installation. Ordinary project sessions use the installed instructions and integrations; they do not need to redeploy the toolkit.

## Normal deployment

Work from the toolkit checkout. Review local changes and the intended upstream update first; keep private settings and project integrations in the configured private layer. For an existing installation with an approved fast-forward update:

Installed instructions and hooks are linked to this checkout: updating it changes those files immediately, before the deployment preview, and bootstrap cannot undo that source update. Prepare hook candidates in a separate working copy and use the [tested atomic hook-install procedure](../hooks/README.md) for individual hook changes.

```sh
git pull --ff-only
bash ./bootstrap.sh --dry-run
bash ./bootstrap.sh
```

Inspect the preview before deployment and require a successful exit status. A fresh clone uses the same preview and deployment commands without the update step. Consult `bash ./bootstrap.sh --help` for supported options. Changes to controlled source settings require deployment; unexpected changes to installed controlled settings require owner review first.

The installer links the toolkit's instructions, agents, hooks, skills and commands into the target user's configuration. It combines `settings.json.template` with the configured private overlay and expands `__HOME__`. Valid installed user preferences, including deletions, survive normal redeployment. Machine-specific checkout, memory and integration paths belong in private configuration, not this guide.

To set up another machine with the same folder layout under the home directory, copy only the configuration files of `.private/` (everything except `.private/records/`, which holds session reports, handoffs and backups) and the checkout's `.env`, the one secrets file, which carries the search provider keys; keep them mode `0600`. Then run `bash ./bootstrap.sh --dry-run` and `bash ./bootstrap.sh`. Never copy `~/.claude/settings.json` between machines: it is generated for the target home. Private settings use `__HOME__` and private path values use `~`; preflight reports a non-portable path, a missing configured root, and a missing or keyless `.env` without failing, and stops before any change on a broken memory link, printing the command that removes it.

## What successful deployment records

- `~/.claude/.harness-stamp` is written last as `managed-v1:<sha256>`. It hashes canonical controlled source settings, excluding reviewed user preferences.
- `~/.claude/.harness-managed.json` records the last managed source, bound to that stamp, so later updates replace only previously owned hook entries.
- Required hook entries retain their settings and order. Independent additional hooks coexist and are preserved as separately trusted executable integrations, not safety-validated preferences.
- `bin/settings-render --digest` still hashes exact rendered bytes. Its byte digest is not interchangeable with the managed stamp.

The installer checks controlled JSON semantics and required hook entries during deployment. There is no per-tool settings-stamp gate. Settings changes do not prevent normal project sessions from using tools.

## Refusals and preference adoption

Stop and report a tool or hook refusal; do not use redeployment or settings rewriting to get past it. Owner-reviewed recovery and the exact preference allowlist are documented in [settings ownership and recovery](settings.md).

For an intentional preference-adoption task, `bash ./bootstrap.sh --adopt --dry-run` previews preference-only synchronization to the private overlay. Actual `--adopt` requires the owner's terminal confirmation and cannot authorize controlled drift. Migration from an older installation follows the separately pinned [migration procedure](migration.md).
