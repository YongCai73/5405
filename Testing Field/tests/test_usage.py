from meeting_copilot.trace import Trace
from meeting_copilot.usage import usage_report


def test_usage_report_aggregates_only_model_request_metadata(tmp_path):
    trace = Trace(tmp_path / 'traces.jsonl')
    trace.emit('model_request', provider='openai', model='test-model', latency_ms=100,
               input_tokens=10, output_tokens=4, estimated_cost_usd=.00003)
    trace.emit('model_request', provider='openai', model='test-model', latency_ms=300,
               input_tokens=20, output_tokens=6, estimated_cost_usd=.00005, error='timeout')
    trace.emit('answer', input_tokens=999, output_tokens=999, estimated_cost_usd=99)

    report = usage_report(trace)

    assert report['requests'] == {
        'requests': 2, 'succeeded': 1, 'failed': 1, 'successRate': 50.0,
        'inputTokens': 30, 'outputTokens': 10, 'tokenMeasurements': 2,
        'estimatedCostUsd': .00008, 'costMeasurements': 2,
        'p50LatencyMs': 100.0, 'p95LatencyMs': 100,
    }
    assert report['byModel'][0]['configuration'] == 'openai / test-model'
    assert 'content' not in str(report)
