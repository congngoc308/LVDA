"""Statistics, pure Python (no numpy/scipy), seeded and reproducible.

- mean with a 95% CI by a nested (two-level) bootstrap: conversations are resampled with replacement, then the runs of
  each sampled conversation; turns inside a conversation stay together (they are correlated);
- percentiles (p50/p95) with the same bootstrap;
- McNemar's exact test on paired per-item correct/incorrect outcomes (majority over runs);
- paired bootstrap for the difference of continuous per-item scores;
- Wilson interval, Spearman's rho, Cohen's kappa (unweighted and quadratic), minimum detectable difference.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from statistics import NormalDist
from typing import Any

B_DEFAULT = 2000
SEED = 20261223
Nested = list[list[list[float]]]  # item → run → observations


def mean(xs: Sequence[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def percentile(xs: Sequence[float], q: float) -> float | None:
    """Linear interpolation between closest ranks (numpy's default), q in [0, 100]."""
    s = sorted(x for x in xs if x is not None)
    if not s:
        return None
    if len(s) == 1:
        return float(s[0])
    pos = (len(s) - 1) * q / 100
    lo = math.floor(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _flatten(groups: Nested) -> list[float]:
    return [x for runs in groups for obs in runs for x in obs if x is not None]


def nested_bootstrap(groups: Nested, stat: Callable[[list[float]], float | None] = mean, B: int = B_DEFAULT,
                     alpha: float = 0.05, seed: int = SEED) -> dict[str, Any]:
    groups = [[[x for x in obs if x is not None] for obs in runs] for runs in groups]
    groups = [[obs for obs in runs if obs] for runs in groups]
    groups = [runs for runs in groups if runs]
    flat = _flatten(groups)
    point = stat(flat) if flat else None
    out = {"value": point, "lo": None, "hi": None, "n_items": len(groups), "n_obs": len(flat)}
    if len(groups) < 2 or point is None:
        return out
    rng = random.Random(seed)
    vals = []
    for _ in range(B):
        sample: list[float] = []
        for _i in range(len(groups)):
            runs = groups[rng.randrange(len(groups))]
            for _r in range(len(runs)):
                sample.extend(runs[rng.randrange(len(runs))])
        v = stat(sample)
        if v is not None:
            vals.append(v)
    vals.sort()
    out["lo"] = percentile(vals, 100 * alpha / 2)
    out["hi"] = percentile(vals, 100 * (1 - alpha / 2))
    return out


def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float | None, float | None]:
    if n == 0:
        return None, None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def mcnemar(a: Sequence[bool], b: Sequence[bool]) -> dict[str, Any]:
    """Exact two-sided McNemar test on paired outcomes. b01 = A wrong & B right (B improved), b10 = A right & B wrong."""
    b01 = sum(1 for x, y in zip(a, b, strict=True) if not x and y)
    b10 = sum(1 for x, y in zip(a, b, strict=True) if x and not y)
    n = b01 + b10
    if n == 0:
        p = 1.0
    else:
        k = min(b01, b10)
        p = min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)
    return {"n_pairs": len(a), "improved": b01, "regressed": b10, "discordant": n, "p_value": p,
            "delta": (b01 - b10) / len(a) if a else None}


def paired_bootstrap(a: Sequence[float], b: Sequence[float], B: int = B_DEFAULT, alpha: float = 0.05,
                     seed: int = SEED) -> dict[str, Any]:
    """Difference of means (b − a) over paired items, CI and two-sided p from the bootstrap distribution."""
    pairs = [(x, y) for x, y in zip(a, b, strict=True) if x is not None and y is not None]
    if not pairs:
        return {"delta": None, "lo": None, "hi": None, "p_value": None, "n": 0}
    d = [y - x for x, y in pairs]
    point = sum(d) / len(d)
    rng = random.Random(seed)
    boots = []
    for _ in range(B):
        s = [d[rng.randrange(len(d))] for _ in d]
        boots.append(sum(s) / len(s))
    boots.sort()
    le = sum(1 for x in boots if x <= 0) / B
    ge = sum(1 for x in boots if x >= 0) / B
    p = min(1.0, 2 * min(le, ge)) if any(d) else 1.0
    return {"delta": point, "lo": percentile(boots, 100 * alpha / 2), "hi": percentile(boots, 100 * (1 - alpha / 2)),
            "p_value": p, "n": len(d), "sd_diff": _sd(d)}


def _sd(xs: Sequence[float]) -> float | None:
    if len(xs) < 2:
        return None
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def _ranks(xs: Sequence[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            r[order[k]] = avg
        i = j + 1
    return r


def pearson(x: Sequence[float], y: Sequence[float]) -> float | None:
    if len(x) < 3:
        return None
    mx, my = sum(x) / len(x), sum(y) / len(y)
    sx = math.sqrt(sum((a - mx) ** 2 for a in x))
    sy = math.sqrt(sum((b - my) ** 2 for b in y))
    if not sx or not sy:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True)) / (sx * sy)


def spearman(x: Sequence[float], y: Sequence[float]) -> float | None:
    return pearson(_ranks(x), _ranks(y))


def cohen_kappa(a: Sequence[Any], b: Sequence[Any], weights: str | None = None, categories: Sequence[Any] | None = None) -> float | None:
    """Cohen's kappa; weights=None (nominal) or 'quadratic' (ordinal categories in the given order)."""
    if not a or len(a) != len(b):
        return None
    cats = list(categories) if categories else sorted(set(a) | set(b))
    idx = {c: i for i, c in enumerate(cats)}
    k = len(cats)
    if k < 2:
        return None
    n = len(a)
    obs = [[0.0] * k for _ in range(k)]
    for x, y in zip(a, b, strict=True):
        obs[idx[x]][idx[y]] += 1
    ra = [sum(row) for row in obs]
    cb = [sum(obs[i][j] for i in range(k)) for j in range(k)]

    def w(i: int, j: int) -> float:
        if weights == "quadratic":
            return (i - j) ** 2 / (k - 1) ** 2
        return 0.0 if i == j else 1.0

    po = sum(w(i, j) * obs[i][j] for i in range(k) for j in range(k)) / n
    pe = sum(w(i, j) * ra[i] * cb[j] for i in range(k) for j in range(k)) / (n * n)
    if pe == 0:
        return None
    return 1 - po / pe


def z(p: float) -> float:
    return NormalDist().inv_cdf(p)


def mdd_paired(n: int, sd_diff: float, alpha: float = 0.05, power: float = 0.8) -> float | None:
    """Smallest true difference a paired test on n items detects with the given power: (z_{α/2} + z_β)·σ_d/√n."""
    if not n or sd_diff is None:
        return None
    return (z(1 - alpha / 2) + z(power)) * sd_diff / math.sqrt(n)


def mdd_mcnemar(n: int, discordant_rate: float, alpha: float = 0.05, power: float = 0.8) -> float | None:
    """Same for a difference of accuracies tested with McNemar, given the expected share of discordant items."""
    if not n or discordant_rate is None:
        return None
    return (z(1 - alpha / 2) + z(power)) * math.sqrt(discordant_rate / n)
