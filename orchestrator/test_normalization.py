import unittest
import sys
from unittest.mock import Mock, patch

try:
    from . import normalizer as normalizer_module
    from .jev_client import JevClient
    from .model_catalog import load_model_catalog
    from .normalization import (
        classify_normalized_data,
        clean_extracted_data,
        load_general_normalization_rules,
        merge_normalization_rules,
        normalize_text_fields,
        prepare_normalization,
    )
except ImportError:
    import normalizer as normalizer_module
    from jev_client import JevClient
    from model_catalog import load_model_catalog
    from normalization import (
        classify_normalized_data,
        clean_extracted_data,
        load_general_normalization_rules,
        merge_normalization_rules,
        normalize_text_fields,
        prepare_normalization,
    )


class NormalizationTests(unittest.TestCase):
    def test_model_catalog_loads_from_json_file(self):
        catalog = load_model_catalog()

        self.assertIn("honda", catalog)
        self.assertIn("civic", catalog["honda"])

    def test_general_normalization_rules_include_additional_fields(self):
        rules = load_general_normalization_rules()

        for field in ("fuel_type", "body_type", "transmission", "trim", "color", "location"):
            self.assertTrue(rules[field]["valid"])
        self.assertIn("special_edition", rules["trim"]["valid"])
        self.assertIn("queretaro_santiago_de_queretaro", rules["location"]["valid"])

    def test_json_rules_override_database_rules_for_configured_fields(self):
        general_rules = load_general_normalization_rules()
        database_rules = {
            "fuel_type": {"valid": ["old_value"]},
            "body_type": {"valid": ["old_body"]},
            "make": {"valid": ["old_make"]},
            "color": {"valid": ["old_color"]},
            "custom_field": {"valid": ["kept"]},
        }

        merged = merge_normalization_rules(database_rules, general_rules)

        self.assertEqual(merged["fuel_type"], general_rules["fuel_type"])
        self.assertEqual(merged["body_type"], general_rules["body_type"])
        self.assertEqual(merged["color"], general_rules["color"])
        self.assertNotIn("make", merged)
        self.assertEqual(merged["custom_field"], {"valid": ["kept"]})

    def test_general_rules_normalize_known_spanish_values_to_english(self):
        result = prepare_normalization(
            {"fuel_type": "Gasolina", "body_type": "Sedán", "color": "Azul"},
            load_general_normalization_rules(),
        )

        self.assertEqual(result["data"]["fuel_type"], "gasoline")
        self.assertEqual(result["data"]["body_type"], "sedan")
        self.assertEqual(result["data"]["color"], "blue")
        self.assertEqual(result["candidates"], {})

    def test_text_fields_are_sanitized_to_ascii_snake_case(self):
        result = normalize_text_fields({
            "make": "MÉRCEDEZ-Benz",
            "model": "C.R-V Touring",
            "trim": "Edición Especial",
            "location": "Querétaro, San Andrés Cholula",
            "price": 250000,
        })

        self.assertEqual(result["make"], "mercedez_benz")
        self.assertEqual(result["model"], "c_r_v_touring")
        self.assertEqual(result["trim"], "edicion_especial")
        self.assertEqual(result["location"], "queretaro_san_andres_cholula")
        self.assertEqual(result["price"], 250000)

    def test_general_fields_are_normalized_locally_without_kev_questions(self):
        client = JevClient()
        rules = load_general_normalization_rules()
        client.load_validation_rules(rules)

        self.assertEqual(client._questions, [])
        normalized = client.post_validate({
            "fuel_type": "Gasolina",
            "color": "Azul",
            "trim": "Touring Elite",
            "location": "Querétaro, El Marqués",
        })

        self.assertEqual(normalized["fuel_type"], "gasoline")
        self.assertEqual(normalized["color"], "blue")
        self.assertEqual(normalized["trim"], "Touring Elite")
        self.assertEqual(normalized["location"], "Querétaro, El Marqués")

    def test_kev_is_not_called_for_color_or_location_candidates(self):
        client = JevClient()
        client.load_validation_rules(load_general_normalization_rules())
        requests_stub = Mock()

        with patch.dict(sys.modules, {"requests": requests_stub}):
            normalized = client.normalize_car_data(
                {"color": "Azul", "location": "Tlajomulco de Zúñiga, Jal"},
                candidate_matches={
                    "color": [{"value": "blue", "description": "blue"}],
                    "location": [{"value": "jalisco", "description": "Jalisco"}],
                },
            )

        requests_stub.post.assert_not_called()
        self.assertEqual(normalized["color"], "blue")
        self.assertEqual(normalized["location"], "Tlajomulco de Zúñiga, Jal")

    def test_kev_only_receives_make_and_model_candidate_questions(self):
        client = JevClient()
        client.load_validation_rules(load_general_normalization_rules())
        requests_stub = Mock()
        response = Mock(status_code=200)
        response.json.return_value = {
            "answers": {
                "make": {"choice": "honda"},
                "model": {"choice": "civic"},
            },
        }
        requests_stub.post.return_value = response

        with patch.dict(sys.modules, {"requests": requests_stub}):
            client.normalize_car_data(
                {"make": "Hond", "model": "Civc"},
                candidate_matches={
                    "make": [{"value": "honda", "description": "Honda"}],
                    "model": [{"value": "civic", "description": "Civic"}],
                    "color": [{"value": "blue", "description": "Blue"}],
                    "location": [{"value": "jalisco", "description": "Jalisco"}],
                },
            )

        questions = requests_stub.post.call_args.kwargs["json"]["questions"]
        self.assertEqual(set(questions), {"make", "model"})

    def test_exact_ford_escort_does_not_need_kev(self):
        client = JevClient()
        prepared = prepare_normalization(
            {"make": "Ford", "model": "Escort"},
            {},
            model_catalog=load_model_catalog(),
        )
        requests_stub = Mock()

        with patch.dict(sys.modules, {"requests": requests_stub}):
            normalized = client.normalize_car_data(
                prepared["data"], candidate_matches=prepared["candidates"]
            )

        requests_stub.post.assert_not_called()
        self.assertEqual(normalized["make"], "ford")
        self.assertEqual(normalized["model"], "escort")

    def test_uncertain_location_does_not_skip_exact_make_model_record(self):
        worker = normalizer_module.NormalizerWorker.__new__(
            normalizer_module.NormalizerWorker
        )
        rules = load_general_normalization_rules()
        worker.worker_id = "test-normalizer"
        worker.validation_rules = rules
        worker.model_catalog = load_model_catalog()
        worker.jev = JevClient()
        worker.jev.load_validation_rules(rules)
        worker.stats = {"normalized": 0, "failed": 0, "skipped": 0, "invalid": 0}
        worker._publish_result = Mock()
        requests_stub = Mock()
        row = {
            "id_raw_car_data": 1,
            "id_raw_post": 2,
            "source_url": "https://example.test/ford-escort",
            "raw_text": "1998 Ford Escort en Jalisco, $23,000",
            "ollama_json": {
                "make": "Ford",
                "model": "Escort",
                "year": 1998,
                "price": 23000,
                "color": "Azul",
                "location": "Tlajomulco de Zúñiga, Jal",
            },
        }

        with (
            patch.dict(sys.modules, {"requests": requests_stub}),
            patch.object(normalizer_module.db, "update_raw_car_data_status") as update_status,
        ):
            worker._normalize_row(row)

        requests_stub.post.assert_not_called()
        update_status.assert_called_once_with(1, "normalized")
        self.assertEqual(worker.stats["normalized"], 1)

    def test_cleaning_trims_text_and_parses_numeric_values(self):
        result = clean_extracted_data({
            "model": "  Civic   Touring  ",
            "year": "Año 2021",
            "price": "$ 325,000 MXN",
            "mileage": "85,000 km",
        })

        self.assertEqual(result["model"], "Civic Touring")
        self.assertEqual(result["year"], 2021)
        self.assertEqual(result["price"], 325000)
        self.assertEqual(result["mileage"], 85000)

    def test_exact_matching_uses_accent_and_punctuation_insensitive_keys(self):
        result = prepare_normalization(
            {"fuel_type": "  DIESEL! "},
            {"fuel_type": {"valid": ["Diésel"]}},
        )

        self.assertEqual(result["data"]["fuel_type"], "Diésel")
        self.assertEqual(result["candidates"], {})

    def test_model_catalog_normalizes_make_and_model(self):
        result = prepare_normalization(
            {"make": "Honda", "model": "CIVIC"},
            {},
            model_catalog=load_model_catalog(),
        )

        self.assertEqual(result["data"]["make"], "honda")
        self.assertEqual(result["data"]["model"], "civic")
        self.assertEqual(result["candidates"], {})

    def test_model_candidates_are_scoped_to_normalized_make(self):
        result = prepare_normalization(
            {"make": "Honda", "model": "Civc"},
            {},
            model_catalog={
                "honda": ["civic", "accord"],
                "toyota": ["corolla"],
            },
        )

        self.assertEqual(result["data"]["make"], "honda")
        self.assertEqual(result["candidates"]["model"][0]["value"], "civic")
        self.assertNotIn(
            "corolla",
            [candidate["value"] for candidate in result["candidates"]["model"]],
        )

    def test_model_candidates_use_fuzzy_make_candidates(self):
        result = prepare_normalization(
            {"make": "Toyta", "model": "Corolla"},
            {},
            model_catalog={
                "honda": ["civic"],
                "toyota": ["corolla", "camry"],
            },
        )

        self.assertEqual(result["candidates"]["make"][0]["value"], "toyota")
        self.assertEqual(result["candidates"]["model"][0]["value"], "corolla")
        self.assertNotIn("model", result["resolved_fields"])

    def test_exact_model_waits_for_kev_when_make_is_unresolved(self):
        result = prepare_normalization(
            {"make": "Hond", "model": "Civic"},
            {},
            model_catalog={"honda": ["civic"], "toyota": ["corolla"]},
        )

        self.assertEqual(result["candidates"]["model"][0]["value"], "civic")
        self.assertNotIn("model", result["resolved_fields"])

    def test_body_type_alias_normalizes_to_canonical_value(self):
        result = prepare_normalization(
            {"body_type": "Pick-up"},
            {"body_type": {
                "valid": ["Sedan", "Pickup", "SUV"],
                "aliases": {"Pick-up": "Pickup"},
            }},
        )

        self.assertEqual(result["data"]["body_type"], "Pickup")
        self.assertEqual(result["candidates"], {})

    def test_kev_does_not_normalize_non_make_model_fields(self):
        client = JevClient()
        result = client._apply_normalization(
            {"body_type": "Sport utility"},
            {"answers": {"body_type": {"choice": "SUV"}}},
        )

        self.assertEqual(result["body_type"], "Sport utility")

    def test_validation_rules_do_not_create_kev_questions_for_other_fields(self):
        client = JevClient()
        client.load_validation_rules({
            "body_type": {
                "valid": ["SUV", "Pickup"],
                "candidates": {
                    "SUV": "Sport utility vehicle",
                    "Pickup": "Vehicle with an open cargo bed",
                },
            },
        })

        self.assertEqual(client._questions, [])

    def test_alias_exact_match_returns_canonical_value(self):
        result = prepare_normalization(
            {"model": "C.R-V"},
            {"model": {"aliases": {"CRV": "CR-V"}}},
        )

        self.assertEqual(result["data"]["model"], "CR-V")

    def test_ambiguous_fuzzy_matches_are_ranked_for_kev(self):
        result = prepare_normalization(
            {"model": "Civc"},
            {"model": {"candidates": {
                "Civic": "Compact sedan",
                "Civic Si": "Sport compact sedan",
                "Accord": "Midsize sedan",
            }}},
        )

        self.assertEqual(result["candidates"]["model"][0]["value"], "Civic")
        self.assertEqual(result["candidates"]["model"][0]["description"], "Compact sedan")

    def test_high_confidence_fuzzy_match_is_automatic(self):
        result = prepare_normalization(
            {"make": "Toyta"},
            {"make": {"valid": ["Toyota", "Honda"]}},
            fuzzy_threshold=0.8,
        )

        self.assertEqual(result["data"]["make"], "Toyota")
        self.assertEqual(result["candidates"], {})

    def test_missing_model_or_year_is_invalid(self):
        result = classify_normalized_data({"model": None, "year": 2020, "price": 10000})
        unspecified_model = classify_normalized_data({
            "model": "unspecified",
            "year": 2020,
            "price": 10000,
        })

        self.assertEqual(result["status"], "invalid")
        self.assertIn("model", result["reason"])
        self.assertEqual(unspecified_model["status"], "invalid")
        self.assertIn("model", unspecified_model["reason"])

    def test_missing_price_is_skipped(self):
        result = classify_normalized_data({"model": "Civic", "year": 2020, "price": None})
        unspecified_price = classify_normalized_data({
            "model": "Civic",
            "year": 2020,
            "price": "unspecified",
        })

        self.assertEqual(result["status"], "skipped")
        self.assertIn("Price", result["reason"])
        self.assertEqual(unspecified_price["status"], "skipped")

    def test_complete_record_is_normalized(self):
        result = classify_normalized_data({"model": "Civic", "year": 2020, "price": 10000})

        self.assertEqual(result, {"status": "normalized", "reason": None})

    def test_kev_candidate_choice_is_not_cleared_by_numeric_validation(self):
        client = JevClient()
        result = client._apply_normalization(
            {"model": "Civc"},
            {"answers": {"model": {"choice": "Civic"}}},
            {"model": [{"value": "Civic"}]},
        )

        self.assertEqual(result["model"], "Civic")
        self.assertNotIn("_uncertain_fields", result)

    def test_kev_abstention_marks_candidate_as_uncertain(self):
        client = JevClient()
        result = client._apply_normalization(
            {"model": "Civc"},
            {"answers": {"model": {"choice": "__no_confident_match__"}}},
            {"model": [{"value": "Civic"}]},
        )

        self.assertIsNone(result["model"])
        self.assertEqual(result["_uncertain_fields"], ["model"])


if __name__ == "__main__":
    unittest.main()