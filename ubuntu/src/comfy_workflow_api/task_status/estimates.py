"""Remaining-time estimates from comparable verified runs or an uninterrupted node."""
from collections import deque
import math

from . import Estimate


def age_estimate(estimate, age):
    """Rebase a recent remote/step estimate to query time while its window still holds."""
    if estimate is None or age < 0 or age >= estimate['max_seconds']:
        return None
    return {**estimate, 'min_seconds': max(0, math.floor(estimate['min_seconds'] - age)),
            'max_seconds': math.ceil(estimate['max_seconds'] - age)}


def interval(values):
    ordered = sorted(values)
    last = len(ordered) - 1
    return ordered[math.floor(.2 * last)], ordered[math.ceil(.8 * last)]


def historical(durations, elapsed):
    remaining = [duration - elapsed for duration in durations if duration > elapsed]
    if len(remaining) < 8:
        return None
    low, high = interval(remaining)
    return Estimate.bounds(low, high, 'history', len(remaining))


class StepRate:
    def __init__(self):
        self.previous = None
        self.intervals = deque(maxlen=8)

    def measure(self, current, total, when):
        prior = self.previous
        if prior is None or prior[1] != total or current < prior[0] or when < prior[2]:
            self.intervals.clear()
        elif current > prior[0] and when > prior[2]:
            self.intervals.append((when - prior[2]) / (current - prior[0]))
        if prior is None or (current, total) != prior[:2] or when < prior[2]:
            self.previous = current, total, when
        if len(self.intervals) < 3 or current == total:
            return None
        low, high = interval(self.intervals)
        return Estimate.bounds(low * (total-current), high * (total-current), 'step_rate', len(self.intervals))
