# GitHub Issues

Track specifications, implementation tickets and wayfinding in [sinsenti/telegram-mcp](https://github.com/sinsenti/telegram-mcp/issues). Use the GitHub CLI from this clone. Publishing means creating an issue here. Fetching a ticket means reading the issue and its comments.

## Account and repository

Check the target with `gh repo view --json nameWithOwner,viewerPermission` before the first write. Use the personal `sinsenti` account for this repository. When another account is active, scope credentials to a subshell so other projects keep their current login.

```sh
(
  export GH_TOKEN="$(gh auth token --hostname github.com --user sinsenti)"
  test -n "$GH_TOKEN" || exit 1
  gh repo view sinsenti/telegram-mcp --json nameWithOwner,viewerPermission
  # Run project gh commands here.
)
```

The repository is public. Omit credentials, private messages, account identifiers and machine-specific paths from issue text.

## Specifications and tickets

- Create a spec with `gh issue create --title "..." --body-file -` and supply Markdown on stdin.
- Create each ticket with `gh issue create --parent <spec> --title "..." --body-file -`. For existing tickets use `gh issue edit <spec> --add-sub-issue <ticket>`.
- Use native dependencies. Add `--blocked-by <n>,<n>` on creation or `gh issue edit <ticket> --add-blocked-by <blocker>` later. Start a ticket only when all blockers are closed.
- Fetch details with `gh issue view <n> --json number,title,body,state,labels,comments,parent,blockedBy`. Read the parent spec when present.
- List work with `gh issue list --state open --limit 100`. Filter by `--label` as needed. See [triage labels](triage-labels.md) before triaging or changing status. Use `gh issue edit <n> --add-label ... --remove-label ...` to change labels.
- Record the resolution and verification with `gh issue comment <n> --body-file -` before `gh issue close <n> --reason completed`. Close the spec after its acceptance criteria are met.

**PRs as a request surface: no.**

## Wayfinding

- Use one map issue labelled `wayfinder:map` with Notes, Decisions so far and Fog sections. Link child tickets as sub-issues and label each by type (`wayfinder:research`, `wayfinder:prototype`, `wayfinder:grilling` or `wayfinder:task`). Create missing wayfinding labels when first needed.
- Select the first open, unassigned child in map order with zero open blockers. Inspect `gh api --paginate repos/sinsenti/telegram-mcp/issues/<map>/sub_issues` and check `issue_dependencies_summary.blocked_by`.
- Claim it with `gh issue edit <n> --add-assignee @me` as the first write. Comment with the answer, close the child and add a summary and link to Decisions so far on the map.

## Historical records

Keep `.scratch/` as an archive of original documents and acceptance evidence. Use GitHub for all subsequent work. The original two-digit ticket prefixes identify archived files. Use GitHub issue numbers for references and dependencies.

- [Telegram-to-Codex integration](https://github.com/sinsenti/telegram-mcp/issues/1) contains the 14 migrated tickets as sub-issues.
- [Generated result files](https://github.com/sinsenti/telegram-mcp/issues/16) was completed as a standalone specification.
