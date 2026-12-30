"""Batch results shared by the worker, console and history reader."""

PLAY_STORE_HANDOFF_EXIT = 20


def finished_batch_state(completed: int, failed: int, exit_code: int | None) -> str:
    if exit_code == PLAY_STORE_HANDOFF_EXIT:
        return "play_store_manual"
    if failed or exit_code:
        return "partial" if completed else "failed"
    return "finished"
