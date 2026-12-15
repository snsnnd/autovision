"""Adaptive and multi-fidelity search strategies for tuning.

Library-only layer above :mod:`vision_cli.search_space`.  It provides a small
common ``Suggester`` interface plus grid / random / coordinate (legacy parity),
TPE with optional log-space modelling, a pure-Python Gaussian-process Bayesian
optimiser (``gp``) and a lightweight evolution strategy, together with
early-stopping and successive-halving / Hyperband planning helpers.

``history`` is a list of rows.  Only rows with parameters and a finite numeric
``score`` whose ``status`` is a success status (``ok`` by default) contribute to
the models; malformed or failed rows are ignored, never raised.  Scores are
lower-is-better by default; pass ``lower_is_better=False`` for higher-is-better.

No numpy/scipy dependency.  Determinism is controlled by explicit ``seed``
arguments and all returned parameter values are canonical strings.
"""

from __future__ import annotations

import math
import random
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from .errors import UsageError
from .search_space import (
    DEFAULT_MAX_GRID,
    _conditions_ok_prepared,
    condition_holds,
    iter_values,
    normalize_space,
    param_names,
    sample_params,
    sample_value,
    validate_params,
    validate_space,
    value_to_string,
)

# Extra success statuses accepted from generic experiment runners.
DEFAULT_OK_STATUSES = frozenset(
    {"ok", "completed", "success", "valid", "done", "finished"}
)
_CATEGORICAL_LIMIT = 64
_DEFAULT_PROPOSAL_ATTEMPTS = 200


# ---------------------------------------------------------------------------
# History helpers
# ---------------------------------------------------------------------------


