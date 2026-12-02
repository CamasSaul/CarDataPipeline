"""Deterministic cleanup and candidate matching for extracted car fields."""

import json
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union


DEFAULT_GENERAL_NORMALIZATION_PATH = (
    Path(__file__).resolve().parent
    / "normalization_data"
    / "general_normalization.json"
)
TEXT_FIELDS = {
    "make",
    "model",
    "trim",
    "body_type",
    "fuel_type",
    "transmission",
    "color",
    "location",
}


def normalize_key(value: Any) -> str:
    """Convert a value to an accent-free, alphanumeric comparison key."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def load_general_normalization_rules(
    rules_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Load and validate canonical values and aliases for general car fields."""
    path = Path(rules_path) if rules_path is not None else DEFAULT_GENERAL_NORMALIZATION_PATH
    try:
        with path.open(encoding="utf-8") as rules_file:
            raw_rules = json.load(rules_file)
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Unable to load normalization rules from {path}: {error}") from error

    if not isinstance(raw_rules, dict) or not raw_rules:
        raise ValueError(f"Normalization rules at {path} must be a non-empty JSON object")

    validated: Dict[str, Dict[str, Any]] = {}
    for field, rules in raw_rules.items():
        if not isinstance(field, str) or not isinstance(rules, dict):
            raise ValueError(f"Normalization rules at {path} contain an invalid field")
        values = rules.get("valid")
        if not isinstance(values, list) or not values:
            raise ValueError(f"Normalization field '{field}' must have a non-empty valid list")
        if any(
            not isinstance(value, str)
            or re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", value) is None
            for value in values
        ):
            raise ValueError(
                f"Normalization field '{field}' values must be lowercase ASCII snake_case"
            )

        aliases = rules.get("aliases", {})
        if not isinstance(aliases, dict) or any(
            not isinstance(alias, str)
            or not alias.strip()
            or not isinstance(canonical, str)
            or canonical not in values
            for alias, canonical in aliases.items()
        ):
            raise ValueError(f"Normalization field '{field}' contains invalid aliases")

        validated[field] = {"valid": list(values), "aliases": dict(aliases)}

    return validated


