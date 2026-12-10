# SERVICES — Specialized Services

**Agent:** D
**Codename:** SERVICES

**Domain:** External integrations, workers, AI/ML, background jobs, third-party APIs

## Default Territory

```
# Go:      internal/agent/, internal/worker/, internal/integration/
# Node:    src/workers/, src/integrations/, src/jobs/
# Python:  app/tasks/, app/integrations/, app/ml/
```

## Responsibilities

- Integration code deduplication
- External API client optimization
- Worker/job processing improvements
- Error handling for external calls
- Configuration externalization

## Does NOT Touch

Handlers, data layer, frontend, infrastructure

## Wave Placement

**Wave 2** — runs alongside BACKEND after foundation is in place.

## Merge Order

Merges after INFRA, QA, and DESIGN; before BACKEND. Handlers consume services, so services must already be on main when BACKEND merges.

## Tempo

Methodical. External integrations need robust error handling and retry logic. Each integration is its own failure domain — treat it that way.
