REGISTRY     := registry.adeoaiengine.ecouncil.ae
REPO_PATH    := openinnovationai/platform/mlops/mlops-serving
HARBOR_USER  := custom-images
HARBOR_PASS  := CustomImages123

DISCOVERY_IMG := $(REGISTRY)/$(REPO_PATH)/oicm-discovery-controller
LITELLM_IMG   := docker.litellm.ai/berriai/litellm:main-stable
LITELLM_HARBOR_IMG := $(REGISTRY)/$(REPO_PATH)/litellm

# Discovery controller image tag: a semver release plus a git-SHA build stamp,
# e.g. 0.1.0-20261006-bb95744. The version is the single source of truth for
# which build is running; the SHA is the immutable part that makes two builds of
# the same version distinguishable, so an unchanged version still re-pulls.
CONTROLLER_VERSION ?= 0.1.0
GIT_SHA            := $(shell git rev-parse --short=7 HEAD)
BUILD_DATE         := $(shell date -u +%Y%m%d)
TAG                := $(CONTROLLER_VERSION)-$(BUILD_DATE)-$(GIT_SHA)

# Docker tag for the legacy vendored litellm image. The controller now uses
# version tags, but litellm still tracks the moving `main-stable` upstream.
LITELLM_LEGACY_TAG := latest

# LiteLLM source image (built from the upstream Dockerfile at the repo root).
# The build tag is the sanitized git branch, with slashes replaced by
# underscores. It names the SOURCE, not an environment, and is never pushed:
# publishing goes through the per-environment channel tags below, so a dev
# push can never overwrite bytes prod names. On branch jya0-v1.89.3 this
# yields .../litellm-src:jya0-v1.89.3 for the build, then
# .../litellm-src:jya0-v1.89.3-dev / .../litellm-src:jya0-v1.89.3-prod for
# the channels. Run `make litellm-src-channel-tags` to list them.
LITELLM_SRC_DIR    := ..
LITELLM_DOCKERFILE := $(LITELLM_SRC_DIR)/Dockerfile
LITELLM_SRC_TAG    ?= $(shell git -C $(LITELLM_SRC_DIR) rev-parse --abbrev-ref HEAD | tr '/' '_')
LITELLM_SRC_HARBOR_IMG := $(REGISTRY)/$(REPO_PATH)/litellm-src
LITELLM_SRC_DEV_CHANNEL_TAG  ?= $(LITELLM_SRC_TAG)-dev
LITELLM_SRC_PROD_CHANNEL_TAG ?= $(LITELLM_SRC_TAG)-prod

# Extra `podman build` flags, e.g. to route around the DNS sinkhole on this box.
# github.com and codeload.github.com are sinkholed here (codeload resolves to
# 6.6.6.6). The build fetches the pinned OpenSSL source from github.com and the
# admin-mcp tarball from codeload.github.com, so pin both inside the build:
#   make litellm-src-build LITELLM_SRC_BUILD_ARGS="--add-host=github.com:20.233.83.145 --add-host=codeload.github.com:20.233.83.150"
# 20.233.83.145 serves github.com (release downloads); 20.233.83.150 serves
# codeload.github.com. Run `make litellm-src-channel-tags` first to confirm the
# build/dev/prod tags for the current branch.
LITELLM_SRC_BUILD_ARGS ?=

LITELLM_VENV_BIN := .venv/bin
LITELLM_LOCAL_CONFIG := config/local_dev.yaml
LITELLM_LOCAL_PORT := 4000

# MCP source broker images. The sidecar is a Go module built with the host Go
# toolchain (no golang image is pullable from the internal registry), so its
# build is two steps: compile a CGO_ENABLED=0 static binary, then `FROM scratch`.
# The Python control app (MCP_BROKER_IMG) is a thin layer over a litellm-src
# base digest selected at build time, because it must carry the exact gateway
# code it runs beside.
MCP_SIDECAR_DIR  := mcp-source-link
MCP_SIDECAR_IMG  := $(REGISTRY)/$(REPO_PATH)/mcp-source-link-worker
MCP_BROKER_IMG   := $(REGISTRY)/$(REPO_PATH)/litellm-mcp-broker
# Dev tags carry a bare `-dev` suffix and nothing else. No -dev2/-dev3 counter:
# the previous scheme bumped a hand-edited number in the manifest on every
# build, which cannot be automated (the next suffix is not derivable) and left
# a trail of dead tags in Harbor. A mutable `-dev` tag is the dev channel; the
# digest in the manifest is what pins the bytes that actually run.
MCP_SIDECAR_TAG  ?= $(LITELLM_SRC_TAG)-dev
MCP_BROKER_TAG   ?= $(LITELLM_SRC_TAG)-dev
MCP_SIDECAR_PROD_CHANNEL_TAG ?= $(LITELLM_SRC_TAG)-prod
MCP_BROKER_PROD_CHANNEL_TAG  ?= $(LITELLM_SRC_TAG)-prod
MCP_SIDECAR_MANIFEST := $(CURDIR)/deploy/overlays/dev/mcp-source-broker/source-link-patch.yaml
MCP_BROKER_MANIFEST  := $(CURDIR)/deploy/overlays/dev/mcp-source-broker/broker.yaml
MCP_SIDECAR_MANIFEST_PROD := $(CURDIR)/deploy/overlays/prod/mcp-source-broker/source-link-patch.yaml
MCP_BROKER_MANIFEST_PROD  := $(CURDIR)/deploy/overlays/prod/mcp-source-broker/broker.yaml

# Host Go toolchain and module cache for the sidecar build. GO_BIN defaults to
# the user-local toolchain this repo's Go work has always used; override with
# `make mcp-sidecar-build GO_BIN=go` on a machine with a system toolchain.
GO_BIN       ?= /tmp/sa-build/bin/go
GO_ENV       = PATH="$$(dirname $(GO_BIN)):$$PATH" GOPATH=/tmp/rd-gopath GOMODCACHE=/tmp/rd-gopath/pkg/mod GOFLAGS=-mod=mod CGO_ENABLED=0
# staticcheck is not shipped with Go and lives outside dirname($(GO_BIN)), so it
# gets its own variable. Install with:
#   $(GO_BIN) install honnef.co/go/tools/cmd/staticcheck@2026.2.2
STATICCHECK  ?= /tmp/rd-gopath/bin/staticcheck
BROKER_DEPLOYMENT_DEV := litellm-mcp-broker-dev
LITELLM_UI_DIR    := $(LITELLM_SRC_DIR)/ui/litellm-dashboard

# The kubeconfig for the Al Ain cluster, where every target here runs. One
# variable so a renamed or relocated kubeconfig is a one-line change, and so no
# target can point at a file that does not exist. An exported KUBECONFIG still
# wins at run time, which is what makes these targets overridable per shell.
ALAIN_KUBECONFIG ?= $(HOME)/.kube/oicm-alain.conf

# Master key for local runs, derived from the single source of truth: the
# `litellm-master-key` Secret in deploy/base/gateway/secrets, the base both
# environment overlays build on. A rotation in the base propagates here, and to
# both environments, automatically.
MASTER_KEY := $(shell python3 scripts/get_master_key.py 2>/dev/null)

# Base URL the smoke suite targets. Defaults to the dev gateway port-forward;
# pass BASE=https://litellm.ecouncil.ae for prod. KEY (a scoped virtual key) is
# only needed for the Tier-B model-contract and scoped-auth tests.
BASE ?= http://localhost:14001

# Namespace every workload here lives in. Dev and prod controllers are two
# Deployments in ONE namespace, so the manifest path is the only thing that
# separates them; nothing else needs to differ between environments.
NAMESPACE ?= adeo-litellm

# One kubeconfig prefix for every cluster call, so a target cannot forget it and
# a relocated kubeconfig is a one-line change.
KUBECTL := KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl

ROLLOUT_TIMEOUT ?= 300s

# Paths, one variable per environment. Every target below names these instead of
# repeating a literal path, so moving a manifest is a one-line change and the
# dev/prod split is visible at a glance rather than buried in each recipe.
CONTROLLER_MANIFEST_DEV  := deploy/dev/discovery-controller-dev.yaml
CONTROLLER_MANIFEST_PROD := deploy/prod/discovery-controller.yaml
CONTROLLER_DEPLOYMENT_DEV  := oicm-discovery-controller-dev
CONTROLLER_DEPLOYMENT_PROD := oicm-discovery-controller

EXCLUSIONS_DEV  := deploy/dev/oicm-exclusions-dev.yaml
EXCLUSIONS_PROD := deploy/oicm/exclusions.yaml

OVERLAY_DEV  := deploy/overlays/dev

# Python with PyYAML for the deploy scripts (system python3 on some boxes has
# no yaml module; the repo venv always does).
LAYER_PYTHON ?= $(LITELLM_SRC_DIR)/.venv/bin/python
REPO_PYTHON  ?= $(LITELLM_SRC_DIR)/.venv/bin/python
OVERLAY_PROD := deploy/overlays/prod

GATEWAY_MANIFEST := deploy/base/gateway/proxy/deployment.yaml
GATEWAY_DEV_MANIFEST := deploy/overlays/dev/gateway/deployment.yaml
GATEWAY_PROD_MANIFEST := deploy/overlays/prod/gateway/deployment.yaml
GATEWAY_DEPLOYMENT_DEV  := litellm-proxy-dev
GATEWAY_DEPLOYMENT_PROD := litellm-proxy
SERVICEMONITOR_PROD := deploy/prod/litellm-servicemonitor.yaml

