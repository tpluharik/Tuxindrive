# TuxInDrive synchronization and code review November 2026

The explicit **Synchronize all now** command now enables and persists saved
folders and streaming drives before dispatching normal manual work. Safety and
transfer-policy checks remain effective. The three additional findings below are
also fixed in 0.26.84. This review covers desktop synchronization admission,
scheduling, pause/recovery, callbacks, background mail activities, process safety
and distribution verification; it is not an exhaustive security assessment.

The base is main commit `4109079909653224767d40a50fa277906f1eb8be`, fetched
on 29 November 2026. The fixes target version 0.26.84. No dependency, build-input
lock or signing identity changed; the Windows parser gate is strengthened.

## Completed synchronization fixes

- The tray action previously filtered out disabled jobs. The new controller
  command explicitly enables all eligible saved jobs, including manual-only AI
  backups, and saves once before starting any worker. Manual-only scheduling
  remains unchanged, active jobs are not duplicated, and completed one-time
  invitations are not replayed.
- Individual manual resume previously changed only memory until a later result
  saved configuration. Resume and retry-counter reset are now durable even if
  transfer policy defers work or a worker is already active.
- The pause checkbox previously retained its own state independently of saved
  jobs. It now follows configuration; presentation updates block its toggle
  handler so refreshing the check cannot pause or enable other jobs.
- Streaming bandwidth was configured before a manually resumed drive became
  enabled. Enabling now precedes configuration, so the consumer budget includes
  every resumed drive.
- Preparing an unusable local folder could raise an uncaught `OSError` from
  `SyncEngine.run_async`, interrupting bulk dispatch. It now returns a failed job
  result without admitting a worker, allowing other folders to proceed.

Integrity, mass-change, verification and recovery failures can still disable the
affected job again. The update does not skip previews, clear synchronization
baselines, repair credentials or override battery/network/time-window limits.
Automatic scheduler requests still cannot enable disabled jobs. Error evidence
remains visible until a successful run clears it.

A read-only check of the installed configuration found eight jobs and zero
disabled jobs at review time. That snapshot does not establish the cause of any
earlier disabled state. The existing result handler intentionally disables jobs
after safety failures or three identical non-transient failures; explicit
temporary DNS/network failures instead retain bounded retry backoff.

## Additional findings fixed in 0.26.84

### P1 Invalid administrator policy permits unrestricted fallback

Previously, in [`TuxInDriveApplication.__init__`](../src/tuxindrive/app.py), a
`RuntimeError` from policy loading is logged, then replaced with an unrestricted
`ManagedPolicy()`. [`ManagedPolicy`](../src/tuxindrive/managed_policy.py#L21)
defaults allow content indexing and cloud copy. Executing the actual initializer
exception block with a synthetic invalid-policy loader produced an inactive
policy with Gmail and content indexing allowed. A malformed deployed policy can
therefore remove restrictions instead of stopping the affected operations.

The new `desktop_policy` loader returns a distinct blocked state for invalid or
unreadable policy, including dangling symlinks. Cached admission checks protect
the sync engine, queued workers, mounts, callbacks, rclone/Proton installation,
provider commands and browser authorization, reconnect paths, and mail refresh.
Settings, diagnostics and offline indexes remain available; invalid policy does
not erase cached mail content. Repair and restart restores access. An absent
policy retains personal-desktop defaults. Regressions cover malformed JSON,
unsafe permissions, unreadable files/metadata, UTF-8 errors and existing jobs.
No periodic policy-file scans are added.

### P2 Manual only backups can still start background monitors

Previously, [`SyncEngine.start_callbacks`](../src/tuxindrive/engine.py) did not
check `enabled` or `allows_automatic_runs`. A synthetic initialized, raw Codex
backup with `manual_only=True` starts a change monitor. The monitor's startup
and remote polling can therefore scan files/provider metadata even though
[`_apply_incremental`](../src/tuxindrive/engine.py#L2078) blocks the eventual
automatic transfer. Compact conversation-text backups already skip callbacks.

Callback admission now retires existing monitors and rejects disabled/manual-only
jobs. Monitors check again before initial local/watch/provider work, after startup
waits and at provider-command admission. Incremental workers recheck after waiting
for a transfer slot. Regressions assert no scans or provider calls in manual-only
startup races and confirm ordinary automatic backups still create a monitor.
Explicit manual backups retain their normal transfer path.

### P2 Pending Windows native verification contains a script typo

Previously, [`verify_windows`](../scripts/verify-native-distribution.py) started its
PowerShell script with `+$ErrorActionPreference = 'Stop'`. The leading plus
prevents the intended assignment and can fail native verification when that
optional gate is enabled. Existing tests mock command output rather than parsing
the actual script, so they miss it. The default native-signing gate remains
disabled and this review did not configure certificates or signing services.

The stray plus is removed. The verifier uses one exported script constant, whose
actual first line and command use are asserted locally. Windows CI parses that
same script with PowerShell before building, even when native signing is pending.
Unsigned, wrong-certificate and untimestamped artifacts remain rejected when the
optional signing gate is enabled. There is no installed runtime impact.

## Validation and performance

All 834 guarded Python tests passed with temporary XDG roots and an isolated
virtual display. Fifteen sync-command tests cover bulk and individual resume, real tray activation,
policy deferral, safety pauses, retired invitations, streaming admission and
unusable-folder isolation. Real process termination tests remain restricted to
disposable CI containers; no live cloud sync, mailbox scan or application restart
was performed.

Eighteen additional regressions cover invalid-policy defaults and all affected
admission boundaries, callback startup races, and the actual native verifier.

Bandit 1.9.4 scanned all 72 Python files under `src` and `scripts`: zero
high-severity, 19 medium and 179 low heuristic warnings, identical counts to the
base. SQL warnings at the reviewed search/store sites use fixed query structure
and bound values; the updater temporary directory is private and uses exclusive
file creation. Executable permissions for the downloaded runtime are intentional.
URL-opening warnings remain sink-level review items, not proof that an arbitrary
scheme is accepted. No findings were hidden or suppressed. This scan is not a
dependency-vulnerability audit or proof that the application has no security bugs.

All seven synthetic reliability scenarios passed. Local search benchmarks
indexed 5,000 metadata records in 0.164 seconds with a 1.683 ms query, and 1,000
content records in 0.053 seconds. These single-host measurements are smoke checks,
not cross-platform performance guarantees. Search/indexing implementation and
transfer concurrency were not changed. The bulk-command regression additionally
requires only one configuration save and one policy evaluation for 81 jobs.

Detailed scan and benchmark output is retained alongside the checkout in
`work/sync-all-20261129-evidence`.
Native Windows/macOS execution, Android tests and publication are release CI
gates, separate from these local checks. Live-provider validation is not implied.
