.PHONY: generate test lint build

generate:
	cd web && npm ci --no-audit --no-fund && npm run generate

test:
	python -m pytest -q server/tests sdk/python/tests tests
	cd web/schemas && npm ci --no-audit --no-fund && npm test

lint:
	python -m compileall -q server/anvil_server sdk/python/anvil sdk/python/anvil_schema
	cd web && npm ci --no-audit --no-fund && npm run build

# The wheel goes to dist/ and every tool's scratch space (pip's build
# directories, Node's compile cache) to build/tmp, both ignored, so a build
# writes nothing outside the repository and leaves it clean.
SCRATCH := $(CURDIR)/build/tmp

build:
	mkdir -p $(SCRATCH)
	TMPDIR=$(SCRATCH) python -m pip wheel --no-deps ./server -w dist
	cd web && export TMPDIR=$(SCRATCH) && npm ci --no-audit --no-fund && npm run build
