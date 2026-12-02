"""
Ollama API client for car data extraction from raw post text.
Uses the native Ollama API (/api/chat) to send extraction prompts.
"""

import json
import logging
import time
from typing import Dict, Any, Optional

import requests

logger = logging.getLogger(__name__)

# Prompt template for car data extraction from Spanish marketplace posts
EXTRACTION_PROMPT = """You are an assistant specialized in extracting vehicle data from Spanish-language marketplace listings.

Given the text of a car-for-sale listing, extract the following information and return ONLY valid JSON, with no additional text or explanation.

Return JSON with these keys:
- "make": vehicle manufacturer (Toyota, Chevrolet, Ford, Volkswagen, etc.)
- "model": vehicle model (Corolla, Cruze, Focus, Golf, etc.)
- "trim": vehicle trim or version (GLI, LT, Highline, XLE, etc.)
- "body_type": vehicle body style using a concise English category such as Sedan, SUV, Pickup, Hatchback, Coupe, Convertible, Wagon, Minivan, Van, Crossover, Off-road vehicle, or Other. Translate descriptions from the Spanish listing into the closest category; do not infer a body style from the model alone.
- "year": vehicle year as an integer (for example, 2020)
- "price": exact numeric price as an integer with no decimals or separators. Convert shorthand correctly: "420k" means 420000, and "1.2 million" means 1200000. Do not add extra zeros.
- "mileage": mileage as an integer with no separators. For example, "85k" means 85000.
- "fuel_type": fuel type (Gasoline, Diesel, Hybrid, Electric, Natural gas, etc.)
- "transmission": transmission type (Automatic, Manual, CVT, etc.) En algunas ocasiones se puede deducir en el texto con abreviaciones o sinonimos como: 'Aut', 'aut', 'estandar', 'standard', 'std', 'STD'.
- "color": vehicle color
- "location": city or location where the vehicle is being sold
- "description": a brief description of the vehicle based on the text (maximum 200 characters)

Important price rules:
- "420k" = 420000 (multiply 420 by 1000)
- "190k" = 190000 (multiply 190 by 1000)
- "$420,000" = 420000 (remove the comma)
- "1.2 million" = 1200000 (multiply 1.2 by 1000000)
- "45 million" = 45000000 (multiply 45 by 1000000)
- Do not add zeros beyond the correct conversion.

Use null when a value cannot be found. Do not invent data.
If the text is not a car-for-sale listing, return JSON with all fields set to null.

Return ONLY the JSON, without markdown, code fences, or explanations.

Listing text:
{post_text}"""


class OllamaClient:
    """Client for the Ollama local AI API."""

    def __init__(
        self,
        host: str = "localhost",
        port: int = 11434,
        model: str = "qwen3:8b",
        timeout: int = 60,
        max_retries: int = 3,
    ):
        """
        Initialize the Ollama client.

        Args:
            host: Ollama server hostname
            port: Ollama server port
            model: Model name to use for extraction
            timeout: Request timeout in seconds
            max_retries: Maximum number of retry attempts
        """
        self.base_url = f"http://{host}:{port}"
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        logger.info(
            f"OllamaClient initialized: {self.base_url}, model={model}, timeout={timeout}s"
        )

    def extract_car_data(self, post_text: str) -> Optional[Dict[str, Any]]:
        """
        Send post text to Ollama and extract car data as JSON.

        Args:
            post_text: Raw text from a marketplace post

        Returns:
            Dict with extracted car fields, or None if extraction fails
        """
        prompt = EXTRACTION_PROMPT.format(post_text=post_text[:4000])

        for attempt in range(1, self.max_retries + 1):
            try:
                logger.debug(
                    f"Sending extraction request to Ollama (attempt {attempt}/{self.max_retries})"
                )

                response = requests.post(
                    f"{self.base_url}/api/chat",
                    json={
                        "model": self.model,
                        "messages": [
                            {"role": "user", "content": prompt}
                        ],
                        "stream": False,
                        "options": {
                            "temperature": 0.1,
                        },
                    },
                    timeout=self.timeout,
                )

                if response.status_code != 200:
                    logger.warning(
                        f"Ollama returned status {response.status_code}: {response.text[:200]}"
                    )
                    if attempt < self.max_retries:
                        wait_time = 2 ** attempt
                        logger.info(f"Retrying in {wait_time}s...")
                        time.sleep(wait_time)
                    continue

                data = response.json()
                content = data.get("message", {}).get("content", "").strip()

                if not content:
                    logger.warning("Ollama returned empty response")
                    if attempt < self.max_retries:
                        wait_time = 2 ** attempt
                        time.sleep(wait_time)
                    continue

                # Parse the JSON response
                car_data = self._parse_json_response(content)
                if car_data is not None:
                    logger.info("Car data extracted successfully from Ollama")
                    return car_data

                logger.warning(
                    f"Failed to parse JSON from Ollama response (attempt {attempt})"
                )
                if attempt < self.max_retries:
                    wait_time = 2 ** attempt
                    time.sleep(wait_time)

            except requests.ConnectionError as e:
                logger.error(f"Connection error to Ollama: {e}")
                if attempt < self.max_retries:
                    wait_time = 2 ** attempt
                    logger.info(f"Retrying in {wait_time}s...")
                    time.sleep(wait_time)

            except requests.Timeout as e:
                logger.error(f"Ollama request timeout: {e}")
                if attempt < self.max_retries:
                    wait_time = 2 ** attempt
                    logger.info(f"Retrying in {wait_time}s...")
                    time.sleep(wait_time)

            except Exception as e:
                logger.error(f"Unexpected error calling Ollama: {e}")
                if attempt < self.max_retries:
                    wait_time = 2 ** attempt
                    time.sleep(wait_time)

        logger.error(f"Failed to extract car data after {self.max_retries} attempts")
        return None

    def _parse_json_response(self, content: str) -> Optional[Dict[str, Any]]:
        """
        Parse JSON from Ollama's text response, handling common formatting issues.

        Args:
            content: Raw text response from Ollama

        Returns:
            Parsed dict or None if parsing fails
        """
        # Try direct parse first
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            pass

        # Strip markdown code blocks if present
        cleaned = content.strip()
        if cleaned.startswith("```"):
            # Remove opening ```json or ```
            lines = cleaned.split("\n")
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            cleaned = "\n".join(lines).strip()

        # Try parsing cleaned content
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            pass

        # Try to find JSON object in the text
        start = content.find("{")
        end = content.rfind("}")
        if start != -1 and end != -1 and end > start:
            try:
                return json.loads(content[start : end + 1])
            except json.JSONDecodeError:
                pass

        logger.error(f"Could not parse JSON from Ollama response: {content[:200]}")
        return None

    def health_check(self) -> bool:
        """
        Check if Ollama API is reachable.

        Returns:
            True if the API responds, False otherwise
        """
        try:
            response = requests.get(
                f"{self.base_url}/api/version", timeout=5
            )
            return response.status_code == 200
        except Exception:
            return False
