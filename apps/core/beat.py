"""The beat scheduler that `worker-io` embeds (`celery worker -B`)."""

import os

from celery.beat import PersistentScheduler

# Above every descriptor number the worker has open when it forks beat (about ten).
RESERVED_BELOW = 64


def reserve_low_descriptors() -> None:
    """Fill the free descriptor numbers below RESERVED_BELOW with /dev/null, for good.

    Beat runs in a fork of the worker. Celery closes the inherited descriptors there, but the Python
    objects that owned them (the epolls of the Redis transport) still know the numbers. The garbage
    collector frees those objects at some later moment and closes the same numbers again. Without
    the placeholders, that hits whatever took a number since: the lock file of the schedule, and
    beat dies with "locking protocol", or a connection to Redis.
    """
    while (descriptor := os.open(os.devnull, os.O_RDONLY)) < RESERVED_BELOW:
        pass
    os.close(descriptor)


class ForkSafeScheduler(PersistentScheduler):
    """Celery's default scheduler, with a schedule file that a stale object cannot close."""

    def setup_schedule(self) -> None:
        reserve_low_descriptors()
        super().setup_schedule()
