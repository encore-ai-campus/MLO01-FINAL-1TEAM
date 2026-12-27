"""DB 에서 주기마다 읽은 수를 지표로 내보내는 수집기(`metrics.py` 의 `db_counts` · `unverified`)."""
import time
from collections.abc import Iterator, Mapping

from prometheus_client.core import GaugeMetricFamily


class Reading:
    """한 번에 읽은 DB 의 수. 못 읽었거나 읽은 지 오래면 아무것도 내지 않음: 옛 값을 새것처럼 보이지 않게(값이 없는 것은 `absent()` 로 알림)."""

    def __init__(self, names: Mapping[str, tuple[str, str | None]]) -> None:
        self.names = names
        self.forget()

    def put(self, values: Mapping, fresh_s: float) -> None:
        """방금 읽은 값(`names` 의 이름마다). 다음에 읽지 못해도 `fresh_s` 뒤에는 내지 않음."""
        self.read = (values, time.monotonic() + fresh_s)

    def forget(self) -> None:
        self.read: tuple[Mapping, float] = ({}, 0.0)

    def collect(self) -> Iterator[GaugeMetricFamily]:
        values, fresh_until = self.read
        if not values or time.monotonic() > fresh_until:
            return
        for key, (name, label) in self.names.items():
            family = GaugeMetricFamily(name, name, labels=[label] if label else [])
            for value, number in values[key].items() if label else (("", values[key]),):
                if number is not None:
                    family.add_metric([value] if label else [], number)
            yield family
