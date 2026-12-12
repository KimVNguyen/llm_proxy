"""Unified model catalog builder and instance matching helpers."""

from dataclasses import dataclass

from llm_proxy.models import InstanceRecord, sanitize_model_name


@dataclass(frozen=True)
class ModelCatalogEntry:
    """A single enabled (instance, model) catalog entry with UI label and option ID."""

    instance: InstanceRecord
    model: str
    option_id: str
    label: str


def parse_model_selection(raw_model: str) -> tuple[str | None, str]:
    """Split optional 'instance::model' disambiguation into (instance_name, clean_model)."""
    raw = str(raw_model or "").strip()
    if "::" in raw:
        inst_part, model_part = raw.split("::", 1)
        return inst_part.strip() or None, sanitize_model_name(model_part)
    return None, sanitize_model_name(raw)


def build_model_catalog(
    instances: list[InstanceRecord],
    *,
    disambiguate_duplicates: bool = True,
) -> list[ModelCatalogEntry]:
    """Build deduplicated model options across enabled instances."""
    raw_entries: list[tuple[str, InstanceRecord]] = []
    model_counts: dict[str, int] = {}
    seen_pairs: set[tuple[str, str]] = set()
    for inst in instances:
        if not inst.enabled:
            continue
        for raw_m in dict.fromkeys([inst.model_name, *inst.models]):
            cleaned = sanitize_model_name(raw_m)
            if not cleaned:
                continue
            pair = (inst.instance_name, cleaned)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            raw_entries.append((cleaned, inst))
            model_counts[cleaned] = model_counts.get(cleaned, 0) + 1

    entries: list[ModelCatalogEntry] = []
    seen_ids: set[str] = set()
    for cleaned, inst in raw_entries:
        use_prefix = disambiguate_duplicates and model_counts[cleaned] > 1
        option_id = f"{inst.instance_name}::{cleaned}" if use_prefix else cleaned
        if not disambiguate_duplicates and option_id in seen_ids:
            continue
        seen_ids.add(option_id)
        entries.append(
            ModelCatalogEntry(
                instance=inst,
                model=cleaned,
                option_id=option_id,
                label=f"{cleaned} ({inst.node_name} / {inst.instance_name})",
            )
        )
    return entries


def select_instance_for_model(
    instances: list[InstanceRecord],
    model: str,
    node_llm_base_url: str,
) -> InstanceRecord | None:
    """Pick the matching enabled instance for a model or first enabled fallback."""
    enabled = [inst for inst in instances if inst.enabled]
    if not enabled:
        return None
    clean_model = sanitize_model_name(model)
    if clean_model:
        for inst in enabled:
            if inst.model_name == clean_model or clean_model in inst.models:
                return inst
        return None
    if not node_llm_base_url.strip():
        return enabled[0]
    return None
