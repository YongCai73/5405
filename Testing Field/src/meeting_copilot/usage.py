"""Privacy-preserving aggregates for locally observed model requests."""

import math
import statistics


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def _percentile(values, fraction):
    if not values:
        return None
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)]


def _model_label(row):
    provider = row.get('provider')
    model = row.get('model')
    if isinstance(provider, str) and provider and isinstance(model, str) and model:
        return provider + ' / ' + model
    return 'Unknown configuration'


def _summary(rows):
    requests = len(rows)
    failures = sum(bool(row.get('error')) for row in rows)
    succeeded = requests - failures
    latencies = [_number(row.get('latency_ms')) for row in rows if not row.get('error')]
    latencies = [value for value in latencies if value is not None]
    inputs = [_number(row.get('input_tokens')) for row in rows]
    outputs = [_number(row.get('output_tokens')) for row in rows]
    costs = [_number(row.get('estimated_cost_usd')) for row in rows]
    inputs = [int(value) for value in inputs if value is not None]
    outputs = [int(value) for value in outputs if value is not None]
    costs = [value for value in costs if value is not None]
    return {
        'requests': requests,
        'succeeded': succeeded,
        'failed': failures,
        'successRate': None if not requests else round(succeeded * 100 / requests, 1),
        'inputTokens': sum(inputs) if inputs else None,
        'outputTokens': sum(outputs) if outputs else None,
        'tokenMeasurements': sum(
            _number(row.get('input_tokens')) is not None or _number(row.get('output_tokens')) is not None
            for row in rows
        ),
        'estimatedCostUsd': round(sum(costs), 8) if costs else None,
        'costMeasurements': len(costs),
        'p50LatencyMs': round(statistics.median(latencies), 1) if latencies else None,
        'p95LatencyMs': round(_percentile(latencies, .95), 1) if latencies else None,
    }


def usage_report(trace):
    """Return aggregate-only statistics for raw model calls observed after this feature.

    Trace rows deliberately have no question text, answer text, transcript content,
    credentials, endpoint path, or raw provider response.  Older traces have no
    `model_request` event and are intentionally not estimated from answer records.
    """
    rows = [row for row in trace.rows() if row.get('event') == 'model_request']
    groups = {}
    for row in rows:
        groups.setdefault(_model_label(row), []).append(row)
    return {
        'scope': 'This computer only. New model calls are recorded as aggregate-safe metadata.',
        'requests': _summary(rows),
        'byModel': [
            {'configuration': name, **_summary(group)}
            for name, group in sorted(groups.items())
        ],
        'limits': (
            'Token totals only include provider responses that returned usage. Estimated cost appears only when '
            'both per-million token rates are configured locally. Latency is one provider call, not end-to-end meeting time.'
        ),
    }
