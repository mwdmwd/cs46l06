.PHONY: format lint test check

format:
	ruff format --line-length 100 $(wildcard *.py)

lint:
	ruff check .

test:
	python3 -m unittest -v test_cs46l06.py

check: lint test
