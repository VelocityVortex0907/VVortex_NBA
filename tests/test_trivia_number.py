import pathlib
import sys
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from portfolio.app import app  # noqa: E402


class TriviaNumberTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True)
        self.client = app.test_client()

    def post(self, number: int, guess: str):
        return self.client.post("/api/trivia/number/check", json={"number": number, "guess": guess})

    def test_tatum_zero(self):
        r = self.post(0, "Jayson Tatum")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["number"], 0)

    def test_case_and_whitespace(self):
        r = self.post(0, "  jAySoN   TaTuM  ")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])

    def test_single_digit(self):
        r = self.post(7, "Kevin Durant")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])

    def test_common_name_fuzzy(self):
        r = self.post(0, "Jayson Tatun")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data["ok"])

    def test_wrong_number(self):
        r = self.post(23, "Stephen Curry")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertFalse(data["ok"])
        self.assertEqual(data["reason"], "wrong_number")


if __name__ == "__main__":
    unittest.main()

