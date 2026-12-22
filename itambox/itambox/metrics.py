"""In-memory Prometheus HTTP metrics.

Pure standard library so the observability endpoint adds no dependency. The
registry is process-local: each gunicorn worker records its own request counts
and latencies; a scrape reaches one worker at a time, which is the standard
Prometheus pull-model expectation without a multi-process aggregator.
"""

import threading

http_metrics_lock = threading.Lock()

DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

_request_counts = {}
_duration_bucket_counts = {}
_duration_sums = {}
_duration_counts = {}


def _status_class(status_code):
    try:
        code = int(status_code)
    except (TypeError, ValueError):
        return "unknown"
    if 100 <= code <= 599:
        return f"{code // 100}xx"
    return "unknown"


def _escape_label(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def record_request(method, status_code, duration_seconds):
    """Record one completed HTTP request."""
    normalized_method = (method or "UNKNOWN").upper()
    key = (normalized_method, _status_class(status_code))
    elapsed = max(float(duration_seconds), 0.0)
    with http_metrics_lock:
        _request_counts[key] = _request_counts.get(key, 0) + 1
        _duration_counts[key] = _duration_counts.get(key, 0) + 1
        _duration_sums[key] = _duration_sums.get(key, 0.0) + elapsed
        buckets = _duration_bucket_counts.setdefault(key, [0] * len(DURATION_BUCKETS))
        for index, bound in enumerate(DURATION_BUCKETS):
            if elapsed <= bound:
                buckets[index] += 1


def reset_http_metrics():
    """Clear the in-memory registry (used by tests)."""
    with http_metrics_lock:
        _request_counts.clear()
        _duration_bucket_counts.clear()
        _duration_sums.clear()
        _duration_counts.clear()


def _format_bucket_bound(bound):
    return f"{bound:g}"


def render_http_metrics():
    """Render the recorded HTTP metrics in Prometheus text exposition format."""
    with http_metrics_lock:
        request_counts = dict(_request_counts)
        bucket_counts = {key: list(value) for key, value in _duration_bucket_counts.items()}
        duration_sums = dict(_duration_sums)
        duration_counts = dict(_duration_counts)

    keys = sorted(set(request_counts) | set(duration_counts))
    lines = [
        "# HELP itambox_http_requests_total Total number of HTTP requests handled.",
        "# TYPE itambox_http_requests_total counter",
    ]
    for key in sorted(request_counts):
        method, status_class = key
        labels = f'method="{_escape_label(method)}",status_class="{_escape_label(status_class)}"'
        lines.append(f"itambox_http_requests_total{{{labels}}} {request_counts[key]}")

    lines.extend(
        [
            "# HELP itambox_http_request_duration_seconds HTTP request latency in seconds.",
            "# TYPE itambox_http_request_duration_seconds histogram",
        ]
    )
    for key in keys:
        method, status_class = key
        labels = f'method="{_escape_label(method)}",status_class="{_escape_label(status_class)}"'
        buckets = bucket_counts.get(key, [0] * len(DURATION_BUCKETS))
        for bound, count in zip(DURATION_BUCKETS, buckets, strict=True):
            lines.append(
                f'itambox_http_request_duration_seconds_bucket{{{labels},le="{_format_bucket_bound(bound)}"}} {count}'
            )
        total = duration_counts.get(key, 0)
        lines.append(f'itambox_http_request_duration_seconds_bucket{{{labels},le="+Inf"}} {total}')
        lines.append(f"itambox_http_request_duration_seconds_sum{{{labels}}} {duration_sums.get(key, 0.0):.6f}")
        lines.append(f"itambox_http_request_duration_seconds_count{{{labels}}} {total}")
    return lines