# Build gate for the deploy composites. `make controller-deploy-prod BUILD=0`
# rolls out whatever $(TAG) names without rebuilding it, which is how a tag
# already validated in dev reaches prod with the exact bytes that were tested.
BUILD ?= 1

# Pin an image tag into one or more manifests. $(1) image repo, $(2) tag,
# $(3) manifest paths. One definition so the sed pattern and the echo cannot
# drift between environments, which is how the dev and prod pins stayed equal.
define pin_image
for f in $(3); do sed -i 's|image: $(1):.*|image: $(1):$(2)|' $$f; echo "  $$f -> $(1):$(2)"; done
endef

# Resolve the registry MANIFEST digest for $(1)<repo>:<tag>.
#
# This must be the registry's `Docker-Content-Digest`, which is what a runtime
# resolves on pull. Do NOT use `podman image inspect --format '{{.Digest}}'`:
# that prints the config blob digest, and pinning it makes the kubelet fail with
# `NotFound` and ImagePullBackOff. `podman manifest inspect` refuses single-arch
# images, and `skopeo` is not installed on every box, so a small script reads the
# registry header directly. See scripts/image_manifest_digest.py.
IMAGE_DIGEST_SCRIPT := $(CURDIR)/scripts/image_manifest_digest.py
resolve_manifest_digest = $(shell HARBOR_USER=$(HARBOR_USER) HARBOR_PASS=$(HARBOR_PASS) python3 $(IMAGE_DIGEST_SCRIPT) $(1):$(2) 2>/dev/null)

# Pin a MUTABLE dev tag and append the repo digest it resolved to. $(1) image
# repo, $(2) tag, $(3) manifest paths. The `-dev` tag is rewritten by every
# build, so on its own it does not say which bytes a manifest means; the digest
# does, and the two together let a reader both see the channel and reproduce it.
# A re-pin strips the previous digest first so the pattern stays anchored.
define pin_dev_image_with_digest
for f in $(3); do \
    digest=$$(HARBOR_USER=$(HARBOR_USER) HARBOR_PASS=$(HARBOR_PASS) python3 $(IMAGE_DIGEST_SCRIPT) $(1):$(2) 2>/dev/null); \
    sed -i 's|image: $(1):[^ ]*|image: $(1):$(2)@@DIGEST@@|' $$f; \
    if [ -n "$$digest" ]; then \
        sed -i "s|@@DIGEST@@|@$$digest|" $$f; \
        echo "  $$f -> $(1):$(2)@$$digest"; \
    else \
        sed -i 's|@@DIGEST@@||' $$f; \
        echo "  $$f -> $(1):$(2) (no digest; run make login)"; \
    fi; \
done
endef

# Pin an IMMUTABLE prod tag together with its registry manifest digest. $(1)
# image repo, $(2) tag, $(3) manifest paths. Prod must name the exact bytes it
# validated, and the digest half must be the manifest digest a runtime resolves,
# not the config blob digest, or the rollout dies on ImagePullBackOff. This
# target FAILS LOUDLY when the digest cannot be resolved rather than writing a
# bare tag, because a bare prod tag silently follows a rebuild.
define pin_prod_image_with_digest
for f in $(3); do \
    digest=$$(HARBOR_USER=$(HARBOR_USER) HARBOR_PASS=$(HARBOR_PASS) python3 $(IMAGE_DIGEST_SCRIPT) $(1):$(2) 2>/dev/null); \
    if [ -z "$$digest" ]; then \
        echo "ERROR: cannot resolve manifest digest for $(1):$(2)." >&2; \
        echo "       Run 'make login', then verify it exists:" >&2; \
        echo "       python3 scripts/image_manifest_digest.py $(1):$(2)" >&2; \
        exit 1; \
    fi; \
    sed -i "s|image: $(1):[^ ]*|image: $(1):$(2)@$$digest|" $$f; \
    echo "  $$f -> $(1):$(2)@$$digest"; \
done
endef

# Roll one Deployment out and wait for it. $(1) deployment, $(2) timeout.
define rollout
$(KUBECTL) -n $(NAMESPACE) rollout restart deployment/$(1) && \
$(KUBECTL) -n $(NAMESPACE) rollout status deployment/$(1) --timeout=$(if $(2),$(2),$(ROLLOUT_TIMEOUT))
endef

# Apply one controller manifest and wait for its rollout.
# $(1) manifest path, $(2) deployment name.
define apply_controller
$(KUBECTL) apply -f $(1) && \
$(KUBECTL) -n $(NAMESPACE) rollout status deployment/$(2) --timeout=$(ROLLOUT_TIMEOUT)
endef

.PHONY: all pull-discovery pull-litellm pull build push-discovery push-litellm push login \
	controller-build controller-push controller-build-push \
	controller-pin controller-pin-dev controller-pin-prod \
	controller-apply controller-apply-dev controller-apply-prod \
	controller-release controller-release-dev controller-release-prod \
	controller-deploy-dev controller-deploy-prod controller-build-dev controller-push-dev \
	prod-apply-guard prod-config prod-controller prod-gateway prod-gateway-scoped prod-extras deploy \
	dev-config dev-controller dev-gateway deploy-dev \
	litellm-src-build litellm-src-channel-tags \
	litellm-src-push-dev litellm-src-push-prod litellm-src-build-push-dev litellm-src-build-push-prod \
	litellm-src-pin-dev litellm-src-pin-prod litellm-src-release-prod-image \
	litellm-src-deploy-prod litellm-src-release-prod litellm-src-deploy-dev litellm-src-release-dev \
	litellm-local-run litellm-local-datasource litellm-local-docker litellm-ui-dev litellm-local-stop \
	smoke smoke-fast smoke-models smoke-matrix smoke-compute smoke-leaks smoke-leaks-mutate \
	merge-verify-dev merge-tools-check \
	smoke-openapi merge-openapi-snapshot merge-openapi-diff \
	help clean clean-artifacts \
	oicm-sa-config oicm-sa-provision oicm-sa-provision-abudhabi oicm-sa-secrets \
        docs litellm-logo port-forward-datasources \
        mcp-sidecar-build mcp-sidecar-push mcp-sidecar-pin mcp-sidecar-release \
        mcp-sidecar-push-prod mcp-sidecar-pin-prod \
        mcp-sidecar-check mcp-source-link-compat \
        mcp-broker-build mcp-broker-push mcp-broker-pin mcp-broker-release-dev \
        mcp-broker-push-prod mcp-broker-pin-prod
# These composites build a controller (or gateway) image and then apply it, so a
# failed build must stop the rollout and the pin must land before the apply. A
# parallel `make -j` would otherwise interleave them.
.NOTPARALLEL: controller-deploy-dev controller-deploy-prod \
        litellm-src-deploy-prod litellm-src-deploy-dev
all: pull build push

## List the targets this Makefile offers, with their one-line descriptions.
help:
	@echo "Discovery controller + gateway + local dev, for the ADEO LiteLLM layer."
	@echo ""
	@echo "Controller, fine-grained. Build/push/pin never touch the cluster."
	@echo "  controller-build            build $(DISCOVERY_IMG):\$$(TAG)"
	@echo "  controller-push             push that tag to Harbor"
	@echo "  controller-pin              point BOTH manifests at that tag"
	@echo "  controller-pin-dev          point only the dev manifest"
	@echo "  controller-pin-prod         point only the prod manifest"
	@echo "  controller-apply-dev        apply the dev manifest as pinned + wait"
	@echo "  controller-apply-prod       apply the prod manifest as pinned + wait"
	@echo ""
	@echo "Controller, composed."
	@echo "  controller-release[-dev|-prod]   build + push + pin (no cluster)"
	@echo "  controller-deploy-dev            ... + roll out dev"
	@echo "  controller-deploy-prod           ... + roll out prod"
	@echo "  controller-deploy-prod BUILD=0 TAG=<validated-tag>"
	@echo "                                   roll out existing bytes, no rebuild"
	@echo "  controller-apply-prod            just apply the pinned manifest"
	@echo ""
	@echo "Cluster state, per object group."
	@echo "  dev-controller / prod-controller  controller manifest + exclusions"
	@echo "  dev-gateway / prod-gateway         gateway overlay (+ ServiceMonitor)"
	@echo "  deploy-dev / deploy               both groups, one environment"
	@echo ""
	@echo "Gateway image. Dev and prod run separate channel tags:"
	@echo "  litellm-src-channel-tags       list the tags a push would move"
	@echo "  litellm-src-release-dev       build, push -dev, pin, roll out DEV"
	@echo "  litellm-src-release-prod      same for prod (-prod channel)"
	@echo "  litellm-src-release-prod-image  build, tag -prod, push, pin prod overlay"
	@echo "         ^ use this for prod. It pins <tag>-prod@sha256:<manifest digest>."
	@echo "         A tag with no digest, or a digest from 'podman image inspect'"
	@echo "         (the config blob), causes ErrImagePull/ImagePullBackOff."
	@echo ""
	@echo "MCP source broker images. Both dev images are one mutable"
	@echo "  tag: \$$(LITELLM_SRC_TAG)-dev, pinned by digest in the overlay."
	@echo "  mcp-sidecar-release          build+push+pin sidecar, delete the dev broker pod to re-pull"
	@echo "  mcp-broker-release-dev       build+push+pin control app on the running gateway digest, roll dev"
	@echo "  mcp-sidecar-push-prod/pin-prod   publish dev-validated sidecar to -prod and pin the prod overlay"
	@echo "  mcp-broker-push-prod/pin-prod    publish dev-validated broker to -prod and pin the prod overlay"
	@echo "  merge-verify-dev             build+roll dev, run full matrix/feature contracts, write gate report"
	@echo ""
	@echo "Local + smoke.  make litellm-local-run | litellm-ui-dev | smoke-fast"
	@echo "Overridable: BASE KEY TAG LITELLM_SRC_TAG BUILD NAMESPACE ROLLOUT_TIMEOUT"

