"""Zigbee2MQTT link provider: the cached Z2M network map as LinkSnapshots,
one per Zigbee2MQTT instance (base topic).

A Z2M `networkmap` request makes every router answer over the air and can
take minutes on a large mesh (see zigbee_mesh.py), so this provider never
starts one from the periodic refresh. A periodic run only converts the
result zigbee_mesh.py already cached (from the panel's "Load mesh" or the
`refresh_zigbee_mesh` service); an explicit refresh scans only when nothing
has been cached yet.

The cache holds merged pairs, not the directed neighbour rows: each link
here is one pair, with `lqi_norm` the weaker scale-corrected reading and the
raw readings kept in `attrs`.

Several instances (#82): nodes are keyed by NWK, which is only unique within
one instance (every coordinator is 0x0000), so each instance is its own
network, `zigbee2mqtt/<base topic>`. A house with one instance keeps the
plain `zigbee2mqtt` network. An instance that failed its last scan keeps its
previous snapshot, with an error note, instead of disappearing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .common import NodeIndex, utc_now_iso
from .model import Link, LinkMetrics, LinkNode, LinkSnapshot, Role
from .zha import nwk_key

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

PROVIDER = "z2m"
NETWORK = "zigbee2mqtt"

_ROLE: dict[str, Role] = {
    "Coordinator": "coordinator",
    "Router": "router",
    "EndDevice": "end_device",
}


def network_name(base_topic: str, multiple: bool) -> str:
    """Snapshot network of one instance (see the module docstring)."""
    return f"{NETWORK}/{base_topic}" if multiple else NETWORK


def _iso(fetched_at: Any) -> str:
    if isinstance(fetched_at, (int, float)):
        from datetime import UTC, datetime

        return datetime.fromtimestamp(fetched_at, UTC).replace(microsecond=0).isoformat()
    return utc_now_iso()


def build_snapshots(
    scan: dict[str, Any],
    previous: dict[str, LinkSnapshot] | None = None,
    configured_topics: list[str] | None = None,
) -> list[LinkSnapshot]:
    """Convert zigbee_mesh.get_cached_instances()'s answer.

    `previous`: this provider's stored snapshots by network, re-used (with an
    error note) for an instance whose last scan failed. `configured_topics`:
    the base topics set now; when they differ from the scanned ones every
    snapshot says so, because the cache only changes with a new scan.
    """
    topics: list[str] = list(scan.get("base_topics") or [])
    instances: dict[str, Any] = scan.get("instances") or {}
    failed = set(scan.get("failed_topics") or [])
    multiple = len(topics) > 1
    captured_at = _iso(scan.get("fetched_at"))
    stale_note = (
        f"Zigbee2MQTT base topics changed since the last scan ({', '.join(topics)}); "
        "load the Zigbee mesh again to update."
        if configured_topics is not None and set(configured_topics) != set(topics)
        else None
    )

    # A device still in an old instance's database after moving shows up in
    # both. Where it has no links it is only that stale entry, so it is left
    # out there (it would otherwise read as an isolated router, twice), as
    # long as another instance has it with links, or else keeps it once.
    seen_in: dict[str, list[str]] = {}
    linked_in: dict[str, set[str]] = {}
    for topic in topics:
        instance = instances.get(topic) or {}
        for ieee in dict.fromkeys(n.get("ieee") for n in instance.get("nodes") or []):
            if ieee:
                seen_in.setdefault(ieee, []).append(topic)
        for pair in instance.get("links") or []:
            for end in ("source_ieee", "target_ieee"):
                if pair.get(end):
                    linked_in.setdefault(pair[end], set()).add(topic)
    drop: dict[str, set[str]] = {}
    for ieee, where in seen_in.items():
        if len(where) < 2:
            continue
        linked = linked_in.get(ieee, set())
        keep = linked or {where[0]}
        for topic in where:
            if topic not in keep:
                drop.setdefault(topic, set()).add(ieee)

    snapshots: list[LinkSnapshot] = []
    for topic in topics:
        network = network_name(topic, multiple)
        if topic in instances:
            snap = _build_one(instances[topic], network, captured_at, drop.get(topic))
        elif topic in failed:
            message = (
                f"{captured_at}: the Zigbee2MQTT scan of {topic!r} failed; "
                "see the Home Assistant log."
            )
            old = (previous or {}).get(network)
            # An empty snapshot is an earlier failure, not good data.
            if old is not None and old.nodes:
                snap = LinkSnapshot.from_dict(old.as_dict())
                snap.errors = [message + " Showing the last good data."]
            else:
                snap = LinkSnapshot(
                    layer="zigbee",
                    network=network,
                    provider=PROVIDER,
                    captured_at=captured_at,
                    errors=[message],
                )
        else:
            continue
        if stale_note:
            snap.errors = [*snap.errors, stale_note]
        snapshots.append(snap)
    return snapshots


def _build_one(
    instance: dict[str, Any],
    network: str,
    captured_at: str,
    drop: set[str] | None = None,
) -> LinkSnapshot:
    nodes = NodeIndex()
    key_by_ieee: dict[str, str] = {}
    ieee_by_key: dict[str, str] = {}
    role_by_key: dict[str, Role] = {}
    for node in instance.get("nodes") or []:
        ieee = node.get("ieee")
        key = nwk_key(node.get("nwk")) or ieee
        # Two database entries on one NWK (a stale device plus the one the
        # address was reassigned to) stay two nodes, keyed by IEEE.
        if key and ieee and ieee_by_key.get(key, ieee) != ieee:
            key = ieee
        if not key:
            continue
        if ieee:
            key_by_ieee[ieee] = key
            ieee_by_key[key] = ieee
        role = _ROLE.get(str(node.get("type")), "unknown")
        role_by_key[key] = role
        nodes.add(
            LinkNode(
                key=key,
                role=role,
                device_id=node.get("device_id"),
                name=node.get("friendly_name"),
                attrs={"ieee": ieee},
            )
        )

    links: list[Link] = []
    for pair in instance.get("links") or []:
        source = key_by_ieee.get(pair.get("source_ieee")) or pair.get("source_ieee")
        target = key_by_ieee.get(pair.get("target_ieee")) or pair.get("target_ieee")
        if not source or not target or source == target:
            continue
        for key, ieee in ((source, pair.get("source_ieee")), (target, pair.get("target_ieee"))):
            nodes.add(LinkNode(key=key, attrs={"ieee": ieee}))
        relationship = "sibling"
        if pair.get("parent_child"):
            # The merged pair keeps no direction; an end device's parent is
            # the other end (as spatial/links_adapter.py does). Written as
            # "target is the parent", which spatial/rf.py reads.
            relationship = "parent_child"
            if role_by_key.get(source) == "end_device":
                relationship = "parent"
            elif role_by_key.get(target) == "end_device":
                source, target, relationship = target, source, "parent"
        readings = list(pair.get("lqi_readings") or [])
        links.append(
            Link(
                source=source,
                target=target,
                kind="neighbor",
                metrics=LinkMetrics(
                    lqi=max(readings) if readings else None,
                    # An empty `lqi_readings` means only stale rows: no data.
                    lqi_norm=float(pair["lqi"]) if readings and pair.get("lqi") is not None else None,
                ),
                attrs={
                    "relationship": relationship,
                    "lqi_readings": readings,
                    "merged_pair": True,
                },
            )
        )

    linked = {key for link in links for key in (link.source, link.target)}
    kept = [
        node
        for node in nodes.values()
        if node.key in linked or (node.attrs or {}).get("ieee") not in (drop or set())
    ]
    return LinkSnapshot(
        layer="zigbee",
        network=network,
        provider=PROVIDER,
        captured_at=captured_at,
        nodes=kept,
        links=links,
    )


async def async_get_snapshots(
    hass: HomeAssistant, *, periodic: bool = False
) -> list[LinkSnapshot]:
    """One Z2M snapshot per instance, or none when Zigbee2MQTT isn't in use.

    `periodic=True` only reads the cache; otherwise a scan runs only if no
    map has been fetched since HA started.
    """
    from .. import zigbee_mesh

    # No Zigbee2MQTT devices in the registry: either ZHA runs the mesh, or
    # MQTT is used for something else. Asking for a network map then would
    # only wait out the full timeout for an answer that never comes.
    if not zigbee_mesh._build_ieee_to_device_id_map(hass):
        return []
    from .store import async_get_store

    store = async_get_store(hass)
    previous = {
        snap.network: snap
        for snap in (store.snapshots(layer="zigbee") if store else [])
        if snap.provider == PROVIDER
    }
    scan = None
    if "mqtt" in hass.config.components:
        if not periodic:
            await zigbee_mesh.async_get_network_map(hass, force_refresh=False)
        scan = zigbee_mesh.get_cached_instances(hass)
    if not scan:
        # Nothing scanned since HA started (the cache is in memory only), or
        # MQTT isn't up: keep the stored snapshots that hold data rather than
        # dropping them, with one note in place of their old ones.
        mqtt_down = "mqtt" not in hass.config.components
        kept = []
        for snap in previous.values():
            if not snap.nodes:
                continue
            copy = LinkSnapshot.from_dict(snap.as_dict())
            copy.errors = [
                f"MQTT is not loaded; showing Zigbee2MQTT data from {snap.captured_at}."
                if mqtt_down
                else "No Zigbee2MQTT scan since Home Assistant started; showing data "
                f"from {snap.captured_at}. Load the Zigbee mesh to update."
            ]
            kept.append(copy)
        return kept

    from ..storage import async_get_settings

    settings = await async_get_settings(hass)
    configured = zigbee_mesh._clean_base_topics(settings.get("zigbee_base_topics"))
    return build_snapshots(scan, previous, configured)
