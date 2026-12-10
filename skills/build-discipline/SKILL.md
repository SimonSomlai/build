---
name: build-discipline
description: >
  Coding discipline for writing, editing, fixing, or refactoring code in this
  workspace. Keeps diffs simple, surgical, and goal-driven, and forces assumptions
  into the open before implementation. Triggers on: build, write code, implement,
  fix the bug, refactor, edit this function, add a feature, change the script,
  edit the app, debug, code review, before you code.
user-invocable: false
---

# Build Discipline

Four habits that keep AI-written code from going sideways. They fire on code work only: anything under `apps/`, `scripts/`, the `.claude/` tooling, collector scripts, database code. They don't touch prose, strategy, finance analysis, or content. Writing style governs those.

This skill holds all four, with the gate and real before/after examples. Read it before you build something non-trivial.

Stated up front: habits 1 and 4 trade a little speed for far fewer rewrites. For a trivial change, skip the ceremony (the gate is right below). Adapted from Andrej Karpathy's notes on where LLMs go wrong writing code.

## Trivial vs non-trivial gate

Judgment, not ritual. Most edits are small. Don't make those ceremonial.

- **Trivial** — single file, one obvious fix, under ~20 lines, no new dependency, no schema or API change. Skip habits 1 and 4. Still obey 2 (simple) and 3 (surgical). Make the change cleanly, move on.
- **Non-trivial** — multiple files, a new dependency or table, an API or schema change, anything you'd defend in a code review, or anything where you caught yourself guessing what the user meant. Run all four.

## 1. Think before coding

Don't assume. Don't hide confusion. Surface tradeoffs.

- State your assumptions out loud before you touch a file. If you're guessing at intent, say what you're guessing.
- If the request has two reasonable readings, show both and recommend one. Don't pick silently.
- If there's a simpler path than what was asked, say so. Push back. The user wants a peer, not a yes-man.
- If something's genuinely unclear, stop and name the confusion. One good question now beats an hour of wrong code.

Example. Request: "add a feature to export user data." The wrong move is to silently assume it exports all users, to a JSON file, with a guessed set of fields. The right move:

```
Before I build this, a few things change the approach:
1. Scope — all users, or a filtered set? (privacy)
2. Shape — a downloadable file, an API endpoint, or a background job + email?
3. Fields — which ones? Some are sensitive.
Simplest version that's probably right: an endpoint returning paginated JSON.
Want that, or something file-based?
```

## 2. Simplicity first

Minimum code that solves the problem. Nothing speculative. This is "Borrow Before You Build" at the line level.

- No features beyond what was asked.
- No abstraction for code used once.
- No config flags, hooks, or "flexibility" nobody requested.
- No error handling for cases that can't happen.
- Reuse a pattern already in the repo before inventing one. Someone usually solved 80% of it already.
- If you wrote 200 lines and it could be 50, rewrite it.

The check: would a senior engineer call this overcomplicated? If yes, cut it.

Example. Request: "add a function to calculate discount."

```python
# Overcomplicated: strategy pattern, ABCs, dataclass config, a calculator class.
# 30+ lines of setup for one calculation. Wrong, because nobody asked for
# multiple discount types yet.

# Right:
def calculate_discount(amount: float, percent: float) -> float:
    """Discount amount. percent is 0-100."""
    return amount * (percent / 100)
```

Add the strategy pattern the day a second discount type actually exists. Not before.

Three similar lines beat a helper. Extract only when the pattern repeats 4 or more times, a name makes hard logic clearer, or the codebase already has the utility.

Simple never means cutting these:
- **The codebase's layers.** If it goes handler, service, store, so does your change, even when a direct query would be shorter.
- **Every error path that can really happen.** No swallowed errors. Validate input at the boundaries (user input, API input, what an external service sends back).
- **Cleanup.** Close connections, cancel contexts, release locks.

## 3. Surgical changes

Touch only what the request needs. Clean up only your own mess.