def merge_normalization_rules(
    database_rules: Dict[str, Any],
    general_rules: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Use JSON rules for configured fields and retain other database rules."""
    merged = {
        field: rules
        for field, rules in database_rules.items()
        if field not in {"make", "model", *general_rules}
    }
    merged.update(general_rules)
    return merged


def normalize_text_fields(data: Dict[str, Any]) -> Dict[str, Any]:
    """Convert normalized text fields to lowercase ASCII snake_case values."""
    normalized = dict(data)
    for field in TEXT_FIELDS:
        value = normalized.get(field)
        if not isinstance(value, str):
            continue
        ascii_value = unicodedata.normalize("NFKD", value)
        ascii_value = "".join(
            character for character in ascii_value if not unicodedata.combining(character)
        )
        ascii_value = ascii_value.encode("ascii", "ignore").decode("ascii").casefold()
        normalized_value = re.sub(r"[^a-z0-9]+", "_", ascii_value).strip("_")
        normalized[field] = normalized_value or None
    return normalized


def clean_extracted_data(raw_data: Dict[str, Any]) -> Dict[str, Any]:
    """Trim extracted strings and normalize basic numeric fields."""
    cleaned = dict(raw_data)
    for field, value in cleaned.items():
        if not isinstance(value, str):
            continue
        value = " ".join(value.split())
        if field in {"year", "price", "mileage"} and value:
            if field == "year":
                match = re.search(r"\b(?:19|20)\d{2}\b", value)
                cleaned[field] = int(match.group()) if match else None
            else:
                digits = re.sub(r"\D", "", value)
                cleaned[field] = int(digits) if digits else None
        else:
            cleaned[field] = value or None
    return cleaned


def classify_normalized_data(data: Dict[str, Any]) -> Dict[str, Any]:
    """Classify required-field and price omissions before cloud publication."""
    missing_required = []
    for field in ("model", "year"):
        value = data.get(field)
        if value is None or str(value).strip().casefold() in {
            "",
            "no especificado",
            "no_especificado",
            "unspecified",
            "not_specified",
            "unknown",
            "none",
            "null",
        }:
            missing_required.append(field)
    if missing_required:
        return {
            "status": "invalid",
            "reason": "Missing required normalized fields: " + ", ".join(missing_required),
        }

    price = data.get("price")
    if price is None or str(price).strip().casefold() in {
        "",
        "no especificado",
        "no_especificado",
        "unspecified",
        "not_specified",
        "unknown",
        "none",
        "null",
    }:
        return {
            "status": "skipped",
            "reason": "Price is missing or could not be normalized",
        }

    return {"status": "normalized", "reason": None}


def _field_candidates(rules: Dict[str, Any]) -> Tuple[Dict[str, str], Dict[str, str]]:
    candidates: Dict[str, str] = {}
    descriptions: Dict[str, str] = {}

    configured = rules.get("candidates", {})
    if isinstance(configured, dict):
        for value, description in configured.items():
            candidates[str(value)] = str(description or value)
    elif isinstance(configured, list):
        for value in configured:
            candidates[str(value)] = str(value)

    valid = rules.get("valid", [])
    if isinstance(valid, list):
        for value in valid:
            candidates.setdefault(str(value), str(value))

    configured_descriptions = rules.get("descriptions", {})
    if isinstance(configured_descriptions, dict):
        descriptions = {str(key): str(value) for key, value in configured_descriptions.items()}
    return candidates, descriptions


def _catalog_model_rules(
    model_catalog: Dict[str, List[str]],
    make_value: Any,
    make_matches: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Build model candidates for the matched make, or for plausible makes."""
    makes_by_key = {normalize_key(make): make for make in model_catalog}
    matched_make = makes_by_key.get(normalize_key(make_value))
    if matched_make:
        makes = [matched_make]
    elif make_value:
        makes = []
        for candidate in make_matches:
            make = makes_by_key.get(normalize_key(candidate.get("value")))
            if make and make not in makes:
                makes.append(make)
    else:
        makes = list(model_catalog)

    model_makes: Dict[str, List[str]] = {}
    for make in makes:
        for model in model_catalog.get(make, []):
            model_makes.setdefault(model, []).append(make)

    return {
        "candidates": {
            model: f"{model} (model of {', '.join(model_makes[model])})"
            for model in model_makes
        }
    }


def prepare_normalization(
    raw_data: Dict[str, Any],
    field_rules: Dict[str, Any],
    fuzzy_threshold: float = 0.93,
    candidate_threshold: float = 0.45,
    max_candidates: int = 5,
    model_catalog: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """Apply exact aliases and fuzzy matching, returning unresolved candidates for Kev."""
    cleaned = clean_extracted_data(raw_data)
    matches: Dict[str, List[Dict[str, Any]]] = {}
    uncertain_fields: List[str] = []
    resolved_fields: List[str] = []

    if model_catalog is None:
        ordered_rules = field_rules
    else:
        ordered_rules = {"make": {"valid": list(model_catalog)}}
        ordered_rules.update({
            field: rules
            for field, rules in field_rules.items()
            if field not in {"make", "model"}
        })
        ordered_rules["model"] = {}
    catalog_make_keys = (
        {normalize_key(make) for make in model_catalog}
        if model_catalog is not None
        else set()
    )

    for field, rules in ordered_rules.items():
        if field == "model" and model_catalog is not None:
            rules = _catalog_model_rules(
                model_catalog,
                cleaned.get("make"),
                matches.get("make", []),
            )
        if not isinstance(rules, dict):
            continue
        value = cleaned.get(field)
        key = normalize_key(value)
        if not key:
            continue

        candidates, descriptions = _field_candidates(rules)
        candidate_keys = {normalize_key(candidate): candidate for candidate in candidates}
        if key in candidate_keys:
            if (
                field == "model"
                and model_catalog is not None
                and normalize_key(cleaned.get("make")) not in catalog_make_keys
            ):
                candidate = candidate_keys[key]
                matches[field] = [{
                    "value": candidate,
                    "description": descriptions.get(candidate, candidates[candidate]),
                    "similarity": 1.0,
                }]
                continue
            cleaned[field] = candidate_keys[key]
            resolved_fields.append(field)
            continue

        aliases = rules.get("aliases", {})
        if isinstance(aliases, dict):
            alias_matches = {
                normalize_key(alias): canonical
                for alias, canonical in aliases.items()
            }
            if key in alias_matches:
                cleaned[field] = alias_matches[key]
                resolved_fields.append(field)
                continue

        scored = []
        for candidate in candidates:
            score = SequenceMatcher(None, key, normalize_key(candidate)).ratio()
            scored.append((score, candidate))
        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored:
            continue

        top_score, top_candidate = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else 0.0
        if top_score >= fuzzy_threshold and top_score - second_score >= 0.03:
            cleaned[field] = top_candidate
            resolved_fields.append(field)
            continue

        if top_score < candidate_threshold:
            uncertain_fields.append(field)

        matches[field] = [
            {
                "value": candidate,
                "description": descriptions.get(candidate, candidates[candidate]),
                "similarity": round(score, 4),
            }
            for score, candidate in scored[:max_candidates]
        ]

    return {
        "data": cleaned,
        "candidates": matches,
        "uncertain_fields": uncertain_fields,
        "resolved_fields": resolved_fields,
    }