VENV ?= .venv
PY   := $(VENV)/bin/python
PIP  := $(VENV)/bin/pip

.PHONY: venv test lint validate build clean

venv:
	python3 -m venv $(VENV)
	$(PIP) install -q --upgrade pip
	$(PIP) install -q pytest moto boto3 msal cryptography cfn-lint aws-sam-cli pyflakes
	@[ ! -f src/requirements.txt ] || $(PIP) install -q -r src/requirements.txt

test:
	$(PY) -m pytest tests -q

lint:
	$(VENV)/bin/cfn-lint template.yaml
	$(PY) -m pyflakes src tests

validate:
	$(VENV)/bin/sam validate --lint --region us-west-2

# Container build gives manylinux wheels (cryptography); falls back to a local build if Docker is absent.
build:
	@if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then \
		$(VENV)/bin/sam build --use-container; \
	else \
		echo "Docker unavailable - building without --use-container (wheels must be x86_64 manylinux)"; \
		$(VENV)/bin/sam build; \
	fi

clean:
	rm -rf .aws-sam