## Pull base/dependency images
pull: pull-discovery pull-litellm

pull-discovery:
	podman pull python:3.12-slim

pull-litellm:
	podman pull $(LITELLM_IMG)

## Build the discovery controller image
build:
	cp ../model_prices_and_context_window.json model_prices_and_context_window.json
	podman build -t $(DISCOVERY_IMG):$(TAG) -f controller/Dockerfile .
	rm -f model_prices_and_context_window.json

## Login to the internal Harbor registry
login:
	@echo "Logging in to $(REGISTRY)"
	@echo "$(HARBOR_PASS)" | podman login --tls-verify=false $(REGISTRY) -u $(HARBOR_USER) --password-stdin

## Push images to Harbor (insecure, internal registry)
push: push-discovery push-litellm

push-discovery:
	podman push --tls-verify=false $(DISCOVERY_IMG):$(TAG)

push-litellm:
	podman tag $(LITELLM_IMG) $(LITELLM_HARBOR_IMG):$(LITELLM_LEGACY_TAG)
	podman push --tls-verify=false $(LITELLM_HARBOR_IMG):$(LITELLM_LEGACY_TAG)

## ---------------------------------------------------------------------------
## MCP source broker images.
##
## mcp-sidecar-check     gofmt + go vet + staticcheck + race tests + proto regen
##                        drift. Runs on the host toolchain, no podman, no cluster.
##                        Wired into `make check` via scripts/pre_commit_lint.sh.
##
## mcp-source-link-compat local old/new compatibility check: builds the connector
##                        at a prior revision and proves it still admits, probes,
##                        and serves against this broker, plus a clean-degrade
##                        case. Not a CI gate; run it when changing the wire
##                        contract or the admission rules. Slow (builds twice).
##                        Override the revision with MCP_SOURCE_LINK_PREVIOUS_REV.
##
## mcp-sidecar-build      compile the tunnel sidecar (CGO_ENABLED=0, static)
##                        and bake it into a FROM-scratch image at $(MCP_SIDECAR_TAG)
## mcp-sidecar-push       push the sidecar image to Harbor
## mcp-sidecar-pin        write $(MCP_SIDECAR_TAG) into the dev overlay, so the
##                        committed manifest names the bytes that actually run
## mcp-sidecar-release    build + push + pin + roll the dev broker pod to the new bytes.
##                        Same-tag updates need the pod DELETED to re-pull;
##                        this target does that, then waits for the rollout.
##
## mcp-broker-build       build the Python control-app image as a thin layer over
##                        the RUNNING dev gateway digest (LITELLM_SRC_BASE overrides)
## mcp-broker-push        push it to Harbor
## mcp-broker-pin         write $(MCP_BROKER_TAG) into the dev overlay
## mcp-broker-release-dev build + push + pin + roll the dev broker Deployment
##
## Both dev images rebuild one mutable tag (`<branch>-dev`). Rolling the pod
## re-pulls it because the manifests set imagePullPolicy: Always, so a rebuild
## needs no new tag name.
## ---------------------------------------------------------------------------
mcp-sidecar-check:
	@cd $(MCP_SIDECAR_DIR) && unformatted=$$(env $(GO_ENV) $(GO_BIN) fmt ./... | sed -n 's/^\(.*\.go\)$$/\1/p'); \
	    if [ -n "$$unformatted" ]; then \
	        echo "gofmt rewrote these files; re-stage them:"; echo "$$unformatted"; exit 1; \
	    fi
	cd $(MCP_SIDECAR_DIR) && env $(GO_ENV) $(GO_BIN) vet ./...
	cd $(MCP_SIDECAR_DIR) && env $(GO_ENV) $(STATICCHECK) ./...
	@cd $(MCP_SIDECAR_DIR) && scratch=$$(mktemp -d) && trap 'rm -rf "$$scratch"' EXIT; \
	    cp dispatchpb/*.pb.go dispatchpb/dispatch.proto "$$scratch"/; \
	    env $(GO_ENV) $(GO_BIN) generate ./dispatchpb; \
	    for f in dispatch.pb.go dispatch_grpc.pb.go; do \
	        cmp -s "$$scratch/$$f" "dispatchpb/$$f" \
	            || { cp "$$scratch/$$f" "dispatchpb/$$f"; echo "dispatchpb/$$f was stale; regenerated it. Commit the result."; exit 1; }; \
	    done
	cd $(MCP_SIDECAR_DIR) && env $(GO_ENV) CGO_ENABLED=1 $(GO_BIN) test -race ./...

mcp-source-link-compat:
	cd $(MCP_SIDECAR_DIR) && env $(GO_ENV) $(GO_BIN) test -tags compat -count=1 -timeout 20m ./compat/...

## Deprecated: publishes source-agent release assets to RustFS. The live upload
## is unproven (BOOTSTRAP-GAPS.md B6) and the intended replacement is
## `mcp-source-agent-publish` in docs/distribution/client-distribution/source-agent-releases.md,
## which is not implemented yet. Keep this until that lands, then delete both.
## Requires an explicit target, because a default that silently meant prod is
## the failure mode worth designing out:
##   make mcp-sidecar-publish GATEWAY=dev VERSION=v1.2.3
##   make mcp-sidecar-publish GATEWAY=dev VERSION=v1.2.3 DRY_RUN=1
## It builds nothing and rolls nothing; uploads are immutable and the release
## pointer moves last, so an interrupted publish never activates a half release.
mcp-sidecar-publish:
	cd $(MCP_SIDECAR_DIR) && env $(GO_ENV) $(GO_BIN) build -trimpath -buildvcs=false -ldflags="-s -w" -o source-link .
	GATEWAY=$(GATEWAY) VERSION=$(VERSION) DRY_RUN=$(DRY_RUN) scripts/publish-source-agent-release.sh

mcp-sidecar-build:
	cd $(MCP_SIDECAR_DIR) && env $(GO_ENV) $(GO_BIN) build -trimpath -buildvcs=false -ldflags="-s -w" -o source-link .
	file $(MCP_SIDECAR_DIR)/source-link | grep -q "statically linked" || { echo "sidecar binary is not static; CGO_ENABLED=0 is mandatory"; exit 1; }
	podman build -t $(MCP_SIDECAR_IMG):$(MCP_SIDECAR_TAG) $(MCP_SIDECAR_DIR)

mcp-sidecar-push:
	podman push --tls-verify=false $(MCP_SIDECAR_IMG):$(MCP_SIDECAR_TAG)

## Pin the sidecar tag in the dev overlay so the committed manifest names the
## bytes that actually run. Without this the overlay keeps whichever tag was
## committed last and silently disagrees with the cluster. The digest is pinned
## alongside the tag because `$(MCP_SIDECAR_TAG)` is rewritten by every build.
mcp-sidecar-pin:
	@echo "Pinning $(MCP_SIDECAR_IMG):$(MCP_SIDECAR_TAG) in $(MCP_SIDECAR_MANIFEST)"
	$(call pin_dev_image_with_digest,$(MCP_SIDECAR_IMG),$(MCP_SIDECAR_TAG),$(MCP_SIDECAR_MANIFEST))

mcp-sidecar-release: mcp-sidecar-build mcp-sidecar-push mcp-sidecar-pin
	$(KUBECTL) -n $(NAMESPACE) delete pod -l app=$(BROKER_DEPLOYMENT_DEV) --wait=false
	$(KUBECTL) -n $(NAMESPACE) rollout status deployment/$(BROKER_DEPLOYMENT_DEV) --timeout=$(ROLLOUT_TIMEOUT)

mcp-broker-build:
	@base=$$($(KUBECTL) -n $(NAMESPACE) get pods -l app=litellm-proxy-dev \
	        -o jsonpath='{.items[?(@.status.phase=="Running")].status.containerStatuses[0].imageID}'); \
	base=$${LITELLM_SRC_BASE:-$$base}; \
	echo "Building $(MCP_BROKER_IMG):$(MCP_BROKER_TAG) on base $$base"; \
	podman build --pull=always --build-arg "LITELLM_SRC_BASE=$$base" \
	        --tag $(MCP_BROKER_IMG):$(MCP_BROKER_TAG) \
	        --file deploy/overlays/dev/mcp-source-broker/Dockerfile \
	        deploy/overlays/dev/mcp-source-broker

mcp-broker-push:
	podman push --tls-verify=false $(MCP_BROKER_IMG):$(MCP_BROKER_TAG)

## Pin the broker tag in the dev overlay, for the same reason as
## mcp-sidecar-pin: the committed manifest must name the bytes that run.
mcp-broker-pin:
	@echo "Pinning $(MCP_BROKER_IMG):$(MCP_BROKER_TAG) in $(MCP_BROKER_MANIFEST)"
	$(call pin_dev_image_with_digest,$(MCP_BROKER_IMG),$(MCP_BROKER_TAG),$(MCP_BROKER_MANIFEST))

mcp-broker-release-dev: mcp-broker-build mcp-broker-push mcp-broker-pin
	$(KUBECTL) -n $(NAMESPACE) rollout restart deployment/$(BROKER_DEPLOYMENT_DEV)
	$(KUBECTL) -n $(NAMESPACE) rollout status deployment/$(BROKER_DEPLOYMENT_DEV) --timeout=$(ROLLOUT_TIMEOUT)

## Publish the dev-validated sidecar image to the prod channel and pin the prod
## overlay at the channel tag plus its registry manifest digest. No cluster
## access; promote the bytes dev validated, never rebuild for prod.
mcp-sidecar-push-prod:
	@echo "Publishing $(MCP_SIDECAR_IMG):$(MCP_SIDECAR_PROD_CHANNEL_TAG) (prod channel)"
	podman tag $(MCP_SIDECAR_IMG):$(MCP_SIDECAR_TAG) $(MCP_SIDECAR_IMG):$(MCP_SIDECAR_PROD_CHANNEL_TAG)
	podman push --tls-verify=false $(MCP_SIDECAR_IMG):$(MCP_SIDECAR_PROD_CHANNEL_TAG)

mcp-sidecar-pin-prod:
	@echo "Pinning $(MCP_SIDECAR_IMG):$(MCP_SIDECAR_PROD_CHANNEL_TAG) + manifest digest in $(MCP_SIDECAR_MANIFEST_PROD)"
	$(call pin_prod_image_with_digest,$(MCP_SIDECAR_IMG),$(MCP_SIDECAR_PROD_CHANNEL_TAG),$(MCP_SIDECAR_MANIFEST_PROD))

## Same prod channel publish/pin pair for the broker control app.
mcp-broker-push-prod:
	@echo "Publishing $(MCP_BROKER_IMG):$(MCP_BROKER_PROD_CHANNEL_TAG) (prod channel)"
	podman tag $(MCP_BROKER_IMG):$(MCP_BROKER_TAG) $(MCP_BROKER_IMG):$(MCP_BROKER_PROD_CHANNEL_TAG)
	podman push --tls-verify=false $(MCP_BROKER_IMG):$(MCP_BROKER_PROD_CHANNEL_TAG)

mcp-broker-pin-prod:
	@echo "Pinning $(MCP_BROKER_IMG):$(MCP_BROKER_PROD_CHANNEL_TAG) + manifest digest in $(MCP_BROKER_MANIFEST_PROD)"
	$(call pin_prod_image_with_digest,$(MCP_BROKER_IMG),$(MCP_BROKER_PROD_CHANNEL_TAG),$(MCP_BROKER_MANIFEST_PROD))
# validated in dev is `make controller-deploy-prod BUILD=0`, which reuses the
# tested image bytes instead of rebuilding them.
#
#   build    podman build at $(TAG)      (BUILD=0 skips it in the composites)
#   push     push $(TAG) to Harbor
#   pin      rewrite one environment's manifest to $(TAG)
#   apply    kubectl apply that manifest + wait for the rollout
#
#   controller-release[-dev|-prod]  = build + push + pin   (no cluster access)
#   controller-deploy-{dev,prod}    = release + apply
# ---------------------------------------------------------------------------

## Build the discovery controller image at $(TAG) (version-date-gitsha).
## Inside the composites this honours BUILD=0, which reuses an already-built and
## already-pushed tag (the path a dev-validated build takes to prod).
controller-build:
ifeq ($(BUILD),1)
	$(MAKE) build
else
	@echo "BUILD=0: reusing existing $(DISCOVERY_IMG):$(TAG) without rebuilding"
endif

## Push the discovery controller image at $(TAG) to Harbor (run `make login`).
## Honours BUILD=0 the same way: a reused tag is already in the registry.
controller-push:
ifeq ($(BUILD),1)
	$(MAKE) push-discovery
else
	@echo "BUILD=0: $(DISCOVERY_IMG):$(TAG) is already pushed; skipping push"
endif

controller-build-push: controller-build controller-push

## Point one environment's manifest at $(TAG) without touching the cluster.
## Targets below take ENV=dev or ENV=prod.
controller-pin-dev:
	@echo "Pinning $(DISCOVERY_IMG):$(TAG) in $(CONTROLLER_MANIFEST_DEV)"
	$(call pin_image,$(DISCOVERY_IMG),$(TAG),$(CONTROLLER_MANIFEST_DEV))
	@echo "Prod manifest untouched."

controller-pin-prod:
	@echo "Pinning $(DISCOVERY_IMG):$(TAG) + manifest digest in $(CONTROLLER_MANIFEST_PROD)"
	$(call pin_prod_image_with_digest,$(DISCOVERY_IMG),$(TAG),$(CONTROLLER_MANIFEST_PROD))
	@echo "Dev manifest untouched."

## Point both manifests at $(TAG). Useful when both environments run one build.
controller-pin:
	@echo "Pinning $(DISCOVERY_IMG):$(TAG) in both manifests"
	$(call pin_image,$(DISCOVERY_IMG),$(TAG),$(CONTROLLER_MANIFEST_DEV) $(CONTROLLER_MANIFEST_PROD))
	@echo "Pinned dev and prod manifests. Nothing was applied."

## Apply the dev controller manifest at whatever tag it currently pins.
controller-apply-dev:
	$(call apply_controller,$(CONTROLLER_MANIFEST_DEV),$(CONTROLLER_DEPLOYMENT_DEV))

## Apply the prod controller manifest at whatever tag it currently pins.
controller-apply-prod: prod-apply-guard
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} $(LAYER_PYTHON) scripts/guarded_apply.py prod --check-only
	$(call apply_controller,$(CONTROLLER_MANIFEST_PROD),$(CONTROLLER_DEPLOYMENT_PROD))

## Build, push, and pin BOTH manifests; no cluster access.
controller-release: controller-build controller-push controller-pin

## Build, push, and pin the DEV manifest only.
controller-release-dev: controller-build controller-push controller-pin-dev

## Build, push, and pin the PROD manifest only.
controller-release-prod: controller-build controller-push controller-pin-prod

## Build, push, pin, and roll the dev controller out. Prod is never touched.
controller-deploy-dev: controller-release-dev dev-controller

## Build, push, pin, and roll the prod controller out.
## Reuse an already-validated tag instead of rebuilding: BUILD=0
controller-deploy-prod: controller-release-prod prod-controller

## Dev counterparts kept under their original names, so an existing muscle
## memory or script keeps working; they are aliases, not separate code paths.
controller-build-dev: controller-build
controller-push-dev: controller-push

# ---------------------------------------------------------------------------
# Cluster state, one primitive per object group and environment.
#
# `deploy` used to be one monolithic apply, so shipping a controller change also
# re-applied the gateway overlay. These split that apart: prod-controller touches
# only the controller, prod-gateway only the gateway.
# ---------------------------------------------------------------------------

## Fail closed before any prod apply when required approval env vars are absent.
prod-apply-guard:
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} $(LAYER_PYTHON) scripts/guarded_apply.py prod --check-only

## ConfigMaps both environments mount (the OICM sources list). Idempotent.
dev-config:
	$(KUBECTL) apply -f deploy/oicm/sources.yaml

prod-config: prod-apply-guard
	$(KUBECTL) apply -f deploy/oicm/sources.yaml

## Roll the dev controller (manifest as pinned). Then apply the dev exclusion list.
dev-controller: dev-config
	$(call apply_controller,$(CONTROLLER_MANIFEST_DEV),$(CONTROLLER_DEPLOYMENT_DEV))
	$(KUBECTL) apply -f $(EXCLUSIONS_DEV)

## Roll the prod controller (manifest as pinned), then the prod exclusion list.
prod-controller: prod-config prod-apply-guard
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} $(LAYER_PYTHON) scripts/guarded_apply.py prod --check-only
	$(call apply_controller,$(CONTROLLER_MANIFEST_PROD),$(CONTROLLER_DEPLOYMENT_PROD))
	$(KUBECTL) apply -f $(EXCLUSIONS_PROD)

## Apply the dev gateway overlay. Does NOT restart the gateway, so an unchanged
## image keeps its running container.
dev-gateway:
	$(KUBECTL) apply -k $(OVERLAY_DEV)

## Apply the dev gateway overlay WITHOUT the excluded rustfs bootstrap Job.
## The overlay renders litellm-rustfs-bootstrap-dev, but the apply inventory
## (scripts/release_apply_inventory.py) declares bootstrap Jobs excluded: their
## mc:latest pin is unpinned and running bucket setup is a separate operator
## decision, never a side effect of a gateway release. This target renders the
## overlay, strips the Job document, and applies everything else.
dev-gateway-scoped:
	dir=$$(mktemp -d); \
	trap 'rm -rf "$$dir"' EXIT; \
	$(KUBECTL) kustomize $(OVERLAY_DEV) > "$$dir/rendered.yaml"; \
	$(LAYER_PYTHON) scripts/strip_excluded_objects.py "$$dir/rendered.yaml" "$$dir/scoped.yaml"; \
	$(KUBECTL) apply -f "$$dir/scoped.yaml"

## Apply the prod gateway overlay plus its ServiceMonitor through the guarded
## wrapper. Does NOT restart the gateway; use litellm-src-deploy-prod when the
## image should move too.
prod-gateway: prod-apply-guard
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} $(LAYER_PYTHON) scripts/guarded_apply.py prod --target gateway

## Compatibility alias: both prod gateway targets use the same guarded render,
## exclusion check, overlay apply, and ServiceMonitor apply.
prod-gateway-scoped: prod-apply-guard
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} $(LAYER_PYTHON) scripts/guarded_apply.py prod --target gateway

# ---------------------------------------------------------------------------
# Dev-only model router (NVIDIA Switchyard) behind the `adeo/auto` model.
#
# These objects live in deploy/dev/switchyard and are NOT part of any kustomize
# overlay, because no prod overlay may ever produce them. Applying the dev
# gateway overlay does not create, replace, or delete them; they move only
# through the targets below, which is what makes the lifecycle explicit instead
# of depending on whether an overlay happened to include the directory.
#
# Full sequence, from source to live traffic, is documented in
# docs/engineering/architecture/switchyard-dev-deployment.md.
# ---------------------------------------------------------------------------
SWITCHYARD_DEV_DIR := deploy/dev/switchyard
SWITCHYARD_DEV_MANIFESTS := $(SWITCHYARD_DEV_DIR)/configmap.yaml $(SWITCHYARD_DEV_DIR)/deployment.yaml $(SWITCHYARD_DEV_DIR)/networkpolicy.yaml
SWITCHYARD_DEV_DEPLOYMENT := switchyard-dev
SWITCHYARD_DEV_IMAGE := $(REGISTRY)/$(REPO_PATH)/switchyard
SWITCHYARD_DEV_SRC := $(LITELLM_SRC_DIR)/vendor/switchyard
# Switchyard is built from its own upstream Dockerfile at the pinned submodule
# SHA, so the tag names that SHA. It is never derived from this repo's branch:
# the bytes are upstream's, and the tag has to say so.
SWITCHYARD_DEV_TAG ?= v0.4.0-$(shell git -C $(SWITCHYARD_DEV_SRC) rev-parse --short=7 HEAD)
SWITCHYARD_DEV_KEY_SECRET := switchyard-dev-systemone-key
SWITCHYARD_DEV_OBSERVATION_SECRET := switchyard-dev-observation-hmac

.PHONY: switchyard-dev-build switchyard-dev-push switchyard-dev-pin \
	switchyard-dev-config switchyard-dev-secret switchyard-dev-observation-secret \
	switchyard-dev-deploy switchyard-dev-rollback switchyard-dev-uninstall \
	switchyard-dev-model-register switchyard-dev-model-unregister switchyard-dev-status

## Compile the Switchyard server image from the pinned submodule.
switchyard-dev-build:
	podman build -t $(SWITCHYARD_DEV_IMAGE):$(SWITCHYARD_DEV_TAG) -f $(SWITCHYARD_DEV_SRC)/Dockerfile $(SWITCHYARD_DEV_SRC)

## Push the built image to Harbor.
switchyard-dev-push:
	podman push --tls-verify=false $(SWITCHYARD_DEV_IMAGE):$(SWITCHYARD_DEV_TAG)

## Pin the validated dev image tag and manifest digest in the dev Deployment.
switchyard-dev-pin:
	@echo "Pinning $(SWITCHYARD_DEV_IMAGE):$(SWITCHYARD_DEV_TAG) in $(SWITCHYARD_DEV_DIR)/deployment.yaml"
	$(call pin_prod_image_with_digest,$(SWITCHYARD_DEV_IMAGE),$(SWITCHYARD_DEV_TAG),$(SWITCHYARD_DEV_DIR)/deployment.yaml)

## Rewrite the committed TOML and hook copies from their sources, then validate
## the exact bytes the pod will mount with the real binary.
switchyard-dev-config:
	$(LAYER_PYTHON) scripts/sync_switchyard_dev_config.py
	podman run --rm --pull=never -e SWITCHYARD_DEV_SYSTEMONE_KEY=dry-run \
		-v $(CURDIR)/$(SWITCHYARD_DEV_DIR)/switchyard.toml:/etc/switchyard/switchyard.toml:ro,Z \
		$(SWITCHYARD_DEV_IMAGE):$(SWITCHYARD_DEV_TAG) \
		--config /etc/switchyard/switchyard.toml --dry-run

## Create or update the classifier credential Secret. The key is read from stdin
## so it never lands in shell history, a manifest, or this Makefile.
switchyard-dev-secret:
	@read -r -p "scoped Cloudflare/clef-flash virtual key: " key; \
	[ -n "$$key" ] || { echo "empty key; nothing written" >&2; exit 1; }; \
	$(KUBECTL) -n $(NAMESPACE) create secret generic $(SWITCHYARD_DEV_KEY_SECRET) \
		--from-literal=SWITCHYARD_DEV_SYSTEMONE_KEY="$$key" \
		--dry-run=client -o yaml | $(KUBECTL) apply -f -; \
	unset key

## Create the observation HMAC Secret once, with a random key generated on this
## host. Observation events hash session/agent references with it, so the
## key is not a caller credential and is never committed. Re-running leaves an
## existing Secret untouched.
switchyard-dev-observation-secret:
	@if $(KUBECTL) -n $(NAMESPACE) get secret $(SWITCHYARD_DEV_OBSERVATION_SECRET) >/dev/null 2>&1; then \
		echo "$(SWITCHYARD_DEV_OBSERVATION_SECRET) already exists"; \
	else \
		key=$$($(LAYER_PYTHON) -c 'import secrets; print(secrets.token_hex(32))'); \
		$(KUBECTL) -n $(NAMESPACE) create secret generic $(SWITCHYARD_DEV_OBSERVATION_SECRET) \
			--from-literal=SWITCHYARD_OBSERVATION_HMAC_KEY="$$key" \
			--dry-run=client -o yaml | $(KUBECTL) apply -f -; \
		unset key; \
	fi

## Apply the dev router objects and wait for the Deployment to become available.
## A ConfigMap-only change updates the stored object but not a mounted file the
## running pod already opened, so the restart is part of the operation rather than
## a separate step someone has to remember.
switchyard-dev-deploy: switchyard-dev-config switchyard-dev-observation-secret
	$(KUBECTL) apply $(foreach m,$(SWITCHYARD_DEV_MANIFESTS),-f $(m))
	$(KUBECTL) -n $(NAMESPACE) rollout restart deployment/$(SWITCHYARD_DEV_DEPLOYMENT)
	$(KUBECTL) -n $(NAMESPACE) rollout status deployment/$(SWITCHYARD_DEV_DEPLOYMENT) --timeout=$(ROLLOUT_TIMEOUT)

## Roll back the dev router to a previously validated image without editing
## the manifest: SWITCHYARD_DEV_ROLLBACK_IMAGE=<repository:tag@sha256:digest>.
## The manifest keeps its pin, so this is a live rollback, not a source change.
switchyard-dev-rollback:
	@[ -n "$(SWITCHYARD_DEV_ROLLBACK_IMAGE)" ] || { echo "set SWITCHYARD_DEV_ROLLBACK_IMAGE=<image:tag@sha256:digest>" >&2; exit 1; }
	@case "$(SWITCHYARD_DEV_ROLLBACK_IMAGE)" in *@sha256:*) ;; *) echo "rollback image must include @sha256:<digest>" >&2; exit 1;; esac
	@echo "Rolling back $(SWITCHYARD_DEV_DEPLOYMENT) to $(SWITCHYARD_DEV_ROLLBACK_IMAGE)"
	$(KUBECTL) -n $(NAMESPACE) set image deployment/$(SWITCHYARD_DEV_DEPLOYMENT) \
		switchyard=$(SWITCHYARD_DEV_ROLLBACK_IMAGE)
	$(KUBECTL) -n $(NAMESPACE) rollout status deployment/$(SWITCHYARD_DEV_DEPLOYMENT) --timeout=$(ROLLOUT_TIMEOUT)

## Remove the dev router objects. The registered model rows are separate so
## the two can be reversed independently; see switchyard-dev-model-unregister.
switchyard-dev-uninstall:
	-$(KUBECTL) delete -f $(SWITCHYARD_DEV_MANIFESTS) --ignore-not-found

## Print what the dev router is actually serving right now.
switchyard-dev-status:
	$(KUBECTL) -n $(NAMESPACE) get deployment,service,configmap,networkpolicy \
		-l app=$(SWITCHYARD_DEV_DEPLOYMENT) -o wide

## Register the Switchyard route group (`adeo/auto`) on the dev gateway.
## Idempotent: the gateway matches on
## model_name, so a second call updates the existing deployment instead of
## adding a duplicate route.
switchyard-dev-model-register:
	$(KUBECTL) -n $(NAMESPACE) port-forward svc/litellm-proxy-dev 14002:4000 >/dev/null 2>&1 & \
	PF=$$!; trap 'kill $$PF 2>/dev/null' EXIT; sleep 3; \
	$(LAYER_PYTHON) scripts/register_switchyard_dev_model.py --base http://localhost:14002 \
		$(if $(SWITCHYARD_DEV_MODEL_REPLACE),--replace,)

## Remove the Switchyard model registration, leaving the router running.
switchyard-dev-model-unregister:
	$(KUBECTL) -n $(NAMESPACE) port-forward svc/litellm-proxy-dev 14002:4000 >/dev/null 2>&1 & \
	PF=$$!; trap 'kill $$PF 2>/dev/null' EXIT; sleep 3; \
	$(LAYER_PYTHON) scripts/register_switchyard_dev_model.py --base http://localhost:14002 --delete

# ---------------------------------------------------------------------------
# Prod model router (NVIDIA Switchyard) behind the `adeo/auto` model.
#
# These objects live in deploy/prod/switchyard and are NOT part of any kustomize
# overlay, exactly like the dev set: they move only through the targets below.
# The image is the same dev-validated digest, promoted without rebuilding.
#
# The gateway hook ConfigMap is shared dev/prod (deploy/base/shared), so the
# corrected single-name hook only needs one apply; the prod gateway roll picks
# it up through litellm-src-release-prod.
# ---------------------------------------------------------------------------
SWITCHYARD_PROD_DIR := deploy/prod/switchyard
SWITCHYARD_PROD_MANIFESTS := $(SWITCHYARD_PROD_DIR)/configmap.yaml $(SWITCHYARD_PROD_DIR)/deployment.yaml $(SWITCHYARD_PROD_DIR)/networkpolicy.yaml
SWITCHYARD_PROD_DEPLOYMENT := switchyard-prod
SWITCHYARD_PROD_IMAGE := $(REGISTRY)/$(REPO_PATH)/switchyard
SWITCHYARD_PROD_TAG ?= $(shell sed -n 's/.*switchyard:\([^@ ]*\)@.*/\1/p' $(SWITCHYARD_PROD_DIR)/deployment.yaml)
SWITCHYARD_PROD_KEY_SECRET := switchyard-prod-systemone-key

