"""Use Kev via Ollama to resolve ambiguous make and model candidates."""

import json
import logging
from datetime import date
from typing import Dict, Any, Optional, List

try:
    from .normalization import normalize_key
except ImportError:
    from normalization import normalize_key

logger = logging.getLogger(__name__)

KEV_FIELDS = {"make", "model"}


class JevClient:
    """Client for the Kev decision model via Ollama /v1/systemone endpoint."""

    def __init__(
        self,
        host: str = "localhost",
        port: int = 11434,
        model: str = "kev:0.8b-q8_0",
        timeout: int = 30,
    ):
        """
        Initialize the Jev client.

        Args:
            host: Ollama server hostname
            port: Ollama server port
            model: Kev model name
            timeout: Request timeout in seconds
        """
        self.base_url = f"http://{host}:{port}"
        self.model = model
        self.timeout = timeout
        self._validation_rules: Dict[str, Any] = {}
        self._questions: List[Dict[str, Any]] = []
        logger.info(
            f"JevClient initialized: {self.base_url}, model={model}, timeout={timeout}s"
        )

    def load_validation_rules(self, rules: Dict[str, Any]) -> None:
        """
        Load local validation rules for deterministic post-validation.

        Args:
            rules: Dict mapping field names to validation rules
        """
        self._validation_rules = rules
        self._build_questions()
        logger.info(
            f"Loaded validation rules for {len(rules)} fields: {list(rules.keys())}"
        )

    def _build_questions(self) -> None:
        """Leave questions empty until unresolved make/model candidates are available."""
        self._questions = []

    def pre_validate(self, raw_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Pre-validate raw data types and numeric ranges locally.

        Validates:
        - year: integer between 1900 and next calendar year
        - price: positive number
        - mileage: non-negative number

        Args:
            raw_data: Raw extraction data

        Returns:
            Copy of raw_data with invalid fields set to None
        """
        validated = dict(raw_data)

        # Validate year
        year = validated.get("year")
        if year is not None:
            try:
                year_int = int(year)
                if year_int < 1900 or year_int > date.today().year + 1:
                    logger.debug(f"Pre-validation: year {year_int} out of range, clearing")
                    validated["year"] = None
                else:
                    validated["year"] = year_int
            except (ValueError, TypeError):
                logger.debug(f"Pre-validation: year '{year}' is not a valid integer, clearing")
                validated["year"] = None

        # Validate price
        price = validated.get("price")
        if price is not None:
            try:
                price_val = float(price)
                if price_val <= 0:
                    logger.debug(f"Pre-validation: price {price_val} is not positive, clearing")
                    validated["price"] = None
                else:
                    validated["price"] = int(price_val)
            except (ValueError, TypeError):
                logger.debug(f"Pre-validation: price '{price}' is not a valid number, clearing")
                validated["price"] = None

        # Validate mileage
        mileage = validated.get("mileage")
        if mileage is not None:
            try:
                mileage_val = float(mileage)
                if mileage_val < 0:
                    logger.debug(f"Pre-validation: mileage {mileage_val} is negative, clearing")
                    validated["mileage"] = None
                else:
                    validated["mileage"] = int(mileage_val)
            except (ValueError, TypeError):
                logger.debug(
                    f"Pre-validation: mileage '{mileage}' is not a valid number, clearing"
                )
                validated["mileage"] = None

        return validated

    def post_validate(self, normalized_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Post-validate normalized data against configured local rules.

        If a field has validation rules, map aliases to canonical values and
        replace unsupported categorical values with the configured fallback.

        Args:
            normalized_data: Data normalized locally and, when needed, by Kev

        Returns:
            Data with post-validated fields
        """
        validated = dict(normalized_data)

        for field_name, rules in self._validation_rules.items():
            value = validated.get(field_name)
            if value is None or value == "":
                continue

            valid_values = rules.get("valid")
            if valid_values and isinstance(valid_values, list):
                value_key = normalize_key(value)
                canonical_values = {
                    normalize_key(candidate): candidate for candidate in valid_values
                }
                canonical_value = canonical_values.get(value_key)
                if canonical_value is None:
                    aliases = rules.get("aliases", {})
                    if isinstance(aliases, dict):
                        alias_values = {
                            normalize_key(alias): canonical
                            for alias, canonical in aliases.items()
                        }
                        canonical_value = alias_values.get(value_key)

                if canonical_value is not None:
                    validated[field_name] = canonical_value
                elif field_name not in {"trim", "location"}:
                    fallback = next(
                        (candidate for candidate in valid_values if candidate == "unspecified"),
                        None,
                    )
                    logger.debug(
                        f"Post-validation: {field_name}='{value}' is not a valid value, "
                        f"using {fallback!r}"
                    )
                    validated[field_name] = fallback

            elif field_name == "location":
                # Location: flexible validation - just ensure it's not empty
                if not value.strip():
                    validated[field_name] = "No especificado"

        return validated

    def normalize_car_data(
        self,
        raw_ollama_data: Dict[str, Any],
        raw_text: str = "",
        candidate_matches: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Ask Kev to resolve unresolved make/model candidates.

        If make and model were resolved locally, this method returns the
        deterministic result without making a request.

        Args:
            raw_ollama_data: Raw JSON dict from Ollama extraction

        Returns:
            Normalized dict with validated fields, or None if normalization fails
        """
        # Pre-validate types and ranges
        pre_validated = self.pre_validate(raw_ollama_data)
        candidate_matches = {
            field: candidates
            for field, candidates in (candidate_matches or {}).items()
            if field in KEV_FIELDS and candidates
        }
        if not candidate_matches:
            return self.post_validate(pre_validated)

        import requests

        context = self._build_context(pre_validated, raw_text, candidate_matches)

        # Convert questions list to dict format required by Kev API
        questions_dict = {q["name"]: dict(q) for q in self._questions}
        for field, candidates in candidate_matches.items():
            if not candidates:
                continue
            criteria = {
                candidate["value"]: candidate["description"]
                for candidate in candidates
            }
            criteria["__no_confident_match__"] = "No candidate can be selected with confidence"
            questions_dict[field] = {
                "name": field,
                "type": "choice",
                "instructions": (
                    f"Choose the candidate for {field} only when supported by the post. "
                    "Otherwise select __no_confident_match__."
                ),
                "criteria": criteria,
            }

        try:
            response = requests.post(
                f"{self.base_url}/v1/systemone",
                json={
                    "model": self.model,
                    "context": context,
                    "questions": questions_dict,
                },
                timeout=self.timeout,
            )

            if response.status_code != 200:
                logger.warning(
                    f"Kev returned status {response.status_code}: {response.text[:200]}"
                )
                return None

            result = response.json()
            normalized = self._apply_normalization(
                pre_validated, result, candidate_matches
            )

            # Apply configured local validation rules.
            return self.post_validate(normalized)

        except requests.ConnectionError as e:
            logger.error(f"Connection error to Kev/Ollama: {e}")
            return None
        except requests.Timeout as e:
            logger.error(f"Kev request timeout: {e}")
            return None
        except Exception as e:
            logger.error(f"Unexpected error calling Kev: {e}")
            return None

    def _build_context(
        self,
        raw_data: Dict[str, Any],
        raw_text: str = "",
        candidate_matches: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> str:
        """
        Build a context string for Kev from raw Ollama extraction data.

        Args:
            raw_data: Raw JSON dict from Ollama

        Returns:
            Formatted context string for Kev
        """
        parts = []
        make = raw_data.get("make")
        model = raw_data.get("model")
        year = raw_data.get("year")
        price = raw_data.get("price")
        fuel_type = raw_data.get("fuel_type")
        transmission = raw_data.get("transmission")
        body_type = raw_data.get("body_type")
        color = raw_data.get("color")
        mileage = raw_data.get("mileage")
        description = raw_data.get("description")

        if make:
            parts.append(f"Make: {make}")
        if model:
            parts.append(f"Model: {model}")
        if year:
            parts.append(f"Year: {year}")
        if price:
            parts.append(f"Price: {price}")
        if fuel_type:
            parts.append(f"Fuel type: {fuel_type}")
        if transmission:
            parts.append(f"Transmission: {transmission}")
        if body_type:
            parts.append(f"Body type: {body_type}")
        if color:
            parts.append(f"Color: {color}")
        if mileage:
            parts.append(f"Mileage: {mileage}")
        if description:
            parts.append(f"Description: {description}")

        if raw_text:
            parts.append(f"Raw post text: {raw_text}")
        for field, candidates in (candidate_matches or {}).items():
            descriptions = "; ".join(
                f"{item['value']}: {item['description']}"
                for item in candidates
            )
            if descriptions:
                parts.append(f"Candidates for {field}: {descriptions}")

        return "\n".join(parts) if parts else "No data extracted."

    def _apply_normalization(
        self,
        raw_data: Dict[str, Any],
        kev_result: Dict[str, Any],
        candidate_matches: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """
        Apply Kev's answers to normalize the raw data.

        Applies Kev's candidate selections for make and model only.

        Args:
            raw_data: Original raw Ollama extraction data
            kev_result: Kev response with answers to typed questions

        Returns:
            New dict with normalized values
        """
        normalized = dict(raw_data)

        # Extract answers from Kev result
        answers = kev_result.get("answers", {})
        candidate_matches = {
            field: candidates
            for field, candidates in (candidate_matches or {}).items()
            if field in KEV_FIELDS and candidates
        }

        # Process only make/model choice answers.
        choice_fields = list(candidate_matches)
        uncertain_fields = []
        for field in choice_fields:
            answer = answers.get(field, {})
            if answer:
                chosen = answer.get("choice") or answer.get("selected")
                score = answer.get("score")
                candidate_values = {
                    item["value"] for item in candidate_matches.get(field, [])
                }
                if chosen == "__no_confident_match__" or (
                    score is not None and float(score) < 0.7
                ) or (
                    field in candidate_matches
                    and chosen not in candidate_values
                    and chosen != "__no_confident_match__"
                ):
                    normalized[field] = None
                    uncertain_fields.append(field)
                elif chosen:
                    normalized[field] = chosen
                    logger.debug(f"Normalized {field} to: {chosen}")
            elif field in candidate_matches:
                uncertain_fields.append(field)

        if uncertain_fields:
            normalized["_uncertain_fields"] = uncertain_fields
        return normalized

    def health_check(self) -> bool:
        """
        Check if Ollama with Kev model is reachable.

        Returns:
            True if the API responds and the model is available
        """
        import requests

        try:
            response = requests.get(
                f"{self.base_url}/api/tags", timeout=5
            )
            if response.status_code == 200:
                models = response.json().get("models", [])
                model_names = [m.get("name") for m in models]
                if self.model in model_names:
                    logger.info(f"Kev model '{self.model}' is available")
                    return True
                else:
                    logger.warning(
                        f"Kev model '{self.model}' not found. "
                        f"Available models: {model_names}"
                    )
                    return False
            return False
        except Exception as e:
            logger.warning(f"Kev health check failed: {e}")
            return False
