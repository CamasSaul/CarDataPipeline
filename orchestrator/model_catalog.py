"""Load and validate the make-to-model catalog used by normalization."""

import json
from pathlib import Path
from typing import Dict, List, Optional, Union


DEFAULT_MODEL_CATALOG_PATH = (
    Path(__file__).resolve().parent / "normalization_data" / "models_catalog.json"
)


def load_model_catalog(
    catalog_path: Optional[Union[str, Path]] = None,
) -> Dict[str, List[str]]:
    """Load the JSON make-to-model catalog, independent of the working directory."""
    path = Path(catalog_path) if catalog_path is not None else DEFAULT_MODEL_CATALOG_PATH
    try:
        with path.open(encoding="utf-8") as catalog_file:
            catalog = json.load(catalog_file)
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Unable to load model catalog from {path}: {error}") from error

    if not isinstance(catalog, dict) or not catalog:
        raise ValueError(f"Model catalog at {path} must be a non-empty JSON object")

    validated: Dict[str, List[str]] = {}
    for make, models in catalog.items():
        if not isinstance(make, str) or not make.strip():
            raise ValueError(f"Model catalog at {path} contains an invalid make")
        if not isinstance(models, list) or not models:
            raise ValueError(f"Model catalog entry '{make}' must contain a non-empty list")
        if any(not isinstance(model, str) or not model.strip() for model in models):
            raise ValueError(f"Model catalog entry '{make}' contains an invalid model")
        validated[make.strip()] = [model.strip() for model in models]

    return validated