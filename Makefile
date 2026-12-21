.DEFAULT_GOAL := build
.PHONY: build wheel install-wheel install-dev clean test check-comments
COMMENT_BASE ?= origin/main

build:
	$(MAKE) -C pgbuild all
	python3 scripts/relocate-native.py

wheel: build
	python setup.py bdist_wheel

install-wheel: wheel
	python -m pip install --force-reinstall dist/*.whl

install-dev: build
	python -m pip install --force-reinstall -e .

clean:
	rm -rf build/ wheelhouse/ dist/ .eggs/
	$(MAKE) -C pgbuild clean

test:
	python -m pytest tests/

check-comments:
	uv run --script skills/helix/scripts/check-comments.py --base $(COMMENT_BASE)
