---
name: sitemap
description: Turn an explore doc or idea into a sitemap - every page or screen, the navigation model, URL patterns, key user flows and what each page must hold - saved to plans/ as the input for design and the roadmap. Use when the user says sitemap, page list, information architecture, IA, screens, navigation, "what pages do we need", or after /explore for any product with a UI.
argument-hint: "[explore doc path or the idea]"
---

# Sitemap

> The step between `/explore` and design. It fixes WHAT pages exist and what each one must do, so the design step draws the right screens and the roadmap knows the surface it has to build.

## Variables

source: $ARGUMENTS (a `plans/explore-*.md` path, or a short description of the product) (if that's still an unfilled placeholder, the arguments are the text the person typed after the skill's name)

**Output:** `plans/sitemap-YYYY-MM-DD-<slug>.md`
**Downstream:** `/design-handoff` (design brief + ingest), then `/roadmap`.

Interactive: present each stage, then STOP and wait. Never run all stages at once.

---

## Stage 1: INPUT

1. If `source` is a file, read it. Otherwise look for the newest `plans/explore-*.md` that matches; if none fits, ask 3 questions max: who uses it, the top 3 jobs they come to do, and what "done" looks like. A product with no clear users or jobs goes back to `/explore`: say so and stop.
2. Read `CLAUDE.md` and any existing routes in the code (router files, `pages/`, `app/`, `src/pages`, `src/content`) so an existing product is mapped, not reinvented.
3. List the user types and their top jobs in one short table.

**STOP and wait.**

## Stage 2: PAGE TREE

1. Draft the tree as an indented list, max 3 levels deep. Mark each page `public`, `auth` or `admin`.
2. For each page, one line: its job, the ONE primary action, and the data it shows or edits.
3. Push back on pages that are really a state (empty, error, modal) or a section of another page; list states under their page instead.
4. Flag pages that only exist "because sites have them". Cut unless the user wants them.

**STOP and wait.**

## Stage 3: NAVIGATION + URLS + FLOWS

1. Navigation model: global nav, local nav, utility nav (account, settings, help), footer.
2. URL pattern per page (`/projects/:id/settings`), kebab-case, stable, no IDs where a slug works.
3. The 3-5 key flows as step lists that cross pages (e.g. sign up -> onboarding -> first project). Every step must land on a page in the tree; a step with no page means the tree is missing one.
4. Shared pieces that appear on many pages (header, search, cards, tables): name them once, they become design components.

**STOP and wait.**

## Stage 4: WRITE

Write `plans/sitemap-YYYY-MM-DD-<slug>.md`:

```markdown
# Sitemap: <product>

**Created:** YYYY-MM-DD
**Status:** Mapped
**Source:** <explore doc path or "idea">

## Users and jobs
| User | Top jobs |

## Page tree
<indented list, access tag per page>

## Pages
| Page | URL | Access | Job | Primary action | Data | States |

## Navigation
<global / local / utility / footer>

## Key flows
1. <flow name>: page -> page -> page

## Shared components
<name: where it appears>

## Design brief
<A ready-to-paste prompt for Claude Design (or any design tool): product in 2 sentences, audience,
tone, the page list with each page's job and primary action, shared components, and
"design every page in the Pages table, desktop + mobile, including the listed states".
No brand assets invented: say "use the design system" if one exists, otherwise ask for a direction.>

## Open questions
```

Commit it by explicit pathspec (`git add -- <file>`, `git commit -m '<msg>' -- <file>`), then push if a remote exists. Report the path and the next step: `/design-handoff <sitemap path>`.

## Rules

- The sitemap is the contract for the surface: design and roadmap reference it, they don't restate it.
- No visual decisions here (colours, layout, fonts): those belong to design.
- No tasks: those belong to plans.