def _coerce_score(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _coerce_params(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    try:
        return {str(key): value_to_string(item) for key, item in value.items()}
    except Exception:  # noqa: BLE001 - a bad row must not abort the search
        return None


def _params_key(params: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted((str(key), value_to_string(value)) for key, value in params.items())
    )


def _normalize_history(
    history: Sequence[Mapping[str, Any]] | None,
    *,
    ok_statuses: frozenset[str] | set[str] | None = None,
    lower_is_better: bool = True,
) -> list[dict[str, Any]]:
    """Return usable history rows, silently dropping malformed/failed rows."""
    statuses = frozenset(ok_statuses or DEFAULT_OK_STATUSES)
    rows: list[dict[str, Any]] = []
    for row in history or []:
        if not isinstance(row, Mapping):
            continue
        params = _coerce_params(row.get("params"))
        if params is None:
            continue
        status = row.get("status")
        if status is not None:
            try:
                status_text = str(status).strip().lower()
            except Exception:  # noqa: BLE001 - treat unprintable status as failed
                continue
            if status_text not in statuses:
                continue
        score = _coerce_score(row.get("score"))
        if score is None:
            continue
        rows.append(
            {
                "params": params,
                "score": score,
                "status": status,
                "fidelity": row.get("fidelity"),
            }
        )
    return rows


def _direction_score(score: float, lower_is_better: bool) -> float:
    return score if lower_is_better else -score


def _better(left: float, right: float, lower_is_better: bool) -> bool:
    return left < right if lower_is_better else left > right


def _best_row(
    rows: Sequence[Mapping[str, Any]], lower_is_better: bool
) -> Mapping[str, Any] | None:
    if not rows:
        return None
    return min(
        rows,
        key=lambda row: _direction_score(float(row["score"]), lower_is_better),
    )


def _check_count(count: Any) -> int:
    if isinstance(count, bool) or not isinstance(count, int):
        raise UsageError("count 必须是整数")
    return count


# ---------------------------------------------------------------------------
# Base suggester
# ---------------------------------------------------------------------------


class Suggester:
    """Common interface: ``suggest(history, count) -> list[params dict]``."""

    name = "base"

    def __init__(
        self,
        space: Any,
        *,
        seed: int = 0,
        lower_is_better: bool = True,
        max_values: int = DEFAULT_MAX_GRID,
    ) -> None:
        self.space = space
        self.schema = normalize_space(space)
        self.report = validate_space(self.schema)
        self.seed = int(seed)
        self.lower_is_better = bool(lower_is_better)
        self.max_values = int(max_values)
        self._proposed: set[tuple[tuple[str, str], ...]] = set()

    # -- helpers ---------------------------------------------------------

    def _valid_history(
        self, history: Sequence[Mapping[str, Any]] | None
    ) -> list[dict[str, Any]]:
        return _normalize_history(
            history, lower_is_better=self.lower_is_better
        )

    def _seen_keys(
        self, valid: Sequence[Mapping[str, Any]]
    ) -> set[tuple[tuple[str, str], ...]]:
        seen = {_params_key(row["params"]) for row in valid}
        seen.update(self._proposed)
        return seen

    def _record(self, params: Mapping[str, Any]) -> None:
        self._proposed.add(_params_key(params))

    def _random_candidate(
        self,
        rng: random.Random,
        seen: set[tuple[tuple[str, str], ...]],
        *,
        attempts: int = _DEFAULT_PROPOSAL_ATTEMPTS,
    ) -> dict[str, str] | None:
        for _ in range(max(1, attempts)):
            candidate = sample_params(self.schema, rng)
            if not _conditions_ok_prepared(self.schema, candidate):
                continue
            key = _params_key(candidate)
            if key in seen:
                continue
            return candidate
        return None

    def suggest(
        self,
        history: Sequence[Mapping[str, Any]],
        count: int = 1,
    ) -> list[dict[str, str]]:  # pragma: no cover - interface only
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Legacy-compatible strategies
# ---------------------------------------------------------------------------


class GridSuggester(Suggester):
    """Deterministic grid in sorted-parameter / product order (legacy parity)."""

    name = "grid"

    def suggest(
        self,
        history: Sequence[Mapping[str, Any]],
        count: int = 1,
    ) -> list[dict[str, str]]:
        count = _check_count(count)
        if count <= 0:
            return []
        valid = self._valid_history(history)
        seen = self._seen_keys(valid)
        out: list[dict[str, str]] = []
        # Lazily consume the grid so huge spaces that are never reached do not
        # have to be materialised.
        for candidate in _iter_grid(self.schema):
            key = _params_key(candidate)
            if key in seen:
                continue
            seen.add(key)
            self._record(candidate)
            out.append(candidate)
            if len(out) >= count:
                break
        return out


class RandomSuggester(Suggester):
    """Seeded random search with unique candidates (legacy parity)."""

    name = "random"

    def __init__(self, space: Any, **kwargs: Any) -> None:
        super().__init__(space, **kwargs)
        self._rng = random.Random(self.seed)

    def suggest(
        self,
        history: Sequence[Mapping[str, Any]],
        count: int = 1,
    ) -> list[dict[str, str]]:
        count = _check_count(count)
        if count <= 0:
            return []
        valid = self._valid_history(history)
        seen = self._seen_keys(valid)
        out: list[dict[str, str]] = []
        attempts = 0
        # Same attempt budget as the legacy implementation: count * 50.
        max_attempts = count * 50
        while len(out) < count and attempts < max_attempts:
            attempts += 1
            candidate = sample_params(self.schema, self._rng)
            if not _conditions_ok_prepared(self.schema, candidate):
                continue
            key = _params_key(candidate)
            if key in seen:
                continue
            seen.add(key)
            self._record(candidate)
            out.append(candidate)
        return out


class CoordinateSuggester(Suggester):
    """Coordinate sweep.

    With an empty history it reproduces the legacy candidate stream exactly
    (start point, then two sweep rounds, including repeated trials).  Once a
    scored history exists it restarts from the best observed point and emits
    unique, condition-repaired one-axis neighbours.
    """

    name = "coordinate"

    def __init__(self, space: Any, **kwargs: Any) -> None:
        super().__init__(space, **kwargs)
        self._rng = random.Random(self.seed)
        self._has_conditions = bool(self.schema["conditions"]) or any(
            spec.get("when") for spec in self.schema["params"].values()
        )

    def suggest(
        self,
        history: Sequence[Mapping[str, Any]],
        count: int = 1,
    ) -> list[dict[str, str]]:
        count = _check_count(count)
        if count <= 0:
            return []
        valid = self._valid_history(history)
        # The legacy stream ignores conditional activation, so only use it for
        # an unconditioned space; otherwise start from a valid grid assignment.
        if not valid and not self._has_conditions:
            return self._legacy_stream(count)
        seen = self._seen_keys(valid)
        if valid:
            best = _best_row(valid, self.lower_is_better)
            assert best is not None
            current = self._repair(best["params"])
        else:
            try:
                current = next(iter_values(self.schema))
            except StopIteration:
                return []
            current = self._repair(current)
        return self._guided_from(current, seen, count)

    # -- legacy parity ---------------------------------------------------

    def _legacy_stream(self, count: int) -> list[dict[str, str]]:
        params = self.schema["params"]
        keys = sorted(params)
        values: dict[str, list[str]] = {}
        for key in keys:
            raw_values = params[key].get("values")
            if raw_values is None:
                raise UsageError(
                    f"参数 `{key}` 无法枚举（连续或值过多）",
                    code="GRID_UNBOUNDED",
                    details={"param": key},
                )
            values[key] = list(raw_values)
        current = {key: values[key][0] for key in keys}
        stream: list[dict[str, str]] = [dict(current)]
        for _round in range(2):
            for key in keys:
                for value in values[key]:
                    if value == current[key]:
                        continue
                    trial = dict(current)
                    trial[key] = value
                    stream.append(trial)
        out: list[dict[str, str]] = []
        for candidate in stream:
            if len(out) >= count:
                break
            # ``_proposed`` is only updated after the call so the intra-call
            # legacy stream (including its repeated second round) is preserved.
            if _params_key(candidate) in self._proposed:
                continue
            out.append(candidate)
        for candidate in out:
            self._record(candidate)
        return out

    # -- guided behaviour ------------------------------------------------

    def _guided_from(
        self,
        current: Mapping[str, Any],
        seen: set[tuple[tuple[str, str], ...]],
        count: int,
    ) -> list[dict[str, str]]:
        current = dict(current)
        keys = sorted(current)
        params = self.schema["params"]
        out: list[dict[str, str]] = []

        def add(candidate: dict[str, str]) -> None:
            candidate = self._repair(candidate)
            report = validate_params(
                self.schema,
                candidate,
                require_all=True,
                reject_inactive=True,
                raise_on_error=False,
            )
            if not report["ok"]:
                return
            candidate = report["params"]
            key = _params_key(candidate)
            if key in seen:
                return
            seen.add(key)
            self._record(candidate)
            out.append(candidate)

        add(dict(current))
        if len(out) >= count:
            return out
        for _round in range(2):
            for key in keys:
                raw_values = params[key].get("values")
                if raw_values is None:
                    continue
                for value in raw_values:
                    if value == current.get(key):
                        continue
                    trial = dict(current)
                    trial[key] = value
                    add(trial)
                    if len(out) >= count:
                        return out
        return out

    def _repair(self, params: Mapping[str, Any]) -> dict[str, str]:
        out: dict[str, str] = {}
        for name in param_names(self.schema):
            spec = self.schema["params"][name]
            when = spec.get("when")
            if when is not None and not condition_holds(when, out):
                continue
            if name in params:
                out[name] = value_to_string(params[name])
            else:
                out[name] = sample_value(spec, self._rng)
        return {name: out[name] for name in sorted(out)}


def _iter_grid(schema: Mapping[str, Any]):
    # Local lazy grid used by GridSuggester; identical order to expand_values.
    params = schema["params"]
    keys = param_names(schema)
    values: dict[str, list[str]] = {}
    for key in keys:
        raw_values = params[key].get("values")
        if raw_values is None:
            raise UsageError(
                f"参数 `{key}` 无法展开为网格（连续或值过多）",
                code="GRID_UNBOUNDED",
                details={"param": key},
            )
        values[key] = list(raw_values)
    assignment: dict[str, str] = {}

    def walk(index: int):
        if index == len(keys):
            if all(
                condition_holds(item.get("when"), assignment)
                for item in (schema.get("conditions") or [])
            ):
                yield {key: assignment[key] for key in sorted(assignment)}
            return
        key = keys[index]
        spec = params[key]
        when = spec.get("when")
        if when is not None and not condition_holds(when, assignment):
            yield from walk(index + 1)
            return
        for value in values[key]:
            assignment[key] = value
            yield from walk(index + 1)
            assignment.pop(key, None)

    yield from walk(0)


# ---------------------------------------------------------------------------
# Simple TPE (Parzen / kernel density, no numpy)
# ---------------------------------------------------------------------------


class _CategoricalModel:
    def __init__(
        self,
        vocab: Sequence[str],
        counts: Mapping[str, int],
        *,
        prior: float = 0.5,
    ) -> None:
        self.vocab = list(vocab)
        if not self.vocab:
            self.vocab = sorted(counts) or [""]
        self.counts = dict(counts)
        self.prior = float(prior)

    def _denominator(self) -> float:
        return sum(self.counts.values()) + self.prior * len(self.vocab)

    def probability(self, value: str) -> float:
        return (self.counts.get(value, 0) + self.prior) / self._denominator()

    def log_density(self, value: str) -> float:
        return math.log(max(self.probability(value), 1e-12))

    def sample(self, rng: random.Random) -> str:
        weights = [self.counts.get(value, 0) + self.prior for value in self.vocab]
        total = sum(weights)
        pick = rng.random() * total
        cumulative = 0.0
        for value, weight in zip(self.vocab, weights):
            cumulative += weight
            if pick <= cumulative:
                return value
        return self.vocab[-1]


def _quantile(sorted_values: Sequence[float], fraction: float) -> float:
    """Linear-interpolated quantile for a sorted sample (deterministic)."""
    count = len(sorted_values)
    if count == 0:
        return 0.0
    if count == 1:
        return float(sorted_values[0])
    position = (count - 1) * float(fraction)
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return float(sorted_values[lower])
    weight = position - lower
    return float(
        sorted_values[lower]
        + (sorted_values[upper] - sorted_values[lower]) * weight
    )


class _NumericModel:
    def __init__(
        self,
        samples: Sequence[float],
        low: float | None,
        high: float | None,
        *,
        transform: str | None = None,
    ) -> None:
        self.samples = [float(item) for item in samples]
        self.low = float(low) if low is not None else None
        self.high = float(high) if high is not None else None
        # ``transform`` records whether the samples live in log space; the
        # owner is responsible for forwarding/inverting values.
        self.transform = transform
        span = (
            self.high - self.low
            if self.low is not None and self.high is not None
            else 1.0
        )
        span = span if span > 0 else 1.0
        sigma = 0.0
        if len(self.samples) >= 2:
            mean = sum(self.samples) / len(self.samples)
            variance = sum((item - mean) ** 2 for item in self.samples) / (
                len(self.samples) - 1
            )
            sigma = math.sqrt(max(variance, 0.0))
        # Silverman-style bandwidth from a robust scale estimate.  The IQR
        # guard keeps a single outlier from inflating the kernel; when both
        # sigma and IQR collapse we fall back to a span-relative bandwidth so
        # the model never becomes a degenerate point mass.
        ordered = sorted(self.samples)
        iqr = (
            _quantile(ordered, 0.75) - _quantile(ordered, 0.25)
            if len(ordered) >= 2
            else 0.0
        )
        robust = sigma
        if iqr > 1e-12:
            robust = min(sigma, iqr / 1.34) if sigma > 1e-12 else iqr / 1.34
        if robust <= 1e-12:
            robust = span / 6.0 if span > 1e-12 else 0.0
        self.scale = robust
        bandwidth = 1.06 * robust * (max(1, len(self.samples)) ** -0.2)
        # Scott's rule is a close variant; use the larger of the two so sparse
        # groups still explore, but never exceed the support span.
        scott = robust * (max(1, len(self.samples)) ** (-1.0 / 5.0))
        bandwidth = max(bandwidth, scott)
        # Small groups (common right after startup) can collapse onto a tight
        # cluster and trap the search.  A span/(n+4) floor keeps enough
        # exploration without blurring well-populated groups.
        bandwidth = max(bandwidth, span / (len(self.samples) + 4.0))
        bandwidth = max(bandwidth, span * 1e-4, 1e-9)
        self.bandwidth = min(bandwidth, span) if span > 0 else bandwidth
        self.span = span

    def log_density(self, value: float) -> float:
        x = float(value)
        if not self.samples:
            return -math.log(self.span) if self.span > 0 else 0.0
        bandwidth = self.bandwidth
        terms = [-0.5 * ((x - sample) / bandwidth) ** 2 for sample in self.samples]
        top = max(terms)
        log_sum = top + math.log(sum(math.exp(item - top) for item in terms))
        log_sum -= math.log(len(self.samples))
        return log_sum - math.log(bandwidth * math.sqrt(2.0 * math.pi))

    def sample(self, rng: random.Random) -> float:
        if self.samples:
            value = rng.choice(self.samples) + rng.gauss(0.0, self.bandwidth)
        else:
            low = self.low if self.low is not None else 0.0
            high = self.high if self.high is not None else 1.0
            value = rng.uniform(low, high)
        if self.low is not None and value < self.low:
            value = self.low
        if self.high is not None and value > self.high:
            value = self.high
        return float(value)


def _is_categorical_spec(spec: Mapping[str, Any]) -> bool:
    if spec.get("type") in ("categorical", "bool"):
        return True
    values = spec.get("values")
    return values is not None and len(values) <= _CATEGORICAL_LIMIT


class TPESuggester(Suggester):
    """Simple Tree-structured Parzen Estimator.

    The observed rows are split into a good (best ``gamma`` quantile) and a bad
    group.  Categorical/bool/small-discrete parameters use smoothed group counts;
    continuous parameters use per-group Gaussian kernels.  Candidates are drawn
    from both groups and ranked by the good/bad density ratio.
    """

    name = "tpe"

    def __init__(
        self,
        space: Any,
        *,
        n_startup: int = 10,
        gamma: float = 0.25,
        n_candidates: int = 24,
        prior: float = 0.5,
        sample_good_prob: float = 0.5,
        log_scale: bool | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(space, **kwargs)
        if n_startup < 2:
            n_startup = 2
        if not 0.0 < gamma < 1.0:
            raise UsageError("gamma 必须在 (0, 1) 区间")
        if n_candidates < 1:
            raise UsageError("n_candidates 必须大于 0")
        if not 0.0 <= sample_good_prob <= 1.0:
            raise UsageError("sample_good_prob 必须在 [0, 1] 区间")
        if log_scale is not None and not isinstance(log_scale, bool):
            raise UsageError("log_scale 必须是布尔值或 None")
        self.n_startup = int(n_startup)
        self.gamma = float(gamma)
        self.n_candidates = int(n_candidates)
        self.prior = float(prior)
        self.sample_good_prob = float(sample_good_prob)
        self.log_scale = log_scale
        self._rng = random.Random(self.seed)
        self._order = param_names(self.schema)
        self._explorer = RandomSuggester(
            self.schema,
            seed=self.seed + 1,
            lower_is_better=self.lower_is_better,
            max_values=self.max_values,
        )

    # -- model construction ---------------------------------------------

    def _numeric_transform(self, spec: Mapping[str, Any]) -> str | None:
        """Return ``"log"`` when a positive numeric range should be modelled
        in log space.

        A constructor-level ``log_scale`` (True/False) forces the decision; a
        per-spec ``log_scale`` hint does the same.  Otherwise log space is used
        automatically for strictly positive ranges spanning at least 100x.
        Non-positive bounds always fall back to linear space.
        """
        if spec.get("type") not in ("int", "float"):
            return None
        low = spec.get("min")
        high = spec.get("max")
        if low is None or high is None:
            return None
        low_f = float(low)
        high_f = float(high)
        if low_f <= 0.0 or high_f <= 0.0:
            return None
        if self.log_scale is True:
            return "log"
        if self.log_scale is False:
            return None
        spec_pref = spec.get("log_scale")
        if spec_pref is True:
            return "log"
        if spec_pref is False:
            return None
        return "log" if high_f / low_f >= 100.0 else None

    def _build_models(
        self, valid: Sequence[Mapping[str, Any]]
    ) -> dict[str, tuple[Any, Any]]:
        ordered = sorted(
            valid,
            key=lambda row: _direction_score(
                float(row["score"]), self.lower_is_better
            ),
        )
        total = len(ordered)
        n_good = max(1, int(total * self.gamma))
        if n_good >= total:
            n_good = max(1, total - 1)
        good = ordered[:n_good]
        bad = ordered[n_good:]
        models: dict[str, tuple[Any, Any]] = {}
        for name, spec in self.schema["params"].items():
            good_values = [
                row["params"][name]
                for row in good
                if name in row["params"]
            ]
            bad_values = [
                row["params"][name]
                for row in bad
                if name in row["params"]
            ]
            if not good_values and not bad_values:
                continue
            if _is_categorical_spec(spec):
                vocab = list(spec.get("values") or [])
                for value in [*good_values, *bad_values]:
                    if value not in vocab:
                        vocab.append(value)
                good_model = _CategoricalModel(
                    vocab, Counter(good_values), prior=self.prior
                )
                bad_model = _CategoricalModel(
                    vocab, Counter(bad_values), prior=self.prior
                )
            else:
                low = spec.get("min")
                high = spec.get("max")
                transform = self._numeric_transform(spec)
                good_numbers = [
                    number
                    for value in good_values
                    if (number := _to_float(value)) is not None
                ]
                bad_numbers = [
                    number
                    for value in bad_values
                    if (number := _to_float(value)) is not None
                ]
                if transform == "log":
                    good_numbers = [math.log(item) for item in good_numbers if item > 0.0]
                    bad_numbers = [math.log(item) for item in bad_numbers if item > 0.0]
                    model_low = math.log(float(low)) if low is not None else None
                    model_high = math.log(float(high)) if high is not None else None
                else:
                    model_low = float(low) if low is not None else None
                    model_high = float(high) if high is not None else None
                good_model = _NumericModel(
                    good_numbers, model_low, model_high, transform=transform
                )
                bad_model = _NumericModel(
                    bad_numbers, model_low, model_high, transform=transform
                )
            models[name] = (good_model, bad_model)
        return models

    # -- candidate generation -------------------------------------------

    def _quantize(self, spec: Mapping[str, Any], raw: Any) -> str:
        if isinstance(raw, str):
            values = spec.get("values")
            if values is None or raw in values:
                return raw
            parsed = _to_float(raw)
            if parsed is None:
                return raw
            return self._quantize(spec, parsed)
        values = spec.get("values")
        number = float(raw)
        if values is not None:
            best: str | None = None
            best_distance = math.inf
            for value in values:
                candidate = _to_float(value)
                if candidate is None:
                    continue
                distance = abs(candidate - number)
                if distance < best_distance:
                    best_distance = distance
                    best = value
            return best if best is not None else value_to_string(number)
        low = spec.get("min")
        high = spec.get("max")
        if spec.get("type") == "int":
            step = int(spec.get("step") or 1)
            if low is not None:
                number = float(low) + round((number - float(low)) / step) * step
            number = float(round(number))
        else:
            step = spec.get("step")
            if step and low is not None:
                number = float(low) + round(
                    (number - float(low)) / float(step)
                ) * float(step)
        if low is not None and number < float(low):
            number = float(low)
        if high is not None and number > float(high):
            number = float(high)
        if spec.get("type") == "int":
            return str(int(round(number)))
        return value_to_string(float(number))

    def _sample_value_from_model(
        self,
        name: str,
        rng: random.Random,
        models: Mapping[str, tuple[Any, Any]],
    ) -> str:
        spec = self.schema["params"][name]
        pair = models.get(name)
        if pair is None:
            return sample_value(spec, rng)
        good_model, bad_model = pair
        choose_good = rng.random() < self.sample_good_prob
        model = good_model if choose_good else bad_model
        if model is None:
            model = bad_model if choose_good else good_model
        if model is None:
            return sample_value(spec, rng)
        raw_value = model.sample(rng)
        if getattr(model, "transform", None) == "log":
            raw_value = math.exp(float(raw_value))
        return self._quantize(spec, raw_value)

    def _sample_candidate(
        self,
        rng: random.Random,
        models: Mapping[str, tuple[Any, Any]],
    ) -> dict[str, str]:
        assignment: dict[str, str] = {}
        for name in self._order:
            spec = self.schema["params"][name]
            when = spec.get("when")
            if when is not None and not condition_holds(when, assignment):
                continue
            assignment[name] = self._sample_value_from_model(name, rng, models)
        return {name: assignment[name] for name in sorted(assignment)}

    def _log_ratio(
        self,
        candidate: Mapping[str, str],
        models: Mapping[str, tuple[Any, Any]],
    ) -> float:
        total = 0.0
        for name, value in candidate.items():
            pair = models.get(name)
            if pair is None:
                continue
            good_model, bad_model = pair
            if good_model is None or bad_model is None:
                continue
            if _is_categorical_spec(self.schema["params"][name]):
                total += good_model.log_density(value) - bad_model.log_density(
                    value
                )
            else:
                number = _to_float(value)
                if number is None:
                    continue
                if getattr(good_model, "transform", None) == "log":
                    if number <= 0.0:
                        continue
                    number = math.log(number)
                total += good_model.log_density(number) - bad_model.log_density(
                    number
                )
        return total

    def _propose(
        self,
        rng: random.Random,
        seen: set[tuple[tuple[str, str], ...]],
        tried: set[tuple[tuple[str, str], ...]],
        models: Mapping[str, tuple[Any, Any]],
    ) -> dict[str, str] | None:
        for _ in range(_DEFAULT_PROPOSAL_ATTEMPTS):
            candidate = self._sample_candidate(rng, models)
            if not _conditions_ok_prepared(self.schema, candidate):
                continue
            key = _params_key(candidate)
            if key in seen or key in tried:
                continue
            tried.add(key)
            return candidate
        return None

    # -- public ----------------------------------------------------------

    def suggest(
        self,
        history: Sequence[Mapping[str, Any]],
        count: int = 1,
    ) -> list[dict[str, str]]:
        count = _check_count(count)
        if count <= 0:
            return []
        valid = self._valid_history(history)
        if len(valid) < self.n_startup:
            out = self._explorer.suggest(history, count)
            for candidate in out:
                self._record(candidate)
            return out

        models = self._build_models(valid)
        seen = self._seen_keys(valid)
        out: list[dict[str, str]] = []
        for _ in range(count):
            tried: set[tuple[tuple[str, str], ...]] = set()
            best: dict[str, str] | None = None
            best_ratio = -math.inf
            for _ in range(self.n_candidates):
                candidate = self._propose(
                    self._rng, seen, tried, models
                )
                if candidate is None:
                    break
                ratio = self._log_ratio(candidate, models)
                if best is None or ratio > best_ratio:
                    best = candidate
                    best_ratio = ratio
            if best is None:
                best = self._random_candidate(self._rng, seen)
            if best is None:
                break
            key = _params_key(best)
            if key in seen:
                continue
            seen.add(key)
            self._record(best)
            out.append(best)
        return out


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# ---------------------------------------------------------------------------
# Gaussian-process Bayesian optimisation (pure stdlib)
# ---------------------------------------------------------------------------

_GP_DEFAULT_STARTUP = 6
_GP_DEFAULT_CANDIDATES = 160
_GP_DEFAULT_LOCAL = 64
_GP_DEFAULT_MAX_CARDINALITY = 8
_GP_DEFAULT_MAX_DIMS = 24


class GPSuggester(Suggester):
    """Small pure-Python Gaussian-process optimiser (strategy ``gp``).

    The space is encoded into a unit hypercube:

    * numeric parameters are min-max scaled (log-scaled when strictly positive
      and spanning >= 100x),
    * booleans become a single 0/1 coordinate,
    * low-cardinality categoricals use one-hot coordinates.

    A Matern 5/2 kernel with a small diagonal noise term is fitted with a
    Cholesky solve over the usable history, and candidates are drawn from a
    deterministic pool (uniform plus local perturbations) and ranked by UCB or
    expected improvement (minimisation).

    Because a *conditional* space or a high-cardinality space would require a
    different (tree-structured) model, this suggester transparently delegates
    to :class:`TPESuggester` in those cases and whenever there are fewer than
    ``n_startup`` usable observations.  Any numerical failure also falls back
    to TPE/random, so it never aborts a search.  ``enabled`` is False and
    ``fallback_reason`` explains the static fallback decision.
    """

    name = "gp"

    def __init__(
        self,
        space: Any,
        *,
        n_startup: int = _GP_DEFAULT_STARTUP,
        n_candidates: int = _GP_DEFAULT_CANDIDATES,
        n_local: int = _GP_DEFAULT_LOCAL,
        length_scale: float = 0.35,
        noise: float = 1e-4,
        beta: float = 2.0,
        acquisition: str = "ucb",
        max_categorical_cardinality: int = _GP_DEFAULT_MAX_CARDINALITY,
        max_dims: int = _GP_DEFAULT_MAX_DIMS,
        log_scale: bool | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(space, **kwargs)
        if isinstance(n_startup, bool) or not isinstance(n_startup, int) or n_startup < 1:
            raise UsageError("n_startup 必须是正整数")
        if isinstance(n_candidates, bool) or not isinstance(n_candidates, int) or n_candidates < 1:
            raise UsageError("n_candidates 必须是正整数")
        if isinstance(n_local, bool) or not isinstance(n_local, int) or n_local < 0:
            raise UsageError("n_local 必须是非负整数")
        try:
            length = float(length_scale)
            noise_value = float(noise)
            beta_value = float(beta)
        except (TypeError, ValueError) as exc:
            raise UsageError("length_scale/noise/beta 必须是数字") from exc
        if not math.isfinite(length) or length <= 0:
            raise UsageError("length_scale 必须是有限正数")
        if not math.isfinite(noise_value) or noise_value < 0:
            raise UsageError("noise 必须是非负有限数字")
        if not math.isfinite(beta_value) or beta_value < 0:
            raise UsageError("beta 必须是非负有限数字")
        key = str(acquisition or "").strip().lower()
        if key not in ("ucb", "ei"):
            raise UsageError("acquisition 必须是 ucb 或 ei")
        if log_scale is not None and not isinstance(log_scale, bool):
            raise UsageError("log_scale 必须是布尔值或 None")
        self.n_startup = int(n_startup)
        self.n_candidates = int(n_candidates)
        self.n_local = int(n_local)
        self.length_scale = length
        self.noise = noise_value
        self.beta = beta_value
        self.acquisition = key
        self.max_categorical_cardinality = int(max_categorical_cardinality)
        self.max_dims = int(max_dims)
        self.log_scale = log_scale
        self._rng = random.Random(self.seed)
        self._fallback_engine: TPESuggester | None = None
        self._encoding: list[tuple[str, str, Any]] = []
        self._dim = 0
        self.fallback_reason = self._build_encoding()
        self.last_fallback_reason: str | None = self.fallback_reason

    # -- space encoding --------------------------------------------------

    @property
    def enabled(self) -> bool:
        """True when the native GP model (not the fallback) can be used."""
        return self.fallback_reason is None

    def _numeric_info(self, spec: Mapping[str, Any]) -> dict[str, Any] | None:
        low = _to_float(spec.get("min"))
        high = _to_float(spec.get("max"))
        values = spec.get("values")
        if low is None or high is None:
            if not values:
                return None
            numbers = [_to_float(item) for item in values]
            numbers = [item for item in numbers if item is not None]
            if not numbers:
                return None
            low = min(numbers)
            high = max(numbers)
        if low > high:
            return None
        log_mode = False
        if low > 0.0 and high > 0.0 and high > low:
            if self.log_scale is True:
                log_mode = True
            elif self.log_scale is False:
                log_mode = False
            elif spec.get("log_scale") is True:
                log_mode = True
            elif spec.get("log_scale") is False:
                log_mode = False
            else:
                log_mode = high / low >= 100.0
        return {
            "low": float(low),
            "high": float(high),
            "log": log_mode,
            "int": spec.get("type") == "int",
            "step": spec.get("step"),
            "values": list(values) if values is not None else None,
        }

    def _build_encoding(self) -> str | None:
        if self.schema.get("conditions") or any(
            spec.get("when") for spec in self.schema["params"].values()
        ):
            return "conditional"
        self._encoding = []
        self._dim = 0
        for name in param_names(self.schema):
            spec = self.schema["params"][name]
            kind = spec.get("type")
            if kind == "bool":
                self._encoding.append(("bool", name, None))
                self._dim += 1
            elif kind == "categorical":
                values = list(spec.get("values") or [])
                if not values:
                    return "unsupported"
                if len(values) > self.max_categorical_cardinality:
                    return "high_cardinality"
                self._encoding.append(("categorical", name, values))
                self._dim += len(values)
            elif kind in ("int", "float"):
                info = self._numeric_info(spec)
                if info is None:
                    return "unsupported"
                self._encoding.append(("numeric", name, info))
                self._dim += 1
            else:
                return "unsupported"
            if self._dim > self.max_dims:
                return "too_many_dimensions"
        return None

    @staticmethod
    def _parse_bool_text(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        text = value_to_string(value).strip().casefold()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
        return None

    def _normalize_number(self, number: float, info: Mapping[str, Any]) -> float:
        low = float(info["low"])
        high = float(info["high"])
        if high <= low:
            return 0.0
        if info["log"]:
            span = math.log(high) - math.log(low)
            if span <= 0:
                return 0.0
            return (math.log(max(number, low)) - math.log(low)) / span
        return (number - low) / (high - low)

    def _denormalize_number(self, value: float, info: Mapping[str, Any]) -> float:
        unit = min(1.0, max(0.0, float(value)))
        low = float(info["low"])
        high = float(info["high"])
        if info["log"]:
            span = math.log(high) - math.log(low)
            return math.exp(math.log(low) + unit * span)
        return low + unit * (high - low)

    def _quantize_numeric(self, number: float, info: Mapping[str, Any]) -> str:
        low = float(info["low"])
        high = float(info["high"])
        number = min(high, max(low, float(number)))
        values = info.get("values")
        if values:
            best: str | None = None
            best_distance = math.inf
            for text in values:
                candidate = _to_float(text)
                if candidate is None:
                    continue
                distance = abs(candidate - number)
                if distance < best_distance - 1e-15 or (
                    abs(distance - best_distance) <= 1e-15
                    and best is not None
                    and text < best
                ):
                    best_distance = distance
                    best = text
            if best is not None:
                return best
        if info["int"]:
            step = int(info["step"] or 1)
            if step < 1:
                step = 1
            number = low + round((number - low) / step) * step
            number = float(round(min(high, max(low, number))))
            return str(int(number))
        step = info.get("step")
        if step:
            step_value = float(step)
            if step_value > 0:
                number = low + round((number - low) / step_value) * step_value
        return value_to_string(float(min(high, max(low, number))))

    def _encode_params(
        self, params: Mapping[str, Any]
    ) -> list[float] | None:
        vector: list[float] = []
        for kind, name, info in self._encoding:
            if name not in params:
                return None
            raw = params[name]
            if kind == "numeric":
                number = _to_float(raw)
                if number is None:
                    return None
                low = float(info["low"])
                high = float(info["high"])
                if number < low - 1e-9 or number > high + 1e-9:
                    return None
                vector.append(self._normalize_number(number, info))
            elif kind == "bool":
                parsed = self._parse_bool_text(raw)
                if parsed is None:
                    return None
                vector.append(1.0 if parsed else 0.0)
            else:  # categorical one-hot
                text = value_to_string(raw)
                try:
                    index = info.index(text)
                except ValueError:
                    return None
                vector.extend(
                    1.0 if position == index else 0.0
                    for position in range(len(info))
                )
        return vector

    def _decode_vector(self, vector: Sequence[float]) -> dict[str, str]:
        out: dict[str, str] = {}
        cursor = 0
        for kind, name, info in self._encoding:
            if kind == "numeric":
                out[name] = self._quantize_numeric(
                    self._denormalize_number(vector[cursor], info), info
                )
                cursor += 1
            elif kind == "bool":
                out[name] = "true" if float(vector[cursor]) >= 0.5 else "false"
                cursor += 1
            else:
                width = len(info)
                chunk = [float(item) for item in vector[cursor : cursor + width]]
                cursor += width
                if not chunk:
                    out[name] = info[0]
                    continue
                best_index = max(
                    range(width), key=lambda position: (chunk[position], -position)
                )
                out[name] = info[best_index]
        return {name: out[name] for name in sorted(out)}

    # -- GP math ---------------------------------------------------------

    def _kernel(self, left: Sequence[float], right: Sequence[float]) -> float:
        dim = max(1, len(left))
        squared = sum(
            (float(a) - float(b)) ** 2 for a, b in zip(left, right)
        ) / dim
        radius = math.sqrt(max(squared, 0.0)) / self.length_scale
        root_five = math.sqrt(5.0) * radius
        return (
            1.0 + root_five + (5.0 / 3.0) * radius * radius
        ) * math.exp(-root_five)

    @staticmethod
    def _cholesky(matrix: list[list[float]]) -> list[list[float]]:
        count = len(matrix)
        lower = [[0.0] * count for _ in range(count)]
        for row in range(count):
            for column in range(row + 1):
                total = matrix[row][column] - sum(
                    lower[row][index] * lower[column][index]
                    for index in range(column)
                )
                if row == column:
                    lower[row][column] = math.sqrt(max(total, 1e-12))
                else:
                    lower[row][column] = total / lower[column][column]
        return lower

    @staticmethod
    def _solve(lower: list[list[float]], values: Sequence[float]) -> list[float]:
        count = len(values)
        temp = [0.0] * count
        for row in range(count):
            temp[row] = (
                values[row]
                - sum(lower[row][column] * temp[column] for column in range(row))
            ) / lower[row][row]
        out = [0.0] * count
        for row in range(count - 1, -1, -1):
            out[row] = (
                temp[row]
                - sum(
                    lower[column][row] * out[column]
                    for column in range(row + 1, count)
                )
            ) / lower[row][row]
        return out

    def _predict(
        self,
        point: Sequence[float],
        features: Sequence[Sequence[float]],
        lower: list[list[float]],
        alpha: Sequence[float],
    ) -> tuple[float, float]:
        kernel_row = [self._kernel(point, row) for row in features]
        mean = sum(
            value * weight for value, weight in zip(kernel_row, alpha)
        )
        solved = self._solve(lower, kernel_row)
        variance = 1.0 - sum(item * item for item in solved)
        if not (math.isfinite(mean) and math.isfinite(variance)):
            raise ArithmeticError("non-finite GP prediction")
        return mean, max(variance, 1e-12)

    def _acquisition(self, mean: float, std: float, best: float) -> float:
        # Returned value is maximised; lower scores are better, so UCB uses the
        # lower confidence bound of the (standardised) score.
        if self.acquisition == "ucb":
            return -(mean - self.beta * std)
        improvement = best - mean
        if std <= 1e-12:
            return max(improvement, 0.0)
        z_value = improvement / std
        cdf = 0.5 * (1.0 + math.erf(z_value / math.sqrt(2.0)))
        pdf = math.exp(-0.5 * z_value * z_value) / math.sqrt(2.0 * math.pi)
        return improvement * cdf + std * pdf

    # -- fallback --------------------------------------------------------

    def _fallback_suggest(
        self,
        history: Sequence[Mapping[str, Any]],
        count: int,
    ) -> list[dict[str, str]]:
        try:
            if self._fallback_engine is None:
                self._fallback_engine = TPESuggester(
                    self.schema,
                    seed=self.seed + 104729,
                    lower_is_better=self.lower_is_better,
                    max_values=self.max_values,
                )
            out = self._fallback_engine.suggest(history, count)
        except Exception:  # noqa: BLE001 - fallback must never abort a search
            out = []
        seen = self._seen_keys(self._valid_history(history))
        while len(out) < count:
            candidate = self._random_candidate(self._rng, seen)
            if candidate is None:
                break
            seen.add(_params_key(candidate))
            out.append(candidate)
        for candidate in out:
            self._record(candidate)
        return out

    # -- public ----------------------------------------------------------

    def suggest(
        self,
        history: Sequence[Mapping[str, Any]],
        count: int = 1,
    ) -> list[dict[str, str]]:
        count = _check_count(count)
        if count <= 0:
            return []
        valid = self._valid_history(history)
        if not self.enabled or len(valid) < self.n_startup:
            self.last_fallback_reason = (
                self.fallback_reason
                if self.fallback_reason is not None
                else "startup"
            )
            return self._fallback_suggest(history, count)
        try:
            return self._gp_suggest(valid, count)
        except Exception:  # noqa: BLE001 - numerical failure must not crash
            self.last_fallback_reason = "numerical"
            return self._fallback_suggest(history, count)

    def _gp_suggest(
        self,
        valid: Sequence[Mapping[str, Any]],
        count: int,
    ) -> list[dict[str, str]]:
        features: list[list[float]] = []
        scores: list[float] = []
        for row in valid:
            encoded = self._encode_params(row["params"])
            if encoded is None:
                continue
            features.append(encoded)
            scores.append(
                _direction_score(float(row["score"]), self.lower_is_better)
            )
        if len(features) < self.n_startup:
            self.last_fallback_reason = "startup"
            return self._fallback_suggest(valid, count)

        total = len(scores)
        mean = sum(scores) / total
        variance = sum((score - mean) ** 2 for score in scores) / (total - 1)
        std = math.sqrt(max(variance, 0.0))
        if std <= 1e-12:
            std = 1.0
        standardized = [(score - mean) / std for score in scores]

        size = len(features)
        matrix = [[0.0] * size for _ in range(size)]
        for row in range(size):
            for column in range(row + 1):
                value = self._kernel(features[row], features[column])
                if row == column:
                    value += self.noise + 1e-8
                matrix[row][column] = value
                matrix[column][row] = value
        lower = self._cholesky(matrix)
        alpha = self._solve(lower, standardized)
        best_standardized = min(standardized)
        best_index = standardized.index(best_standardized)

        pool = self._candidate_pool(features, best_index)
        seen = self._seen_keys(valid)
        tried: set[tuple[tuple[str, str], ...]] = set()
        ranked: list[tuple[float, dict[str, str]]] = []
        for vector in pool:
            candidate = self._decode_vector(vector)
            key = _params_key(candidate)
            if key in seen or key in tried:
                continue
            tried.add(key)
            encoded = self._encode_params(candidate)
            if encoded is None:
                continue
            point_mean, point_std = self._predict(encoded, features, lower, alpha)
            ranked.append(
                (
                    self._acquisition(point_mean, point_std, best_standardized),
                    candidate,
                )
            )
        ranked.sort(key=lambda item: item[0], reverse=True)

        out: list[dict[str, str]] = []
        for _score, candidate in ranked:
            if len(out) >= count:
                break
            key = _params_key(candidate)
            if key in seen:
                continue
            seen.add(key)
            self._record(candidate)
            out.append(candidate)
        while len(out) < count:
            candidate = self._random_candidate(self._rng, seen)
            if candidate is None:
                break
            seen.add(_params_key(candidate))
            self._record(candidate)
            out.append(candidate)
        if not out:
            self.last_fallback_reason = "exhausted"
        else:
            self.last_fallback_reason = None
        return out

    def _candidate_pool(
        self,
        features: Sequence[Sequence[float]],
        best_index: int,
    ) -> list[list[float]]:
        pool: list[list[float]] = []
        for _ in range(self.n_candidates):
            pool.append([self._rng.random() for _ in range(self._dim)])
        for step in range(self.n_local):
            if not features:
                break
            if step % 3 != 2:
                base = features[best_index]
            else:
                base = features[self._rng.randrange(len(features))]
            spread = 0.12 if step % 2 == 0 else 0.28
            pool.append(
                [
                    min(1.0, max(0.0, float(value) + self._rng.gauss(0.0, spread)))
                    for value in base
                ]
            )
        return pool


# ---------------------------------------------------------------------------
# Evolution strategy
# ---------------------------------------------------------------------------


class EvolutionSuggester(Suggester):
    """Tournament/elite selection with crossover and mutation."""

    name = "evolution"

    def __init__(
        self,
        space: Any,
        *,
        population_size: int = 8,
        elite_fraction: float = 0.25,
        tournament_size: int = 3,
        mutation_rate: float = 0.2,
        crossover_rate: float = 0.5,
        **kwargs: Any,
    ) -> None:
        super().__init__(space, **kwargs)
        if population_size < 2:
            raise UsageError("population_size 必须 >= 2")
        if not 0.0 < elite_fraction <= 1.0:
            raise UsageError("elite_fraction 必须在 (0, 1] 区间")
        if tournament_size < 2:
            raise UsageError("tournament_size 必须 >= 2")
        if not 0.0 <= mutation_rate <= 1.0:
            raise UsageError("mutation_rate 必须在 [0, 1] 区间")
        if not 0.0 <= crossover_rate <= 1.0:
            raise UsageError("crossover_rate 必须在 [0, 1] 区间")
        self.population_size = int(population_size)
        self.elite_fraction = float(elite_fraction)
        self.tournament_size = int(tournament_size)
        self.mutation_rate = float(mutation_rate)
        self.crossover_rate = float(crossover_rate)
        self._rng = random.Random(self.seed)
        self._order = param_names(self.schema)

    # -- selection / variation ------------------------------------------

    def _tournament(
        self, population: Sequence[Mapping[str, Any]]
    ) -> Mapping[str, Any]:
        size = min(self.tournament_size, len(population))
        picked = [population[self._rng.randrange(len(population))] for _ in range(size)]
        return min(
            picked,
            key=lambda row: _direction_score(
                float(row["score"]), self.lower_is_better
            ),
        )

    def _repair(self, params: Mapping[str, Any]) -> dict[str, str]:
        out: dict[str, str] = {}
        for name in self._order:
            spec = self.schema["params"][name]
            when = spec.get("when")
            if when is not None and not condition_holds(when, out):
                continue
            if name in params:
                out[name] = value_to_string(params[name])
            else:
                out[name] = sample_value(spec, self._rng)
        return {name: out[name] for name in sorted(out)}

    def _mutate(self, child: dict[str, str]) -> dict[str, str]:
        for name in list(child):
            if self._rng.random() >= self.mutation_rate:
                continue
            spec = self.schema["params"][name]
            current = child[name]
            for _ in range(8):
                candidate = sample_value(spec, self._rng)
                if candidate != current:
                    child[name] = candidate
                    break
        return self._repair(child)

    def _make_child(
        self,
        population: Sequence[Mapping[str, Any]],
        elites: Sequence[Mapping[str, Any]],
    ) -> dict[str, str]:
        if elites and self._rng.random() < 0.5:
            first = elites[self._rng.randrange(len(elites))]
        else:
            first = self._tournament(population)
        raw = dict(first["params"])
        if (
            self._rng.random() < self.crossover_rate
            and len(population) >= 2
        ):
            second = self._tournament(population)
            for name in sorted(set(raw) | set(second["params"])):
                options = []
                if name in raw:
                    options.append(raw[name])
                if name in second["params"]:
                    options.append(second["params"][name])
                if options:
                    raw[name] = options[self._rng.randrange(len(options))]
        child = self._repair(raw)
        return self._mutate(child)

    # -- public ----------------------------------------------------------

    def suggest(
        self,
        history: Sequence[Mapping[str, Any]],
        count: int = 1,
    ) -> list[dict[str, str]]:
        count = _check_count(count)
        if count <= 0:
            return []
        valid = self._valid_history(history)
        seen = self._seen_keys(valid)
        out: list[dict[str, str]] = []
        if not valid:
            while len(out) < count:
                candidate = self._random_candidate(self._rng, seen)
                if candidate is None:
                    break
                seen.add(_params_key(candidate))
                self._record(candidate)
                out.append(candidate)
            return out

        population = sorted(
            valid,
            key=lambda row: _direction_score(
                float(row["score"]), self.lower_is_better
            ),
        )[: self.population_size]
        elite_count = max(1, int(math.ceil(len(population) * self.elite_fraction)))
        elites = population[:elite_count]

        while len(out) < count:
            child: dict[str, str] | None = None
            for _ in range(_DEFAULT_PROPOSAL_ATTEMPTS):
                candidate = self._make_child(population, elites)
                key = _params_key(candidate)
                if key in seen:
                    continue
                report = validate_params(
                    self.schema,
                    candidate,
                    require_all=True,
                    reject_inactive=True,
                    raise_on_error=False,
                )
                if not report["ok"]:
                    continue
                child = report["params"]
                break
            if child is None:
                child = self._random_candidate(self._rng, seen)
            if child is None:
                break
            key = _params_key(child)
            seen.add(key)
            self._record(child)
            out.append(child)
        return out


# ---------------------------------------------------------------------------
# Early stopping
# ---------------------------------------------------------------------------


def should_early_stop(
    history: Sequence[Mapping[str, Any]],
    *,
    patience: int = 0,
    min_delta: float = 0.0,
    lower_is_better: bool = True,
) -> dict[str, Any]:
    """Decide whether a sequential search should stop.

    ``no_improvement`` counts consecutive usable evaluations that did not beat
    the best score by more than ``min_delta``.  ``patience=0`` disables stopping.
    Failed/invalid rows are counted but never treated as improvements.
    """
    if isinstance(patience, bool) or not isinstance(patience, int) or patience < 0:
        raise UsageError("patience 必须是非负整数")
    try:
        delta = float(min_delta)
    except (TypeError, ValueError) as exc:
        raise UsageError("min_delta 必须是数字") from exc
    if not math.isfinite(delta) or delta < 0:
        raise UsageError("min_delta 必须是非负有限数字")

    best: float | None = None
    no_improvement = 0
    valid_count = 0
    invalid_count = 0
    best_row: Mapping[str, Any] | None = None
    best_index: int | None = None
    for index, row in enumerate(history or []):
        if not isinstance(row, Mapping):
            invalid_count += 1
            continue
        score = _coerce_score(row.get("score"))
        status = row.get("status")
        try:
            status_ok = status is None or (
                str(status).strip().lower() in DEFAULT_OK_STATUSES
            )
        except Exception:  # noqa: BLE001 - unprintable status is not a success
            status_ok = False
        if score is None or not status_ok:
            invalid_count += 1
            continue
        valid_count += 1
        if best is None:
            best = score
            best_row = row
            best_index = index
            continue
        improved = (
            score < best - delta if lower_is_better else score > best + delta
        )
        if improved:
            best = score
            best_row = row
            best_index = index
            no_improvement = 0
        else:
            no_improvement += 1

    if valid_count == 0:
        stop = False
        reason = "no_valid_evaluations"
    elif patience <= 0:
        stop = False
        reason = "patience_disabled"
    elif no_improvement >= patience:
        stop = True
        reason = "patience_exhausted"
    else:
        stop = False
        reason = "patience_pending"

    best_params = None
    if best_row is not None:
        candidate_params = _coerce_params(best_row.get("params"))
        if candidate_params is not None:
            best_params = candidate_params
    return {
        "stop": stop,
        "reason": reason,
        "best_score": best,
        "best_params": best_params,
        "best_index": best_index,
        "no_improvement": no_improvement,
        "evaluations": valid_count + invalid_count,
        "valid_evaluations": valid_count,
        "invalid_evaluations": invalid_count,
        "patience": patience,
        "min_delta": delta,
        "lower_is_better": bool(lower_is_better),
    }


# ---------------------------------------------------------------------------
# Multi-fidelity plans
# ---------------------------------------------------------------------------


def successive_halving_plan(
    initial_candidates: int | Sequence[Any],
    *,
    rounds: int = 3,
    reduction_factor: float = 2.0,
    fidelity_levels: Sequence[float] | None = None,
) -> list[dict[str, Any]]:
    """Plan successive halving rounds (budget, keep count and fidelity).

    Without ``fidelity_levels`` the fidelity grows geometrically so the last
    round has fraction ``1.0`` (e.g. rounds=3, factor=2 -> 1/4, 1/2, 1).
    Provided levels are treated as image counts or fractions; the plan reports
    both the raw ``fidelity`` and its ``fidelity_fraction`` normalised by the
    largest level.
    """
    if isinstance(initial_candidates, bool):
        raise UsageError("initial_candidates 必须是正整数或候选列表")
    if isinstance(initial_candidates, Sequence) and not isinstance(
        initial_candidates, (str, bytes)
    ):
        initial = len(initial_candidates)
    else:
        if not isinstance(initial_candidates, int):
            raise UsageError("initial_candidates 必须是正整数或候选列表")
        initial = int(initial_candidates)
    if initial < 1:
        raise UsageError("initial_candidates 必须 >= 1")
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        raise UsageError("rounds 必须是正整数")
    try:
        factor = float(reduction_factor)
    except (TypeError, ValueError) as exc:
        raise UsageError("reduction_factor 必须是数字") from exc
    if not math.isfinite(factor) or factor <= 1.0:
        raise UsageError("reduction_factor 必须大于 1")

    if fidelity_levels is None:
        levels = [
            1.0 / (factor ** (rounds - 1 - index)) for index in range(rounds)
        ]
    else:
        levels = [float(item) for item in fidelity_levels]
        if len(levels) < rounds:
            raise UsageError(
                f"fidelity_levels 至少需要 {rounds} 个值",
                details={"rounds": rounds, "provided": len(levels)},
            )
        levels = levels[:rounds]
        if any(not math.isfinite(item) or item <= 0 for item in levels):
            raise UsageError("fidelity_levels 必须为有限正数")
        if any(
            levels[index + 1] < levels[index] for index in range(len(levels) - 1)
        ):
            raise UsageError("fidelity_levels 必须单调不减")

    maximum = max(levels)
    plan: list[dict[str, Any]] = []
    previous_budget: int | None = None
    for index in range(rounds):
        budget = max(1, int(math.ceil(initial / (factor ** index))))
        if previous_budget is not None:
            budget = min(budget, previous_budget)
        fidelity = float(levels[index])
        if index + 1 < rounds:
            keep = max(1, int(math.ceil(budget / factor)))
        else:
            keep = 1
        plan.append(
            {
                "round": index + 1,
                "candidates": budget,
                "keep": keep,
                "fidelity": fidelity,
                "fidelity_fraction": fidelity / maximum,
            }
        )
        previous_budget = budget
    return plan


def hyperband_plan(
    *,
    max_resources: float = 81.0,
    eta: float = 3.0,
    min_resource: float = 1.0,
) -> dict[str, Any]:
    """Build a deterministic Hyperband bracket plan.

    Successive halving (:func:`successive_halving_plan`) is the primary
    multi-fidelity helper; Hyperband is provided as an optional orchestration
    that runs several successive-halving brackets with different start budgets.
    """
    try:
        resources = float(max_resources)
        factor = float(eta)
        minimum = float(min_resource)
    except (TypeError, ValueError) as exc:
        raise UsageError("max_resources/eta/min_resource 必须是数字") from exc
    if not all(math.isfinite(item) for item in (resources, factor, minimum)):
        raise UsageError("max_resources/eta/min_resource 必须是有限数字")
    if resources <= 0 or minimum <= 0:
        raise UsageError("max_resources 和 min_resource 必须大于 0")
    if minimum > resources:
        raise UsageError("min_resource 不能大于 max_resources")
    if factor <= 1.0:
        raise UsageError("eta 必须大于 1")

    s_max = int(math.floor(math.log(resources / minimum, factor)))
    brackets: list[dict[str, Any]] = []
    for bracket in range(s_max, -1, -1):
        initial = max(
            1.0,
            math.ceil((s_max + 1) / (bracket + 1) * (factor ** bracket)),
        )
        start_fidelity = resources / (factor ** bracket)
        rounds: list[dict[str, Any]] = []
        for index in range(bracket + 1):
            budget = max(1, int(math.ceil(initial / (factor ** index))))
            fidelity = min(
                resources, start_fidelity * (factor ** index)
            )
            keep = (
                max(1, int(math.ceil(budget / factor)))
                if index < bracket
                else 1
            )
            rounds.append(
                {
                    "round": index + 1,
                    "candidates": budget,
                    "keep": keep,
                    "fidelity": fidelity,
                    "fidelity_fraction": fidelity / resources,
                }
            )
        brackets.append(
            {
                "bracket": bracket,
                "initial_candidates": int(initial),
                "start_fidelity": start_fidelity,
                "rounds": rounds,
            }
        )
    return {
        "kind": "hyperband",
        "eta": factor,
        "max_resources": resources,
        "min_resource": minimum,
        "s_max": s_max,
        "brackets": brackets,
    }


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

STRATEGIES: dict[str, type[Suggester]] = {
    "grid": GridSuggester,
    "random": RandomSuggester,
    "coordinate": CoordinateSuggester,
    "tpe": TPESuggester,
    "gp": GPSuggester,
    "evolution": EvolutionSuggester,
}


def create_suggester(
    space: Any, strategy: str = "grid", **kwargs: Any
) -> Suggester:
    """Create a suggester by name; accepts legacy spaces and schemas."""
    key = str(strategy or "").strip().lower()
    if key not in STRATEGIES:
        raise UsageError(
            f"未知搜索策略: {strategy}（可选 {', '.join(sorted(STRATEGIES))}）"
        )
    return STRATEGIES[key](space, **kwargs)


__all__ = [
    "DEFAULT_OK_STATUSES",
    "STRATEGIES",
    "CoordinateSuggester",
    "EvolutionSuggester",
    "GPSuggester",
    "GridSuggester",
    "RandomSuggester",
    "Suggester",
    "TPESuggester",
    "create_suggester",
    "should_early_stop",
    "successive_halving_plan",
    "hyperband_plan",
]
