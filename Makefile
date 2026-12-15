PKG_VERSION ?= 0.1.0

.PHONY: release
release:
	PKG_VERSION=$(PKG_VERSION) bash scripts/build.sh
