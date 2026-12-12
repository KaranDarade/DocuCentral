.PHONY: dev worker lint format typecheck test migrate

dev:
	uv run uvicorn app.main:create_app --factory --reload --host 0.0.0.0 --port 8000

worker:
	uv run python -m app.processing.worker

lint:
	uv run ruff check app tests
	uv run ruff format --check app tests
	uv run mypy app

format:
	uv run ruff check --fix app tests
	uv run ruff format app tests

test:
	uv run pytest -v --tb=short

migrate:
	uv run alembic upgrade head
