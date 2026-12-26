.PHONY: format lint typecheck test check

format:
	ruff format $(wildcard *.py)

lint:
	ruff check .

typecheck:
	basedpyright .

test:
	python3 -m unittest -v test_cs46l06.py

check: lint typecheck test
