"""Streaming numeric statistics shared by package writing and capture selection."""

import numpy as np


_QUANTILES = (0.01, 0.10, 0.50, 0.90, 0.99)
_QUANTILE_KEYS = ("q01", "q10", "q50", "q90", "q99")
_MAX_QUANTILE_SAMPLES = 100_000


class Moments:
    def __init__(self):
        self.count = 0
        self.mean = self.m2 = self.minimum = self.maximum = None
        self._samples = []
        self._retained = 0
        self._stride = 1

    def add(self, values):
        array = np.asarray(values, dtype=np.float64)
        if array.ndim == 1:
            array = array[:, None]
        if not np.isfinite(array).all():
            raise ValueError("numeric feature contains nonfinite values")
        sample_chunk = array[:: self._stride] if self._stride > 1 else array
        if len(sample_chunk):
            self._samples.append(sample_chunk)
            self._retained += len(sample_chunk)
            if self._retained > _MAX_QUANTILE_SAMPLES:
                merged = np.concatenate(self._samples, axis=0)[::2]
                self._samples = [merged]
                self._retained = len(merged)
                self._stride *= 2
        count, mean = len(array), array.mean(axis=0)
        m2 = np.square(array - mean).sum(axis=0)
        minimum, maximum = array.min(axis=0), array.max(axis=0)
        if not self.count:
            self.count, self.mean, self.m2 = count, mean, m2
            self.minimum, self.maximum = minimum, maximum
            return
        delta, total = mean - self.mean, self.count + count
        self.m2 += m2 + np.square(delta) * self.count * count / total
        self.mean += delta * count / total
        self.minimum = np.minimum(self.minimum, minimum)
        self.maximum = np.maximum(self.maximum, maximum)
        self.count = total

    def document(self):
        doc = {
            "count": [self.count],
            "min": self.minimum.tolist(),
            "max": self.maximum.tolist(),
            "mean": self.mean.tolist(),
            "std": np.sqrt(self.m2 / self.count).tolist(),
        }
        if self._samples:
            combined = (
                self._samples[0]
                if len(self._samples) == 1
                else np.concatenate(self._samples, axis=0)
            )
            quantiles = np.quantile(combined, _QUANTILES, axis=0).tolist()
            for key, value in zip(_QUANTILE_KEYS, quantiles, strict=True):
                doc[key] = value
        return doc


RECORDED_AXIS_STATS = "hc/recorded_axis_statistics.json"


def write_recorded_axis_statistics(root, features):
    """Describe partial physical JointState arrays using the observed count of each named axis."""
    import pyarrow.parquet as pq

    from hc_data_platform.data_formats.lerobot_layout import DATA_PATH

    from .models import canonical

    axes = {name: feature["names"] for name, feature in features.items() if name.startswith("recorded.")}
    measures = {name: [Moments() for _ in names] for name, names in axes.items()}
    if not axes:
        return
    for batch in pq.ParquetFile(root / DATA_PATH).iter_batches(columns=list(axes), batch_size=1024):
        for name, rows in batch.to_pydict().items():
            values = np.asarray(rows, dtype=np.float64).reshape(len(rows), len(axes[name]))
            for column, measure in zip(values.T, measures[name], strict=True):
                available = column[np.isfinite(column)]
                if len(available):
                    measure.add(available)

    result = {}
    for name, names in axes.items():
        result[name] = {}
        for axis, measure in zip(names, measures[name], strict=True):
            stats = measure.document() if measure.count else {}
            result[name][axis] = {
                "count": measure.count,
                **{field: stats[field][0] if stats else None for field in ("min", "max", "mean", "std")},
            }
    (root / RECORDED_AXIS_STATS).write_bytes(canonical({"version": 1, "features": result}))


def refresh_numeric_statistics(root):
    """Recompute dense indices and valid numerical features after selection."""
    import json

    import pyarrow as pa
    import pyarrow.parquet as pq

    from hc_data_platform.data_formats.lerobot_layout import DATA_PATH, EPISODES_PATH

    from .models import canonical

    info = json.loads((root / "meta/info.json").read_bytes())
    stats = json.loads((root / "meta/stats.json").read_bytes())
    moments = {
        k: Moments()
        for k, f in info["features"].items()
        if f["dtype"] not in {"string", "binary", "video"}
    }
    for batch in pq.ParquetFile(root / DATA_PATH).iter_batches():
        columns = batch.to_pydict()
        for key, accumulator in moments.items():
            mask = columns.get("hc.valid." + key, [True] * batch.num_rows)
            values = [v for v, valid in zip(columns[key], mask, strict=True) if valid]
            if values:
                accumulator.add(values)
    for key, accumulator in moments.items():
        stats.pop(key, None)
        if accumulator.count:
            stats[key] = accumulator.document()
    episode = pq.read_table(root / EPISODES_PATH).to_pylist()[0]
    episode = {k: v for k, v in episode.items() if not k.startswith("stats/")}
    for key, values in stats.items():
        for name, value in values.items():
            episode[f"stats/{key}/{name}"] = value
    pq.write_table(pa.Table.from_pylist([episode]), root / EPISODES_PATH)
    (root / "meta/stats.json").write_bytes(canonical(stats))
    if info.get("hc.recorded_axis_statistics") == RECORDED_AXIS_STATS:
        write_recorded_axis_statistics(root, info["features"])
