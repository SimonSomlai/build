# Sprint [XX] Dispatch — [Theme]

> [One-line description of sprint goals]
> Created: YYYY-MM-DD

## Sprint Goals

1. Goal 1
2. Goal 2
3. Goal 3

## Execution Traces

### Chain 1: [Title] (P1)
```
[entry point] → [function] → [function] → [root cause]
Signal: [what's broken and observable evidence]
```

### Chain 2: [Title] (P1)
```
[entry point] → [function] → [root cause]
Signal: [what's broken]
```

### Chain 3: [Title] (P2)
```
[trace path]
Signal: [observable evidence]
```

## Wave Assignments

> Each agent's focus should reference the chain(s) above it is resolving.

### Wave 1 — Foundation (no dependencies)

| Agent | Focus | Est. Complexity |
|-------|-------|-----------------|
| DATA | [Data layer tasks] | [1-10] |
| QA | [Test/security tasks] | [1-10] |
| INFRA | [Infrastructure tasks] | [1-10] |
| DESIGN | [Design system/token/a11y tasks] | [1-10] |

### Wave 2 — Backend (depends on Wave 1)

| Agent | Focus | Est. Complexity |
|-------|-------|-----------------|
| BACKEND | [Handler/service tasks] | [1-10] |
| SERVICES | [Integration/service tasks] | [1-10] |

### Wave 3 — Frontend (needs DESIGN specs + stable backend)

| Agent | Focus | Est. Complexity |
|-------|-------|-----------------|
| FRONTEND | [Frontend tasks] | [1-10] |

### Wave 4 — Ship (depends on all)

| Agent | Focus | Est. Complexity |
|-------|-------|-----------------|
| LEAD | [Merge + docs] | [1-10] |

## Merge Order

> Run merge validation (build + test) after EVERY merge before proceeding.
> [agents/README.md](../agents/README.md) is the source of truth for this order.

```
1. DATA      → sprint-XX/integration
2. INFRA     → sprint-XX/integration
3. QA        → sprint-XX/integration
4. DESIGN    → sprint-XX/integration
5. SERVICES  → sprint-XX/integration
6. BACKEND   → sprint-XX/integration
7. FRONTEND  → sprint-XX/integration
8. LEAD      → main   (rebase sprint-XX/integration onto main, then `git merge --ff-only`)
```

## Success Criteria

- [ ] Criterion 1
- [ ] Criterion 2
- [ ] Criterion 3

## Worktree Setup

```bash
SPRINT="sprint-XX"
PROJECT_DIR="$(pwd)"
PARENT_DIR="$(dirname $PROJECT_DIR)"
PROJECT_NAME="$(basename $PROJECT_DIR)"

# Cut the sprint integration branch off main, in its own worktree (LEAD merges there;
# this checkout stays on main)
git checkout main
git branch $SPRINT/integration
git worktree add "$PARENT_DIR/${PROJECT_NAME}-integration" $SPRINT/integration

for agent in backend frontend infra services qa data lead design; do
  git branch $SPRINT/$agent $SPRINT/integration 2>/dev/null || true
  git worktree add "$PARENT_DIR/${PROJECT_NAME}-${agent}" $SPRINT/$agent
done

# Install dependencies (customize for your stack)
# for agent in backend frontend infra services qa data; do
#   (cd "$PARENT_DIR/${PROJECT_NAME}-${agent}" && npm install)
# done
```

## Land on Main

After LEAD's merge sequence validates cleanly on the integration branch, rebase it in its worktree and fast-forward `main` from this checkout:

```bash
(cd "$PARENT_DIR/${PROJECT_NAME}-integration" && git rebase main)
git merge --ff-only $SPRINT/integration
```

## Post-Sprint Cleanup

```bash
for agent in backend frontend infra services qa data lead design; do
  git worktree remove "$PARENT_DIR/${PROJECT_NAME}-${agent}" 2>/dev/null
  git branch -d $SPRINT/$agent 2>/dev/null
done
git worktree remove "$PARENT_DIR/${PROJECT_NAME}-integration" 2>/dev/null
```

---

**Sprint Planning Source:** [Your progress tracker]