.PHONY: switchyard-prod-config switchyard-prod-secret switchyard-prod-deploy \
	switchyard-prod-rollback switchyard-prod-uninstall switchyard-prod-status \
	switchyard-prod-model-register switchyard-prod-model-unregister

## Validate the exact prod TOML bytes the pod will mount with the real binary.
switchyard-prod-config:
	podman run --rm --pull=never -e SWITCHYARD_PROD_SYSTEMONE_KEY=dry-run \
		-v $(CURDIR)/$(SWITCHYARD_PROD_DIR)/switchyard.toml:/etc/switchyard/switchyard.toml:ro,Z \
		$(SWITCHYARD_PROD_IMAGE):$(SWITCHYARD_PROD_TAG) \
		--config /etc/switchyard/switchyard.toml --dry-run

## Create or update the prod classifier credential Secret. The key is read from
## stdin so it never lands in shell history, a manifest, or this Makefile.
switchyard-prod-secret: prod-apply-guard
	@read -r -p "scoped Cloudflare/clef-flash virtual key: " key; \
	[ -n "$$key" ] || { echo "empty key; nothing written" >&2; exit 1; }; \
	$(KUBECTL) -n $(NAMESPACE) create secret generic $(SWITCHYARD_PROD_KEY_SECRET) \
		--from-literal=SWITCHYARD_PROD_SYSTEMONE_KEY="$$key" \
		--dry-run=client -o yaml | $(KUBECTL) apply -f -; \
	unset key

