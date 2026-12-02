"""Pure helpers for processor queue limits."""


def get_queue_limits(worker_count):
    worker_count = max(1, int(worker_count))
    return worker_count, max(1, worker_count * 2 - 1)


def get_next_batch_size(worker_count, pending_count):
    batch_size, max_simultaneous_tasks = get_queue_limits(worker_count)
    pending_count = max(0, int(pending_count))

    if pending_count > batch_size - 1:
        return 0

    return min(batch_size, max_simultaneous_tasks - pending_count)