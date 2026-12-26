# Product

<!-- impeccable:product-schema 1 -->

> Provenance: drafted by `/impeccable init` from repository evidence (`web/src`,
> `README.md`, `AGENTS.md`), then confirmed by the operator on 2026-12-10.

## Platform

web

## Users

**Primary — the swarm operator.** A single developer who delegates coding work to
autonomous agents (BoteX workers, tethered bots, harnesses on their own machines)
and has to stay on top of it while the work runs somewhere else: on a remote cloud
instance, or on a workstation that may be across the room. They use the app in
short, frequent check-ins, often from a phone or from a second browser tab, and
need to answer one question fast: *what is running, what is stuck, and what needs
me?*

**Secondary — the same person as reviewer.** Approving risky tool calls, triaging
"compiled truth" proposals, and curating the shared memory vault.

## Product Purpose

BoteX Control is the command center for BoteX Cloud and the local harness. It lets
the operator:

- **start work** — chat, delegate a task to the cloud engine, or dispatch a
  WorkOrder to an enrolled host over the Edge bridge;
- **watch it run** — live events and logs, progress, budgets, host and bot state;
- **intervene** — approve, pause, resume, cancel, fence;
- **maintain the system** — memory vault and graph, truth review, wallet and quotas,
  connection and notification settings.

Success means: nothing delegated is a black box, and nothing consequential happens
without the operator's explicit decision.

## Positioning

One screen for agents that do not run in one place. Most agent UIs assume the
executor sits behind the same API as the chat; here a single order can move between
a cloud engine and several physical hosts, each with its own harness, lease and
epoch, and the UI has to show that truthfully in real time.

## Operating Context

- One UI, two targets: BoteX Cloud (remote) or a local harness, chosen by backend
  URL plus bearer token in Settings. The token never leaves the device's storage.
- Work frequently executes on a different machine than the one showing the UI
  (Edge hosts on Windows and Linux).
- State arrives over a realtime socket that **will** drop: the shell shows the
  connection state and reconciles after reconnect instead of pretending.
- The operator is often on mobile or in another tab, which is why proactive
  notifications (Swarm Watch) exist and share one do-not-disturb / quiet-hours
  policy with the Windows voice HUD.
- Design and UX audits run against `web/mock-server.mjs` (populated fixtures, no
  provider calls, no real backend).

## Capabilities and Constraints

**Confirmed functionality** — hash-routed views: Chat, Tasks & WorkOrders (with
Personal Backlog, WorkOrder triage/reconcile, and worker recipes), Bots, Hosts,
Channels, Approvals, Truth review, Memory (list and graph), Wallet (with
BlackBox Rap Sheet), Settings. Installable PWA (Vue 3, Pinia, Tailwind CSS).
Polish (default) and English.

**Constraints future work must preserve:**

- Client code never names internal backend modules, routes, file paths or config
  keys; anything internal belongs behind an authenticated API response.
- Every user-facing string is localized in both languages; no hardcoded copy.
- Functional text never drops below the 11–12px legibility floor; touch targets
  are 44px on mobile and 36px on desktop.
- Status is never conveyed by color alone: a label, icon or shape always accompanies
  it.
- Dangerous or irreversible actions (fence, cancel, destructive approvals) ask for
  explicit confirmation; cost is shown before it is incurred.

**Undecided:** none recorded.

## Brand Commitments

- Name **BoteX Control**; the wordmark is the monogram **BX** in a rounded tile.
- Voice: plain, specific, operator-to-operator. Controls name their action; errors
  name the problem and the recovery. No marketing register inside the app.
- Type: Inter for prose and controls, JetBrains Mono for identifiers, logs and
  measurements.

## Evidence on Hand

- `README.md`, `AGENTS.md`, `docs/` — product and architecture facts.
- `web/mock-server.mjs` — populated, deterministic UI fixtures for audits.
- No screenshots, testimonials, benchmarks or pricing exist in the repository; do
  not fabricate any.

## Product Principles

1. **The active run is the page.** Whatever is executing right now gets the most
   space and the best position; history is one step away, not in the way.
2. **Consent is explicit.** Approvals, budgets and destructive actions surface
   before the fact, with their cost and consequence in plain words.
3. **Quiet unless it matters.** Notifications are opt-in, rate-limited and respect
   a single shared do-not-disturb policy across every device.
4. **One vocabulary.** A status, a cost or an event reads the same on every screen.
5. **Honest state.** Disconnected is shown as disconnected. Unknown is shown as
   unknown, never as a plausible guess.

## Accessibility & Inclusion

- Operate-mode surfaces used for real work, often one-handed on a phone.
- Keyboard-first: skip link, visible focus ring, logical tab order; screen-reader
  announcements for terminal transitions; live regions are polite and never steal
  focus.
- Color-blind safe by construction (non-color status signals); respects
  `prefers-reduced-motion`.
- Bystander privacy: on shared or public screens the operator can hide task details
  from notifications.