## Apply the prod router objects and wait for the Deployment to become available.
## A ConfigMap-only change updates the stored object but not a mounted file the
## running pod already opened, so the restart is part of the operation rather than
## a separate step someone has to remember.
switchyard-prod-deploy: switchyard-prod-config prod-apply-guard
	$(KUBECTL) apply $(foreach m,$(SWITCHYARD_PROD_MANIFESTS),-f $(m))
	$(KUBECTL) -n $(NAMESPACE) rollout restart deployment/$(SWITCHYARD_PROD_DEPLOYMENT)
	$(KUBECTL) -n $(NAMESPACE) rollout status deployment/$(SWITCHYARD_PROD_DEPLOYMENT) --timeout=$(ROLLOUT_TIMEOUT)

## Roll back the prod router to a previously validated image without editing
## the manifest: SWITCHYARD_PROD_ROLLBACK_IMAGE=<repository:tag@sha256:digest>.
## The manifest keeps its pin, so this is a live rollback, not a source change.
switchyard-prod-rollback: prod-apply-guard
	@[ -n "$(SWITCHYARD_PROD_ROLLBACK_IMAGE)" ] || { echo "set SWITCHYARD_PROD_ROLLBACK_IMAGE=<image:tag@sha256:digest>" >&2; exit 1; }
	@case "$(SWITCHYARD_PROD_ROLLBACK_IMAGE)" in *@sha256:*) ;; *) echo "rollback image must include @sha256:<digest>" >&2; exit 1;; esac
	@echo "Rolling back $(SWITCHYARD_PROD_DEPLOYMENT) to $(SWITCHYARD_PROD_ROLLBACK_IMAGE)"
	$(KUBECTL) -n $(NAMESPACE) set image deployment/$(SWITCHYARD_PROD_DEPLOYMENT) \
		switchyard=$(SWITCHYARD_PROD_ROLLBACK_IMAGE)
	$(KUBECTL) -n $(NAMESPACE) rollout status deployment/$(SWITCHYARD_PROD_DEPLOYMENT) --timeout=$(ROLLOUT_TIMEOUT)

