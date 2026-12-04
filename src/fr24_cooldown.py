import math
import time


class Fr24Cooldown:
    """兩個 FR24 端點共用冷卻期。標記檔嘅修改時間係最近觸發時間。"""

    seconds = 30 * 60
    max_errors = 3

    def __init__(self, marker):
        self.marker = marker
        self.failures = {}

    def remaining_seconds(self):
        try:
            expires_at = self.marker.stat().st_mtime + self.seconds
        except FileNotFoundError:
            return 0
        return max(0, math.ceil(expires_at - time.time()))

    def success(self, endpoint):
        self.failures.pop(endpoint, None)

    def failure(self, endpoint, status):
        count = self.failures.get(endpoint, 0) + 1
        self.failures[endpoint] = count
        if status in (403, 429) or count >= self.max_errors:
            self.marker.touch()
            self.failures.clear()
            return True
        return False
