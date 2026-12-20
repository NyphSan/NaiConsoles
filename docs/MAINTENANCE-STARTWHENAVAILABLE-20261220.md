# Local board startup reliability update

Date: 2026-12-20

The `CodexTeam Task Board` scheduled task now uses Windows Task Scheduler's `StartWhenAvailable` setting. This allows a missed logon trigger to be started when the scheduler becomes available. The task action remains the bounded `board_runner.py` wrapper for the existing loopback board.

Verification in the maintenance workspace confirmed the task is enabled and ready, `StartWhenAvailable` is enabled, and `http://127.0.0.1:8768/api/board` returned HTTP 200 without restarting the existing listener.

This note does not claim that wrapper-death recovery is guaranteed. The bounded child recovery evidence and remaining limitation are recorded in the private maintenance readback.