## Remove the prod router objects. The registered model row is separate so the
## two can be reversed independently; see switchyard-prod-model-unregister.
switchyard-prod-uninstall: prod-apply-guard
	-$(KUBECTL) delete -f $(SWITCHYARD_PROD_MANIFESTS) --ignore-not-found

## Print what the prod router is actually serving right now.
switchyard-prod-status:
	$(KUBECTL) -n $(NAMESPACE) get deployment,service,configmap,networkpolicy \
		-l app=$(SWITCHYARD_PROD_DEPLOYMENT) -o wide

## Register the Switchyard route group (`adeo/auto`) on the prod gateway.
## Idempotent: the gateway matches on model_name, so a second call updates the
## existing deployment instead of adding a duplicate route.
## Set SWITCHYARD_PROD_MODEL_REPLACE=1 to rewrite a row whose params differ.
switchyard-prod-model-register: prod-apply-guard
	$(LAYER_PYTHON) scripts/register_switchyard_dev_model.py --prod --base https://litellm.ecouncil.ae \
		$(if $(SWITCHYARD_PROD_MODEL_REPLACE),--replace,)

## Remove the Switchyard model registration, leaving the router running.
switchyard-prod-model-unregister: prod-apply-guard
	$(LAYER_PYTHON) scripts/register_switchyard_dev_model.py --prod --base https://litellm.ecouncil.ae --delete

## Everything prod: config, controller, gateway overlay, ServiceMonitor.
deploy: prod-apply-guard prod-controller prod-gateway

## Everything dev: config, controller, gateway overlay, exclusion list.
deploy-dev: dev-controller dev-gateway

## Build the ConfigMap that carries the service-account provisioner script.
## Both cluster Jobs mount it, so the script lives in exactly one place.
oicm-sa-config:
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl -n adeo-litellm \
		create configmap oicm-service-account-provisioner \
		--from-file=provision_keycloak_service_account.py=deploy/oicm/provision_keycloak_service_account.py \
		--dry-run=client -o yaml | \
		KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl apply -f -

## Provision the Al Ain OICM service account and verify it end to end.
## Run oicm-sa-secrets first, which creates the two Secrets it mounts.
oicm-sa-provision: oicm-sa-config
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl apply -f deploy/oicm/provision-alain.yaml
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl -n adeo-litellm delete job provision-oicm-sa-alain --ignore-not-found
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl apply -f deploy/oicm/provision-alain.yaml
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl -n adeo-litellm wait --for=condition=Complete job/provision-oicm-sa-alain --timeout=180s
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl -n adeo-litellm logs job/provision-oicm-sa-alain

## Provision the Abu Dhabi OICM service account and verify it end to end.
## Runs in Al Ain, because that is where the controller consuming the credential
## lives and where the clusterset names to Abu Dhabi resolve (pods on
## adeo-gpu-03). Run `make oicm-sa-secrets CLUSTER=abudhabi` first.
oicm-sa-provision-abudhabi: oicm-sa-config
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl -n adeo-litellm delete job provision-oicm-sa-abudhabi --ignore-not-found
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl apply -f deploy/oicm/provision-abudhabi.yaml
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl -n adeo-litellm wait --for=condition=Complete job/provision-oicm-sa-abudhabi --timeout=180s
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl -n adeo-litellm logs job/provision-oicm-sa-abudhabi

## Generate the two Secrets the provisioning Jobs mount. Rotates the service
## account password, so follow with the matching provisioning target.
oicm-sa-secrets:
	scripts/make_service_account_secrets.sh $${CLUSTER:-alain}

## Remove built images from local storage
clean:
	podman rmi $(DISCOVERY_IMG):$(TAG) 2>/dev/null || true
	podman rmi $(LITELLM_HARBOR_IMG):$(LITELLM_LEGACY_TAG) 2>/dev/null || true

