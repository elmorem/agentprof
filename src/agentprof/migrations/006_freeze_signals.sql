-- Migration 006: signals for diagnosing whole-machine freezes.
--  * os_pressure_level: macOS's own memory-pressure level (1 normal, 2 warning, 4 critical),
--    from kern.memorystatus_vm_pressure_level (unprivileged).
--  * pytest_runs / pytest_workers: pytest invocations and their direct xdist worker children,
--    counted by the collector with the same rule as pytest-guard.sh, so concurrency is visible
--    whether or not commands are wrapped.
PRAGMA user_version = 6;

ALTER TABLE host_sample ADD COLUMN os_pressure_level INTEGER;
ALTER TABLE host_sample ADD COLUMN pytest_runs INTEGER;
ALTER TABLE host_sample ADD COLUMN pytest_workers INTEGER;
