import unittest
from unittest.mock import MagicMock, patch

try:
    from . import cloud_db
except ImportError:
    import cloud_db


class NeonCarSchemaTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.cursor = MagicMock()
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value = self.cursor
        self.connection.cursor.return_value = cursor_context

    def test_upsert_does_not_reference_source_url(self):
        with patch.object(
            cloud_db, "_get_cloud_connection", return_value=self.connection
        ), patch.object(cloud_db, "_put_cloud_connection"):
            succeeded = cloud_db.upsert_car({"id_raw_car_data": 42})

        self.assertTrue(succeeded)
        query, parameters = self.cursor.execute.call_args.args
        self.assertNotIn("source_url", query)
        self.assertEqual(len(parameters), 12)

    def test_get_cars_does_not_select_source_url(self):
        with patch.object(
            cloud_db, "_get_cloud_connection", return_value=self.connection
        ), patch.object(cloud_db, "_put_cloud_connection"):
            cars = cloud_db.get_cars()

        self.assertEqual(cars, [])
        query = self.cursor.execute.call_args.args[0]
        self.assertNotIn("source_url", query)


if __name__ == "__main__":
    unittest.main()