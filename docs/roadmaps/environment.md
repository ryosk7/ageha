---
name: environment
goal: Any repository the person develops with ageha works in the implementer's sandbox without hand-written lists, and agents can see and operate the app they build in a browser, without widening what an injected instruction could reach (D-0067).
---
## Steps

### S1: The sandbox is checked before any task
status: done
pr: 127
purpose: `ageha env check` runs the toolchain, git and the verify command inside the exact sandbox the
  implementer gets, in the repository at hand, and says what fails and why.

### S2: The toolchain is detected
status: done
pr: 128
purpose: The tools the repository uses (version files, the executables actually resolved for ruby, node, python,
  go, rust and the like) are found, made readable in the sandbox and put on its PATH; no fixed list of homes.

### S3: git works in any worktree layout
status: done
pr: 126
purpose: A worktree of a bare repository (or any linked worktree) can run git status, diff and log in the
  sandbox: its git common directory is readable, its own admin directory writable.

### S4: The OS sandbox is the boundary
status: done
pr: 129
purpose: The per-command allow list goes; any command runs inside the sandbox, which alone limits what it may
  read, write and reach. Dangerous operations stay denied.

### S5: Dependencies come from the lockfiles, outside the sandbox
status: done
pr: 131
purpose: Before implementing, and when a round changes a lockfile, fixed commands for the repository's package
  managers (bundle install, npm ci and the like) run outside the sandbox with network; the model never fetches.

### S6: A browser for agents
status: todo
purpose: The harness runs the app's dev server and a headless browser (Playwright MCP, isolated profile, pinned
  version) together in a network namespace with only loopback; the implementer operates the page through it,
  reviewers only look, and a committed browser test is the lasting evidence.