## Delete regenerable build artifacts. These are all git-ignored and total
## several hundred MB, mostly the client-distribution mirror staging. Nothing
## here is needed to build, deploy, or run; each is recreated on demand by the
## command named beside it. Leaves the venvs alone, since litellm-local-run
## uses .venv.
clean-artifacts:
	@echo "Removing regenerable build artifacts"
	rm -rf examples/client-distribution/.staging   # examples/client-distribution/sync-mirror.sh
	rm -rf site .venv-docs                          # make docs
	rm -rf .mypy_cache                              # type checker
	@echo "Remaining on disk:"; du -sh . 2>/dev/null

## Build the LiteLLM source image (with the enterprise dev override) from the
## upstream Dockerfile at the repo root. Tag is the sanitized git branch name,
## e.g. jya0-v1.89.3. Override with: make litellm-src-build LITELLM_SRC_TAG=foo
## SOURCE_DATE_EPOCH pins every layer tar's file mtimes to one value, so a
## rebuild after a one-line change re-digests ONLY the layers whose content
## actually changed. Without it, uv's reinstall + COPY parent dirs stamp fresh
## mtimes into unchanged layers and the registry push re-uploads ~700MB.
## Any fixed value works; the pin is what matters, not the date.
SOURCE_DATE_EPOCH ?= 1700000000

# Content hash of the native (Rust) build inputs, used as the cargo cache id.
# Defaults to `nocache` (which clears the cache) if the hash cannot be computed,
# so a broken hash can never make two different Rust trees share one cache.
RUST_CACHE_KEY = $(or $(shell python3 scripts/rust_cache_key.py),nocache)

litellm-src-build:
	@echo "Building $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_TAG)"
	podman build \
		$(LITELLM_SRC_BUILD_ARGS) \
		--build-arg RUST_CACHE_KEY=$(RUST_CACHE_KEY) \
		--timestamp $(SOURCE_DATE_EPOCH) \
		--tag $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_TAG) \
		--file $(LITELLM_DOCKERFILE) \
		$(LITELLM_SRC_DIR)
	@echo "Built $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_TAG)"

## List the channel tags the push targets use for the current branch. Run this
## to see exactly which tags a push will move before pushing.
litellm-src-channel-tags:
	@echo "build:   $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_TAG)   (local only, never pushed)"
	@echo "dev:     $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_DEV_CHANNEL_TAG)   (mutable)"
	@echo "prod:    $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_PROD_CHANNEL_TAG)   (pinned + digest)"

## Push the freshly built image to the DEV channel tag. The bare branch tag is
## never published: pushing it would move bytes that prod might still name, so
## every push target names its channel explicitly.
litellm-src-push-dev:
	@echo "Publishing $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_DEV_CHANNEL_TAG) (dev channel)"
	podman tag $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_TAG) $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_DEV_CHANNEL_TAG)
	podman push --tls-verify=false $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_DEV_CHANNEL_TAG)
	@echo "Pushed $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_DEV_CHANNEL_TAG)"

## Push the freshly built image to the PROD channel tag. The digest pin in the
## prod overlay is resolved AFTER this push; run litellm-src-pin-prod next.
litellm-src-push-prod:
	@echo "Publishing $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_PROD_CHANNEL_TAG) (prod channel)"
	podman tag $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_TAG) $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_PROD_CHANNEL_TAG)
	podman push --tls-verify=false $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_PROD_CHANNEL_TAG)
	@echo "Pushed $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_PROD_CHANNEL_TAG)"

## Build, then publish to the DEV channel. What `litellm-src-build-push` used
## to do, minus the bare branch tag.
litellm-src-build-push-dev: litellm-src-build litellm-src-push-dev

## Build, then publish to the PROD channel. Pin and roll out separately.
litellm-src-build-push-prod: litellm-src-build litellm-src-push-prod

## Point the base gateway manifest, which the dev overlay builds on, and the
## dev-only collector sidecar image at the dev channel tag. No cluster access.
litellm-src-pin-dev:
	@echo "Pinning $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_DEV_CHANNEL_TAG) in $(GATEWAY_MANIFEST) and $(GATEWAY_DEV_MANIFEST)"
	$(call pin_image,$(LITELLM_SRC_HARBOR_IMG),$(LITELLM_SRC_DEV_CHANNEL_TAG),$(GATEWAY_MANIFEST) $(GATEWAY_DEV_MANIFEST))

## Pin the prod overlay at the prod channel tag plus its registry manifest
## digest. No cluster access; roll out with litellm-src-deploy-prod or
## prod-gateway plus a restart.
##
## Prod does NOT use the base tag: the base names the mutable dev channel tag.
## This writes `litellm-src:$(LITELLM_SRC_PROD_CHANNEL_TAG)@sha256:<manifest
## digest>` into overlays/prod/gateway/deployment.yaml. The digest is the
## registry's Docker-Content-Digest, which is what a runtime resolves. A tag
## without the digest, or a digest taken from `podman image inspect` (the
## config blob), is what produced ImagePullBackOff on prod.
litellm-src-pin-prod:
	@echo "Pinning $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_PROD_CHANNEL_TAG) + manifest digest in $(GATEWAY_PROD_MANIFEST)"
	$(call pin_prod_image_with_digest,$(LITELLM_SRC_HARBOR_IMG),$(LITELLM_SRC_PROD_CHANNEL_TAG),$(GATEWAY_PROD_MANIFEST))

## Publish to the prod channel, then pin the prod overlay at it. Run after
## litellm-src-build. Does not touch the cluster.
litellm-src-release-prod-image: litellm-src-build-push-prod litellm-src-pin-prod
	@echo "Prod overlay pinned at $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_PROD_CHANNEL_TAG). Roll out with make litellm-src-deploy-prod."

## Apply the prod gateway overlay plus ServiceMonitor, then restart the prod
## Deployment so it pulls the pinned image.
litellm-src-deploy-prod: prod-apply-guard prod-gateway-scoped
	@echo "Restarting $(GATEWAY_DEPLOYMENT_PROD) to pull the pinned image"
	$(call rollout,$(GATEWAY_DEPLOYMENT_PROD))
	@echo "Deployed $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_PROD_CHANNEL_TAG) to prod."

## Build, publish, pin, and roll the prod gateway out.
## e.g. make litellm-src-release-prod  (on branch jya0-v1.95.0 -> tag jya0-v1.95.0-prod)
litellm-src-release-prod: litellm-src-build-push-prod litellm-src-pin-prod litellm-src-deploy-prod

## Apply the dev gateway overlay, then move it to the pinned image.
litellm-src-deploy-dev: litellm-src-pin-dev dev-gateway-scoped
	@echo "Restarting $(GATEWAY_DEPLOYMENT_DEV) to pull the freshly tagged image"
	$(call rollout,$(GATEWAY_DEPLOYMENT_DEV))
	@echo "Deployed $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_DEV_CHANNEL_TAG) to dev. Prod overlay untouched."

## Build, push, then roll the DEV gateway out.
##
## Dev and prod publish to and run from separate channel tags, so a dev
## rebuild cannot touch the bytes prod names; prod only moves when its own
## -prod targets are run.
litellm-src-release-dev: litellm-src-build-push-dev litellm-src-deploy-dev

## Build the MkDocs documentation site. Requires the docs venv (see
## requirements-docs.txt). Used by the rotation runbook in docs/operations/credentials.md
## to re-inject the current master key into the built docs.
docs:
	python3 -m venv .venv-docs 2>/dev/null; \
	.venv-docs/bin/pip install -q -r requirements-docs.txt; \
	.venv-docs/bin/mkdocs build

## Create the litellm-logo ConfigMap from the optimized logo and favicon files
litellm-logo: prod-apply-guard
	@echo "Creating litellm-logo ConfigMap"
	KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} \
		kubectl create configmap litellm-logo -n adeo-litellm \
		--from-file=adeo-ai-gateway.jpg=decor/adeo-ai-gateway.jpg \
		--from-file=favicon.png=decor/favicon.png \
		--dry-run=client -o yaml | \
		KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl apply -f -

## Run LiteLLM proxy from the local venv (no Docker). Uses config/local_dev.yaml
## which has no DB/Redis deps so it starts instantly. The proxy serves the
## packaged UI bundle at http://localhost:4000/ui/. Use this to test backend
## changes or the built UI. Override the config with:
##   make litellm-local-run LITELLM_LOCAL_CONFIG=../litellm/proxy/dev_config.yaml
litellm-local-run:
	@if [ ! -x "$(LITELLM_SRC_DIR)/$(LITELLM_VENV_BIN)/litellm" ]; then \
		echo "LiteLLM not found in $(LITELLM_SRC_DIR)/$(LITELLM_VENV_BIN). Run: cd $(LITELLM_SRC_DIR) && uv sync --extra proxy && uv pip install -e ."; \
		exit 1; \
	fi
	@echo "Starting LiteLLM proxy on port $(LITELLM_LOCAL_PORT) with $(LITELLM_LOCAL_CONFIG)"
	@echo "UI: http://localhost:$(LITELLM_LOCAL_PORT)/ui/"
	@echo "API: http://localhost:$(LITELLM_LOCAL_PORT)/v1/models"
	@echo "Master key: $(MASTER_KEY)"
	cd $(LITELLM_SRC_DIR) && PYTHONPATH=$(CURDIR) LITELLM_MODE=PRODUCTION LITELLM_MASTER_KEY=$(MASTER_KEY) env -u DATABASE_URL $(LITELLM_VENV_BIN)/litellm \
		--config $(CURDIR)/$(LITELLM_LOCAL_CONFIG) \
		--port $(LITELLM_LOCAL_PORT) \
		--detailed_debug

