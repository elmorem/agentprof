.PHONY: install format lint test test-fast overhead doctor clean

UV ?= uv

install:
	$(UV) sync

format:
	$(UV) run ruff format src tests
	$(UV) run ruff check --fix src tests

lint:
	$(UV) run ruff format --check src tests
	$(UV) run ruff check src tests

test:
	$(UV) run pytest -n auto

test-fast:
	$(UV) run pytest -m "not slow"

doctor:
	$(UV) run agentprof doctor

overhead:
	$(UV) run agentprof doctor --overhead

clean:
	rm -rf .pytest_cache .ruff_cache build dist
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
