"""Continuous attention curves; independent screen/audio channels, no game rules."""
import math
import threading
import time

POINTS = [(0, 300, 300), (10, 90, 120), (25, 20, 30), (50, 5, 10), (75, 2, 4), (100, 1, 2)]
CHANNELS = ('screen', 'system_audio', 'microphone')


def interval(score, column=1):
    score = max(0, min(100, float(score)))
    for left, right in zip(POINTS, POINTS[1:]):
        if score <= right[0]:
            fraction = (score - left[0]) / (right[0] - left[0])
            return math.exp(math.log(left[column]) * (1-fraction) + math.log(right[column]) * fraction)
    return float(POINTS[-1][column])


def attention(value):
    if not isinstance(value, dict):
        raise ValueError('Model must return attention for screen, system_audio, microphone')
    for key in CHANNELS:
        number = value.get(key)
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or not 0 <= number <= 100:
            raise ValueError('Attention scores must be finite numbers from 0 to 100')
    return {key: float(value[key]) for key in CHANNELS}


class Adaptive:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.updated = self.last_model = clock()
        self.scores = dict.fromkeys(CHANNELS, 75.0)
        self.targets = dict(self.scores)
        self.boosts = {key: (75.0, clock()+30) for key in CHANNELS}
        self.disabled = set()
        self.boost_times = dict.fromkeys(CHANNELS, clock())

    def disable(self, channel):
        with self.lock:
            self.disabled.add(channel)
            self.targets[channel] = self.scores[channel] = 0
            self.boosts[channel] = (0, 0)

    def recommend(self, values, observed_through=None, consumed=()):
        values = attention(values)
        with self.lock:
            self.tick()
            self.targets.update(values)
            for key in self.disabled:
                self.targets[key] = 0
            if observed_through is not None:
                for key in ('screen', *consumed):
                    if self.boost_times[key] <= observed_through:
                        self.boosts[key] = (0, 0)
            self.last_model = self.clock()

    def boost(self, channel, score=85, duration=30):
        with self.lock:
            if channel in self.disabled:
                return
            self.tick()
            previous, until = self.boosts[channel]
            self.boosts[channel] = (max(score, previous) if until > self.clock() else score,
                                    max(until, self.clock()+duration))
            self.boost_times[channel] = self.clock()
            self.scores[channel] = max(self.scores[channel], score)

    def tick(self):
        with self.lock:
            now = self.clock()
            dt = max(0, now-self.updated)
            for key in CHANNELS:
                if key in self.disabled:
                    self.scores[key] = 0
                    continue
                # A stale recommendation fades; local wake signals remain independent.
                target = self.targets[key] * math.exp(-max(0, now-self.last_model-30)/120)
                boost, until = self.boosts[key]
                if now < until:
                    target = max(target, boost)
                tau = 1.5 if target > self.scores[key] else 45
                self.scores[key] += (target-self.scores[key]) * (1-math.exp(-dt/tau))
            self.updated = now
            return dict(self.scores)

    def snapshot(self):
        scores = self.tick()
        return dict(scores={k: round(v, 2) for k, v in scores.items()},
                    targets=dict(self.targets), screen_interval_s=interval(scores['screen']),
                    model_interval_s=interval(max(scores.values()), 2),
                    audio={k: dict(silence_hold_s=3+57*(scores[k]/100)**2,
                                   finalize_interval_s=3-2*scores[k]/100)
                           for k in CHANNELS if k != 'screen'})
