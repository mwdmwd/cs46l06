.PHONY: format
format:
	ruff format --line-length 100 $(wildcard *.py)
