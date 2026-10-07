.PHONY: install test lint run backtest clean

install:
	poetry install

test:
	poetry run pytest -v

lint:
	poetry run ruff check src/ tests/

run:
	poetry run python -m src.runner.main run

backtest:
	poetry run python -m src.runner.main backtest

clean:
	find . -type d -name __pycache__ -exec rm -rf {} +
	rm -rf data/trades.db