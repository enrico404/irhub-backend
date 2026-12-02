.PHONY: install dev test lint build run check

install:
	uv run python scripts/task.py install

dev:
	uv run python scripts/task.py dev

test:
	uv run python scripts/task.py test

lint:
	uv run python scripts/task.py lint

build:
	uv run python scripts/task.py build

run:
	uv run python scripts/task.py run

check:
	uv run python scripts/task.py check
