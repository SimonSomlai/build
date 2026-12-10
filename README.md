# build

One Claude Code plugin that takes an idea all the way to a running build.

```
/blueprint "<idea>"
  1. /build:explore          idea      -> plans/explore-*.md
  2. /build:sitemap          sitemap   -> plans/sitemap-*.md   (pages, nav, URLs, flows, design brief)
  3. /build:design-handoff   design    -> design/ + plans/design-*.md
                             (brief -> Claude Design -> "Handoff to Claude Code" bundle -> ingest;
                              fallback: HTML prototypes via the frontend-design skill)
  4. /build:roadmap          roadmap   -> plans/roadmaps/*.md  (components, seams, sequence)
  5. /build:create-plan      plans     -> plans/*.md           (one per component, Initiative-tagged)
  6. /build:implement-loop   build     (or /build:implement, /build:dispatch-sprint, under /build:orchestrate)
```

Every step stops for your OK. `/build:blueprint` with no argument works out where the chain is from the files in `plans/` and carries on.

Other skills: `test`, `multi-mode-review`, `next-big-goal`, `build-discipline`. Agent: `build-executor`. Hooks: test read-only guard, open-loop notice.

## Install

```
/plugin marketplace add SimonSomlai/build
/plugin install build@build
```
(Private repo: Claude Code needs GitHub access to it.)
