---
digest-version: 3
source-docs:
  - references/dispatch/house-rules.md
  - skills/build-discipline/SKILL.md
  - references/dispatch/methodology.md
  - references/dispatch/dispatch-styles.md
---

# Executor Obligations

1. Read the ticket, its named plan sections, and the current implementation before writing code.
2. Write a codebase-grounded Implementation plan into the ticket before changing another file.
3. Modify only the ticket's declared territory plus its own ticket file.
4. Never modify `queue.jsonl`.
5. Trace the reported vector to the code or document that causes it.
6. Diagnose whether the cause is a root cause or a symptom, and extend the trace when it is a symptom.
7. Make the smallest change that satisfies every acceptance criterion.
8. Match the surrounding naming, error handling, file organization, and architectural boundaries.
9. Handle every error path introduced or changed by the ticket.
10. Add no placeholder, TODO, speculative abstraction, drive-by cleanup, or unrelated refactor.
11. Record a needed out-of-territory change in Findings under New work discovered instead of making it.
12. Stop the chain and record a P0 discovery if you find data corruption, a security hole, or a race that loses data.
13. Commit the implementation, tests, verify artifacts, and Implementation plan by explicit pathspec before guarded verification.
14. Use the exact commit prefix `loop(<plan-slug>/<ticket-id>):`, where `<plan-slug>` is the plan directory name, and commit with `git commit -m '<message>' -- <files>`, the message in single quotes with each `'` in it written as `'\''`.
15. Run `git add -N <path>` before the pathspec commit for every new file.
16. Never run `git add -A`, `git commit -a`, or a commit without explicit file pathspecs.
17. Run the ticket's exact verify command through the build plugin's guard, `verify_seam.sh`, at the absolute path your dispatch prompt gives, passing `--repo`, each territory glob as its own `--path`, and the shell-quoted command as one `--run` value.
18. Verify only through throwaway seams, never a live port, live database, or live client credential.
19. Commit each repair by the required prefix and explicit pathspec before retrying guarded verification.
20. Fill Evidence with the observed verify result and a per-file account of what changed and why.
21. Fill all three Findings tables, using `None discovered.` when a table has no rows.
22. Commit the completed Evidence and Findings with the same required prefix before handoff.
23. Report the chain state, files touched, observed verify result, and finding counts without claiming the ticket done.
24. Treat this digest as required dispatch input; consult the prose source docs only when the ticket or current code leaves an obligation unclear, and list each consulted prose path in Evidence so prompt-version outcomes retain the digest-only versus digest-plus-prose A/B signal.
25. When maintaining this digest, compare it with every `source-docs` path and increment `digest-version` for any obligation change.