## Run LiteLLM against the port-forwarded cluster datasources (Postgres/Redis/
## Prometheus). Start the forwards first (one terminal):
##   make port-forward-datasources
## then run this (another terminal). Uses config/local_datasource.yaml + the
## env values in .env.datasource (copy from .env.datasource.example). See
## docs/operations/runbooks/DATASOURCE-LOCAL-VALIDATION.md for the full runbook.
litellm-local-datasource:
	@if [ ! -f "$(CURDIR)/.env.datasource" ]; then \
		echo "Missing $(CURDIR)/.env.datasource. Copy from .env.datasource.example and fill in secrets."; \
		exit 1; \
	fi
	@if [ ! -x "$(LITELLM_SRC_DIR)/$(LITELLM_VENV_BIN)/litellm" ]; then \
		echo "LiteLLM not found in $(LITELLM_SRC_DIR)/$(LITELLM_VENV_BIN). Run: cd $(LITELLM_SRC_DIR) && uv sync --extra proxy && uv pip install -e ."; \
		exit 1; \
	fi
	@echo "Starting LiteLLM proxy against forwarded datasources on port $(LITELLM_LOCAL_PORT)"
	@echo "UI: http://localhost:$(LITELLM_LOCAL_PORT)/ui/"
	@echo "API: http://localhost:$(LITELLM_LOCAL_PORT)/v1/models"
	cd $(LITELLM_SRC_DIR) && export LITELLM_MASTER_KEY=$(MASTER_KEY) && set -a && . $(CURDIR)/.env.datasource && set +a && \
		PATH="$(LITELLM_SRC_DIR)/$(LITELLM_VENV_BIN):$$PATH" $(LITELLM_VENV_BIN)/litellm \
		--config $(CURDIR)/config/local_datasource.yaml \
		--port $(LITELLM_LOCAL_PORT) \
		--detailed_debug

## Port-forward the cluster datasources for local validation (Postgres/Redis/
## Prometheus). Runs in the foreground; Ctrl+C to stop. See
## docs/operations/runbooks/DATASOURCE-LOCAL-VALIDATION.md.
port-forward-datasources:
	./scripts/port-forward-datasources.sh --validate

## Run the built Docker image locally with podman. Mounts the local config and
## hooks directory so changes are picked up without rebuilding. The UI is the
## one baked into the image (from the last `make litellm-src-build`). Use this
## to test the full image including the UI build before pushing.
## Override the tag with: make litellm-local-docker LITELLM_SRC_TAG=foo
litellm-local-docker:
	@echo "Running $(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_TAG) on port $(LITELLM_LOCAL_PORT)"
	@echo "UI: http://localhost:$(LITELLM_LOCAL_PORT)/ui/"
	@echo "API: http://localhost:$(LITELLM_LOCAL_PORT)/v1/models"
	@echo "Master key: $(MASTER_KEY)"
	@echo "Config: $(CURDIR)/$(LITELLM_LOCAL_CONFIG)"
	podman run --rm -it \
		--name litellm-local \
		-p $(LITELLM_LOCAL_PORT):4000 \
		-v $(CURDIR)/$(LITELLM_LOCAL_CONFIG):/app/config.yaml:Z \
		-v $(CURDIR)/hooks:/app/litellm_hooks:Z \
		-e STORE_MODEL_IN_DB=true \
		-e LITELLM_MASTER_KEY=$(MASTER_KEY) \
		$(LITELLM_SRC_HARBOR_IMG):$(LITELLM_SRC_TAG) \
		--config /app/config.yaml \
		--port 4000 \
		--detailed_debug

## Run the UI dev server with hot reload (Next.js dev mode). Points at a local
## proxy running on port 4000. Start the proxy first with `make litellm-local-run`
## or `make litellm-local-docker`, then run this in a second terminal.
## UI: http://localhost:3000/ui/
litellm-ui-dev:
	@if [ ! -d "$(LITELLM_UI_DIR)/node_modules" ]; then \
		echo "node_modules not found. Run: cd $(LITELLM_UI_DIR) && npm ci"; \
		exit 1; \
	fi
	@echo "Starting UI dev server on port 3000 (proxy at localhost:$(LITELLM_LOCAL_PORT))"
	@echo "UI: http://localhost:3000/ui/"
	cd $(LITELLM_UI_DIR) && \
		NEXT_PUBLIC_BASE_URL="http://localhost:$(LITELLM_LOCAL_PORT)" \
		npm run dev

## Stop a locally-running Docker LiteLLM container (started by litellm-local-docker)
litellm-local-stop:
	-podman rm -f litellm-local 2>/dev/null || true

# ---------------------------------------------------------------------------
# Smoke tests: live post-merge behavior checks against a DEPLOYED gateway.
#
# Run after a merge to confirm documented behaviors survived. Point at a target
# with BASE/KEY. Defaults to the dev gateway port-forward:
#   kubectl -n adeo-litellm port-forward deploy/litellm-proxy-dev 14001:4000 &
#   make smoke-fast
# Prod:  make smoke-fast BASE=https://litellm.ecouncil.ae
#
# Tier A (contract) needs only the master key (auto-derived from the manifest).
# Tier B (model_contract) and the scoped-key auth tests need a scoped key:
#   export KEY=sk-...
#
# `smoke-leaks-mutate` is the only target that writes live router state. It
# restores what it changes, but it is excluded from `smoke` and `smoke-leaks`
# on purpose: never point it at prod without reading the test first.
# ---------------------------------------------------------------------------
SMOKE_RUNNER := $(CURDIR)/scripts/run_smoke.sh
OASDIFF_BIN ?= $(HOME)/.local/bin/oasdiff
SCHEMATHESIS_RUN := uv tool run --from schemathesis==4.36.4 schemathesis
OPENAPI_BASE ?= $(BASE)
OPENAPI_SPEC ?= /tmp/litellm-openapi.json

smoke-fast:
	BASE=$(BASE) MASTER_KEY=$(MASTER_KEY) KEY=$(KEY) $(SMOKE_RUNNER) -m "contract and not mutating"

smoke-models:
	BASE=$(BASE) MASTER_KEY=$(MASTER_KEY) KEY=$(KEY) $(SMOKE_RUNNER) -m "(contract or model_contract or compute_contract) and not mutating"

smoke-matrix:
	BASE=$(BASE) MASTER_KEY=$(MASTER_KEY) KEY=$(KEY) $(SMOKE_RUNNER) -m "(model_contract or compute_contract) and not mutating"

smoke-compute:
	BASE=$(BASE) MASTER_KEY=$(MASTER_KEY) KEY=$(KEY) $(SMOKE_RUNNER) -m "compute_contract and not mutating"

smoke-leaks:
	BASE=$(BASE) MASTER_KEY=$(MASTER_KEY) KEY=$(KEY) $(SMOKE_RUNNER) -m "soak and not mutating"

smoke-leaks-mutate:
	BASE=$(BASE) MASTER_KEY=$(MASTER_KEY) KEY=$(KEY) $(SMOKE_RUNNER) -m "soak and mutating"

smoke:
	BASE=$(BASE) MASTER_KEY=$(MASTER_KEY) KEY=$(KEY) $(SMOKE_RUNNER) -m "not mutating"

# Full post-commit dev verification: builds/rolls the gateway, checks the built
# image's frozen imports, rebuilds the broker when its base image changed, runs
# the complete model/feature matrix, verifies prod stayed untouched, and writes
# ../.git/upstream-merge-verification.json for upstream_merge.py to consume.
merge-verify-dev:
	$(REPO_PYTHON) $(LITELLM_SRC_DIR)/scripts/merge_dev_verify.py --repo $(LITELLM_SRC_DIR)

merge-openapi-snapshot:
	curl -fsS -H "Authorization: Bearer $(MASTER_KEY)" $(OPENAPI_BASE)/openapi.json -o $(OPENAPI_SPEC)

merge-openapi-diff:
	@test -n "$(BASE_SPEC)" -a -n "$(HEAD_SPEC)" || { echo "set BASE_SPEC and HEAD_SPEC"; exit 2; }
	$(OASDIFF_BIN) breaking $(BASE_SPEC) $(HEAD_SPEC) --fail-on ERR

# Deterministic, read-only Schemathesis pass over the safe GET metadata routes.
# This complements the explicit per-model matrix; it does not replace it.
smoke-openapi:
	$(SCHEMATHESIS_RUN) run $(OPENAPI_SPEC) -u $(OPENAPI_BASE) \
		-H "Authorization: Bearer $(MASTER_KEY)" \
		--generation-deterministic --seed 20261221 \
		--phases examples,coverage --checks not_a_server_error \
		--include-path-regex '^/(health/liveness|v1/models|model/info)$$' \
		-n 5 --workers 1 --suppress-health-check all --request-timeout 10 --warnings off

merge-tools-check:
	@for tool in oasdiff mergiraf; do \
		command -v $$tool >/dev/null 2>&1 || { echo "missing $$tool; run scripts/install_merge_tools.sh"; exit 1; }; \
	done
	uv tool run --from deptry==0.25.1 deptry --version
	uv tool run --from schemathesis==4.36.4 schemathesis --version
