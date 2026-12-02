"""Best-effort resource summary for H3 execution, independent of thermal control."""
import logging

from ...storage import write_json
from .probe import memory


def _counter(path):
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


class TaskResources:
    def __init__(self, pci):
        self.pci = pci
        self.summary = {
            'vram_before_bytes': None,
            'vram_peak_bytes': None,
            'vram_total_bytes': None,
            'mem_available_min_bytes': None,
            'vram_sample_count': 0,
        }

    def sample(self, *, before_submit=False):
        available = memory()['available_bytes']
        if type(available) is int and available >= 0:
            previous = self.summary['mem_available_min_bytes']
            self.summary['mem_available_min_bytes'] = available if previous is None else min(previous, available)

        total = _counter(self.pci / 'mem_info_vram_total')
        if total is None or total <= 0 or self.summary['vram_total_bytes'] not in (None, total):
            return
        self.summary['vram_total_bytes'] = total
        used = _counter(self.pci / 'mem_info_vram_used')
        if used is None or not 0 <= used <= total:
            return
        if before_submit:
            self.summary['vram_before_bytes'] = used
        peak = self.summary['vram_peak_bytes']
        self.summary['vram_peak_bytes'] = used if peak is None else max(peak, used)
        self.summary['vram_sample_count'] += 1

    def save(self, scope):
        try:
            write_json(scope / 'resources.json', self.summary, create_parent=False)
        except OSError as exc:
            logging.getLogger(__name__).warning('Could not save H3 resources for task %s: %s', scope.name, exc)
