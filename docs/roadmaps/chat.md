---
name: chat
goal: Bare `ageha` opens ageha's own chat, where the person talks to their bots and approves changes, on PC and on a phone (D-0025, D-0026, D-0027, D-0035).
---
## Steps

### S1: One approval module with the human check at the merge entry point
status: done
pr: 19
purpose: The terminal and the chat share one approval implementation, and no caller can approve without
  the human check.

### S2: A minimal chat screen
status: done
pr: 21
purpose: Bare `ageha` opens a chat over the chat log; `/approve` is handled by the screen itself (never by a
  bot), with the same summary and y/N as `ageha approve`.

### S3: chief joins the chat
status: doing
purpose: The chief bot answers in the chat from its folder (AGENTS.md) and hands code changes to the
  pipeline.

### S4: Layouts for PC and phone
status: todo
purpose: Rex panes on a wide screen, one column on a phone.

### S5: Emblem and avatars
status: todo
purpose: A rotating 3D swallowtail emblem and per-bot animated avatars that show each bot's state.

### S6: The rest of the roster and user-made bots
status: todo
purpose: scout, architect, critic, builder and judge take part; the person can make their own bots.
