import asyncio
import logging
from dataclasses import replace
from typing import Dict, FrozenSet, List, Optional

from aiohttp import web
from kubernetes import watch

from .config import (
    ENABLE_SUBMARINER_IMPORTS,
    HEALTH_PORT,
    IMPORT_NAMESPACES,
    MODEL_DEPLOYMENT_TYPE,
    NAMESPACE,
    SYNC_INTERVAL,
    WATCH_TIMEOUT,
    WORKLOAD_ID_LABEL,
    WORKLOAD_TYPE_LABEL,
)
from .exclusions import excluded, load_exclusions
from .fallbacks import FallbackReconciler
from .fallbacks.client import FallbackClient
from .litellm_client import LiteLLMClient
from .models import InferenceDeclaration, OicmModel, strip_source_prefix
from .pricing import PricingResolver, PricingSource, pricing_to_params
from .reconciler import SyncReconciler, _summaries_to_models
from .sources import ModelSource
from .sources.local_deployments import LocalDeploymentSource
from .sources.submariner_imports import SubmarinerImportSource
from .status_poller import StatusPoller
from .status_persister import StatusPersister
from .status_sources import build_status_sources

logger = logging.getLogger("oicm-discovery")


class DiscoveryController:
    def __init__(
        self,
        sources: List[ModelSource] | None = None,
        litellm: LiteLLMClient | None = None,
        status_poller: StatusPoller | None = None,
        exclusions: FrozenSet[str] | None = None,
    ):
        # Identities that must never be registered. Injected rather than read
        # from the environment here, so a test can pin the set without a file.
        self.exclusions = exclusions if exclusions is not None else load_exclusions()
        logger.info(
            "Namespace configuration: watch=%s imports=%s",
            NAMESPACE,
            ",".join(IMPORT_NAMESPACES),
        )

        if sources is not None:
            self.sources = sources
        else:
            # A bound-method reference, not a lambda: the lookup must read
            # `self.status_poller` at discovery time, not construction time,
            # because the poller is created below and injection order must
            # not constrain it.
            self.sources: List[ModelSource] = [
                LocalDeploymentSource(
                    task_lookup=self._declared_task,
                    declaration_lookup=self._deployment_declaration,
                )
            ]
            if ENABLE_SUBMARINER_IMPORTS:
                self.sources.append(
                    SubmarinerImportSource(
                        task_lookup=self._declared_task,
                        declaration_lookup=self._deployment_declaration,
                    )
                )
                logger.info("Submariner import source enabled")
            else:
                logger.info("Submariner import source disabled")

        self.local_source = self.sources[0]

        self.litellm = litellm or LiteLLMClient()
        self.pricing_source = PricingSource(
            base_url=self.litellm.base_url,
            headers=self.litellm.headers,
        )
        self.pricing_resolver = PricingResolver(self.pricing_source)
        self.reconciler = SyncReconciler(self.litellm, self.pricing_resolver)
        self.fallback_client = FallbackClient(
            base_url=self.litellm.base_url,
            headers=self.litellm.headers,
        )
        self.fallback_reconciler = FallbackReconciler(self.fallback_client)
        self.status_poller = status_poller or StatusPoller(
            build_status_sources(),
            persister=StatusPersister(self.litellm),
        )
        self._state: Dict[str, OicmModel] = {}
        self._reconcile_lock = asyncio.Lock()
        self._running = False

    async def start(self):
        logger.info("Starting OICM Discovery Controller")
        self._running = True
        self._runner = web.AppRunner(web.Application())
        self._runner.app.router.add_get("/health", self._health)
        self._runner.app.router.add_get("/status", self._status)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "0.0.0.0", HEALTH_PORT)
        await self._site.start()
        logger.info("Health server listening on :%s", HEALTH_PORT)
        # Prime the snapshots so the first reconcile already has OICM's view of
        # existence. Without this, a Stopped deployment would look deleted until
        # the first poll lands.
        if self.status_poller.enabled:
            await self.status_poller.refresh()
        await self.full_sync()
        await asyncio.gather(
            self._watch_loop(),
            self._periodic_resync(),
            self.status_poller.run(),
        )

    async def stop(self):
        self._running = False
        self.status_poller.stop()
        if hasattr(self, "_runner"):
            await self._runner.cleanup()
        for closeable in (self.litellm, self.pricing_source, self.fallback_client):
            await closeable.aclose()
        await self.status_poller.aclose()
        for source in self.sources:
            await source.aclose()
        logger.info("Stopped OICM Discovery Controller")

    async def _health(self, _request):
        return web.Response(text="ok")

    async def _status(self, _request):
        """Expose the latest polled status per workload as JSON.

        Read-only view for verifying that every deployment's status is visible
        without a LiteLLM round trip.
        """
        body = {
            workload_id: {
                "source": self.status_poller.source_of.get(workload_id),
                "cluster": snap.cluster,
                "namespace": snap.namespace,
                "source_status": snap.source_status.value if snap.source_status else None,
                "serving_available": snap.serving_available,
                "desired_replicas": snap.desired_replicas,
                "available_replicas": snap.available_replicas,
                "unavailable_replicas": snap.unavailable_replicas,
                "error_msg": snap.error_msg,
                "status_changed_at": snap.status_changed_at,
                "observed_at": snap.observed_at,
                "source_alive": self._source_alive(snap.cluster),
            }
            for workload_id, snap in self.status_poller.snapshots.items()
        }
        return web.json_response(body)

    def _source_alive(self, cluster: str) -> Optional[bool]:
        """Whether this source's last liveness report reached the gateway.

        The authoritative `checked_at` is the gateway's own (server-stamped),
        so the controller's view is only whether the last report succeeded.
        """
        if self.status_poller.persister is None:
            return None
        return self.status_poller.persister.checked_at.get(cluster)

    def _deployment_declaration(self, uuid: str) -> Optional[InferenceDeclaration]:
        """The operator's deploy-time declarations for a deployment, if polled.

        A plain lookup, not a fetch: the poll loop is the single writer of
        snapshots, and discovery reading them here joins two views the
        controller already owns (k8s evidence, OICM declaration). A brand-new
        deployment may not have been polled yet; None simply means the
        declaration tiers sit this discovery out and detection falls to the
        mounted surface.
        """
        snap = self.status_poller.snapshot(strip_source_prefix(uuid))
        if snap is None:
            return None
        return InferenceDeclaration(
            inference_task=snap.inference_task,
            model_server_name=snap.model_server_name,
            model_server_tag=snap.model_server_tag,
        )

    def _declared_task(self, uuid: str) -> Optional[str]:
        """OICM's declared inference task, derived from the full declaration.

        Kept as its own derivation so the existing tier-0 mode decision keeps
        its signature; the declaration lookup above is the single join point
        for every declared fact.
        """
        declaration = self._deployment_declaration(uuid)
        return declaration.inference_task if declaration else None

    async def full_sync(self):
        logger.info("Starting full sync...")

        k8s_discovered: Dict[str, OicmModel] = {}
        discovery_failed = False
        for source in self.sources:
            try:
                models = await source.discover()
                k8s_discovered.update(models)
                logger.info(
                    "Source %s: discovered %d models",
                    source.__class__.__name__,
                    len(models),
                )
            except Exception:
                # A source that could not be read has no opinion about which
                # deployments exist, so its absence must not be read as
                # deletion. Tracked below and folded into the delete guard.
                discovery_failed = True
                logger.exception("Source %s failed", source.__class__.__name__)

        # Drop excluded deployments before the plan is computed, so an already
        # registered one reads as deleted and is removed rather than kept as a
        # Stopped-style placeholder. Both halves of `desired` must be filtered:
        # the k8s records and the OICM snapshots are independent views of the
        # same deployment, and filtering only one leaves it registered.
        #
        # The OICM half is keyed off `excluded_keys` as well as its own fields,
        # because a summary carries only the uuid as a model id. Without this, a
        # running deployment excluded by served model id would drop out of the
        # k8s half but survive as an OICM placeholder.
        excluded_keys = {
            key
            for key, model in k8s_discovered.items()
            if excluded(model, self.exclusions)
        }
        discovered = {
            key: model
            for key, model in k8s_discovered.items()
            if key not in excluded_keys
        }

        async with self._reconcile_lock:
            try:
                litellm_by_key = await self.litellm.list_all_models_by_key()
            except Exception:
                # The registry's current contents are unknown, so there is no safe
                # plan to compute: every deployment would look unregistered and be
                # created a second time. Skip this cycle and let the next one try.
                logger.exception("Could not read the registered models; skipping this sync")
                return
            # Existence comes from the poller's latest snapshots, not from a fresh
            # fetch here. The poll loop is the single writer, so this reads the same
            # map the poller just produced instead of issuing a second identical
            # call and blocking the reconcile on OICM.
            oicm_models = {
                key: model
                for key, model in _summaries_to_models(self.status_poller.snapshots).items()
                if key not in excluded_keys and not excluded(model, self.exclusions)
            }

            plan = await self.reconciler.compute_plan(
                discovered,
                litellm_by_key,
                oicm_models,
                allow_deletes=not discovery_failed,
                failed_sources=self.status_poller.failed_sources,
                failed_clusters=self.status_poller.failed_clusters,
            )
            await self.reconciler.execute(plan)

            self._state = plan.new_state
            logger.info("Full sync complete: %d models registered", len(self._state))

        await self.fallback_reconciler.reconcile()

    async def _watch_loop(self):
        while self._running:
            try:
                await self._watch_once()
            except Exception as e:
                logger.error("Watch error: %s, reconnecting in 5s...", e)
                await asyncio.sleep(5)

    async def _watch_once(self):
        loop = asyncio.get_event_loop()

        def _do_watch():
            w = watch.Watch()
            events = []
            try:
                for event in w.stream(
                    self.local_source.apps_api.list_namespaced_deployment,
                    namespace=NAMESPACE,
                    label_selector=f"{WORKLOAD_TYPE_LABEL}={MODEL_DEPLOYMENT_TYPE}",
                    timeout_seconds=WATCH_TIMEOUT,
                ):
                    if not self._running:
                        break
                    events.append(event)
            finally:
                w.stop()
            return events

        events = await loop.run_in_executor(None, _do_watch)
        for event in events:
            if not self._running:
                break
            event_type = event["type"]
            dep = event["object"]
            uuid = dep.metadata.labels.get(WORKLOAD_ID_LABEL, "")
            if not uuid:
                continue
            logger.info("Watch event: %s deployment j-%s", event_type, uuid[:8])
            if event_type == "ADDED":
                await self._handle_add(uuid, dep)
            elif event_type == "DELETED":
                await self._handle_delete(uuid)
            elif event_type == "MODIFIED":
                await self._handle_modify(uuid, dep)

    async def _registered_models_for_add(
        self,
    ) -> Optional[Dict[str, List[dict]]]:
        """Return the gateway inventory, or None when it cannot be read.

        None must stay distinct from an empty map: treating an unreadable
        registry as "nothing is registered" would create duplicate rows.
        """
        try:
            return await self.litellm.list_all_models_by_key()
        except Exception:
            logger.exception(
                "Could not read the registered models; deferring watch add to full sync"
            )
            return None

    async def _handle_add(self, uuid: str, dep):
        if not self._running:
            return

        found = await self.local_source.discover_for_deployment(dep)
        if not found:
            logger.warning("No models discovered for j-%s", uuid[:8])
            return

        models = {
            key: model
            for key, model in found.items()
            if not excluded(model, self.exclusions)
        }
        if not models:
            logger.info(
                "Ignoring excluded deployment j-%s (%s)",
                uuid[:8],
                ", ".join(sorted(m.model_id for m in found.values())),
            )
            return

        serving = (dep.status.ready_replicas or 0) > 0
        async with self._reconcile_lock:
            needs_inventory = any(key not in self._state for key in models)
            registered = await self._registered_models_for_add() if needs_inventory else {}
            for key, discovered in models.items():
                model = discovered if serving else replace(discovered, serving=False)
                if key in self._state:
                    # A redeploy can reuse the uuid, so the k8s object is the real
                    # record and has to replace any non-serving placeholder from
                    # OICM rather than be skipped as a duplicate.
                    self._state[key] = model
                    continue
                if registered is None:
                    continue
                entries = registered.get(key)
                if entries:
                    existing_id = next(
                        (
                            entry.get("model_id")
                            for entry in entries
                            if entry.get("model_id")
                        ),
                        None,
                    )
                    self._state[key] = model
                    logger.info(
                        "Deployment j-%s already registered as litellm_id=%s; "
                        "skipping duplicate registration",
                        uuid[:8],
                        existing_id,
                    )
                    continue
                pricing = await self.pricing_resolver.resolve(model.model_id)
                inherited = pricing_to_params(pricing)
                litellm_id = await self.litellm.register_model(model, inherited)
                if litellm_id:
                    self._state[key] = model
                    if not serving:
                        # A new row starts routable, and the status poll may be up to
                        # one interval away, so pause it here to avoid a brief window
                        # where a non-serving deployment is selectable. OICM remains
                        # the authority: the next status write reconciles this.
                        await self.litellm.set_blocked(litellm_id, True)

    async def _handle_delete(self, uuid: str):
        """The k8s Deployment is gone. OICM decides whether the row goes.

        A k8s deletion is either a stop or a real delete, and only OICM can tell
        them apart: a Stopped deployment keeps its OICM record, a deleted one
        does not. Routing is left to the status poll, which owns `blocked`, and
        the next full sync removes the row only if OICM no longer lists it.
        """
        async with self._reconcile_lock:
            model = self._state.get(uuid)
            if model is None:
                logger.warning(
                    "Delete event for j-%s but no model in map; "
                    "full_sync will clean up on next cycle",
                    uuid[:8],
                )
                return

            if model.serving:
                self._state[uuid] = replace(
                    model, serving=False, ready_replicas=0, total_replicas=0
                )
        await self.fallback_reconciler.reconcile()

    async def _handle_modify(self, uuid: str, dep):
        ready = dep.status.ready_replicas or 0
        serving = ready > 0
        needs_add = False

        async with self._reconcile_lock:
            if uuid in self._state:
                # OicmModel is frozen; replace() is the only way to apply the
                # replica update. `blocked` is not touched here: the status poll
                # owns it from OICM's `serving_available`, and two writers of one
                # column would be two opinions about the same fact.
                previous = self._state[uuid]
                self._state[uuid] = replace(
                    previous,
                    ready_replicas=ready,
                    total_replicas=dep.status.replicas or 0,
                    serving=serving,
                )
            else:
                needs_add = True
        if needs_add:
            await self._handle_add(uuid, dep)

    async def _periodic_resync(self):
        while self._running:
            await asyncio.sleep(SYNC_INTERVAL)
            if self._running:
                try:
                    await self.full_sync()
                except Exception as e:
                    logger.error("Periodic resync failed: %s", e)
