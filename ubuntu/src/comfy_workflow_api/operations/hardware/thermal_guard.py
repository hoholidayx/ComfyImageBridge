"""Read and evaluate the two AMD GPU signals used by Bridge thermal protection."""
from collections import deque
from pathlib import Path


SAMPLE_SECONDS = 1
MAX_SAMPLE_GAP = 1.75
HOTSPOT_LIMIT = 100
FAN_LIMIT = 80
HOT_SECONDS = 10
COOLDOWN_HOTSPOT = 97
COOLDOWN_SAMPLES = 3
WINDOW_SIZE = 32


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def sample(pci, *, devices=Path('/sys/bus/pci/devices')):
    if pci is None:
        cards = [device.name for device in devices.glob('*')
                 if _read(device / 'vendor') == '0x1002' and (_read(device / 'class') or '').startswith('0x03')
                 and (device / 'driver').resolve().name == 'amdgpu']
        pci = cards[0] if len(cards) == 1 else None
    reading = {'pci': pci, 'hotspot_c': None, 'fan_pwm_percent': None}
    if pci is None:
        return reading
    sensors = [path for path in (devices / pci / 'hwmon').glob('hwmon*') if _read(path / 'name') == 'amdgpu']
    if len(sensors) != 1:
        return reading
    sensor = sensors[0]
    hotspots = [path for path in sensor.glob('temp*_label') if _read(path) == 'junction']
    if len(hotspots) == 1:
        hotspot = _read(hotspots[0].with_name(hotspots[0].name.replace('_label', '_input')))
        if hotspot and hotspot.isascii() and hotspot.isdecimal() and 0 < int(hotspot) < 200_000:
            reading['hotspot_c'] = int(hotspot) / 1000
    pwm = _read(sensor / 'pwm1')
    if pwm and pwm.isascii() and pwm.isdecimal() and int(pwm) <= 255:
        reading['fan_pwm_percent'] = int(pwm) * 100 / 255
    return reading


class ThermalWindow:
    def __init__(self, *, cooling=False):
        self.recent = deque(maxlen=WINDOW_SIZE)
        self.cooling = cooling
        self.hot_since = None
        self.cool_samples = 0

    def observe(self, at, hotspot, fan):
        if self.recent and not 0 < at - self.recent[-1][0] <= MAX_SAMPLE_GAP:
            self.hot_since = None
            self.cool_samples = 0
        self.recent.append((at, hotspot, fan))
        valid = hotspot is not None and fan is not None
        if self.cooling:
            cool = valid and hotspot < COOLDOWN_HOTSPOT and fan < FAN_LIMIT
            self.cool_samples = self.cool_samples + 1 if cool else 0
            if self.cool_samples == COOLDOWN_SAMPLES:
                self.cooling = False
                self.cool_samples = 0
        elif valid and hotspot > HOTSPOT_LIMIT and fan >= FAN_LIMIT:
            if self.hot_since is None:
                self.hot_since = at
            if at - self.hot_since > HOT_SECONDS:
                self.cooling = True
                self.hot_since = None
        else:
            self.hot_since = None
        return self.cooling
