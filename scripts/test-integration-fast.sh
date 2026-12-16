#!/bin/bash

# Fast integration tests
# Runs integration tests excluding slow ones (PostgreSQL, external services)
# Uses fake runner/provider, no real credentials needed

set -euo pipefail

echo "=== 公安监管智能体 Fast Integration Tests ==="
echo ""

echo "Running integration tests (excluding slow)..."
uv run pytest tests/integration/ --ignore=tests/integration/box -m "not slow" -q --tb=short

echo ""
echo "=== Fast Integration Tests Complete ==="