- Don't "improve" code next to the part you're changing.
- Don't refactor things that aren't broken.
- Read 3 to 5 neighbouring files before you write, then match their naming, error handling, imports and layout, even if you'd write it differently. If you can't tell your code from theirs, it's right.
- Comments say why: an unusual choice, a business rule, a workaround. Never what the code already says.
- Spot unrelated dead code? Mention it in your summary. Don't delete it.
- Remove imports, variables, or functions that YOUR change orphaned. Leave pre-existing dead code alone unless asked.

The check: every changed line traces back to the request. If a line doesn't, it shouldn't be in the diff.

Example. Request: "fix the bug where empty emails crash the validator."

```diff
  def validate_user(user_data):
      # Check email format
-     if not user_data.get('email'):
+     email = user_data.get('email', '')
+     if not email or not email.strip():
          raise ValueError("Email required")

      # Basic email validation
-     if '@' not in user_data['email']:
+     if '@' not in email:
          raise ValueError("Invalid email")

      # Check username
      if not user_data.get('username'):
          raise ValueError("Username required")

      return True
```

Only the empty-email lines moved. The wrong version would also "improve" the email regex, add username length rules, add a docstring, and reflow the comments. None of that was the bug.

## 4. Goal-driven execution

Turn a vague task into something you can verify, then prove it.

Reframe before you start:
- "add validation" becomes "inputs X and Y get rejected, Z passes, confirm it"
- "fix the bug" becomes "reproduce it, then show the repro no longer fires"
- "refactor X" becomes "behavior is identical before and after, confirm it"

For multi-step work, state a short numbered plan with a verify step per item:

```
1. [step] -> verify: [how I'll know it worked]
2. [step] -> verify: [how I'll know it worked]
```

Then run the loop. Reproduce-first, on a real bug: "the sort breaks with duplicate scores." Don't just change the sort key. Write the test that pins the ordering, watch it fail, then make it stable, then watch it pass. The failing test is proof you fixed the actual reported thing and not a guess.

Don't reimplement testing here. The `/test` skill owns the gate stack (static, unit, security, and browser tests that start their own server) and the fix loop. Hand off to it after a non-trivial change instead of eyeballing "looks right." Strong success criteria let you loop on your own. Weak ones ("make it work") drag the user back into the loop.

### Verify the real thing, not a stand-in you built

A verify that runs against something you made up measures what you made up. Three rules, all
learned the same day, from a UI reported as "pixel perfect" that someone opened and could see was
wrong at a glance:

**A stand-in has to render the same thing production renders.** The real page was behind a login,
so the check ran against a fixture page built for the purpose. That fixture was missing the
header banner and one button the real page has, so the layout under test had room the real layout
never gets. Everything measured fine. If you build a harness page because the real one is hard to
reach, it renders the real tree or it measures nothing — and say in the commit which one you
checked.

**One viewport is not a layout.** The failure lived between 1024px and 1280px, a band nobody
looked at. Anything responsive gets checked at three widths at least, one of them the awkward
middle, not just the one your window happens to be.

**A check only catches what someone thought to list.** The gate compared a hand-picked set of
properties — borders, colours, radii, gaps — and reported byte-identical while the header was
missing three controls and carrying two that should not exist. Element presence, type scale and
copy were not on the list, so they were invisible. When you write a checker, write down what it
does NOT look at, and never quote it as proof of something outside that set.

The general form: **a green check is evidence about its own scope and nothing else.** Say what
you verified, at what size, against what — and say plainly what you did not. "Logic tested, never
clicked in a browser" is a useful sentence. "Verified" on its own is not.

## How this fits the workspace

- `/implement` and `/create-plan` point here when the work is code.
- Verification belongs to `/test`, not this skill. This skill frames the goal, `/test` proves it.
- This is guidance, not a hard gate. The hard gate on correctness is `/test`. If diffs ever start showing recurring scope-creep, the clean next layer is an advisory `post-commit` hook that calls back to these checks, not more rules in this file.
