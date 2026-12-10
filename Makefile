.PHONY: venv test lint all

VENV := .venv/bin
PYTHON ?= python3

all: lint test

venv:
	$(PYTHON) -m venv .venv
	$(VENV)/pip install -r requirements-dev.txt

test:
	$(VENV)/pytest tests -v

lint:
	$(VENV)/yamllint -c .yamllint.yml inventory/ playbooks/ roles/ tests/
	$(VENV)/ansible-lint playbooks/ roles/
	bash -n roles/vfsa_mac_pin/files/vfsa-vf-mac-pin.sh
	bash -n fix-vfsa-mac.sh
