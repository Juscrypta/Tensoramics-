import tempfile
import unittest
from pathlib import Path

import code_assistant


class CodeAssistantTests(unittest.TestCase):
    def test_chunk_file_includes_line_numbers_and_overlap(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "example.py"
            source.write_text("\n".join(f"line {number}" for number in range(1, 171)),
                              encoding="utf-8")

            chunks = code_assistant.chunk_file(source, root)

            self.assertGreater(len(chunks), 2)
            self.assertEqual(chunks[0]["start_line"], 1)
            self.assertEqual(chunks[0]["end_line"], 80)
            self.assertEqual(chunks[-1]["end_line"], 170)

    def test_bm25_returns_matching_file_first(self):
        index = {
            "chunks": [
                {"id": "1", "path": "auth.py", "start_line": 1, "end_line": 10,
                 "content": "authenticate user password token"},
                {"id": "2", "path": "math.py", "start_line": 1, "end_line": 10,
                 "content": "sum divide matrix"},
            ],
            "tokens": [
                ["authenticate", "user", "password", "token"],
                ["sum", "divide", "matrix"],
            ],
            "document_frequency": {
                "authenticate": 1, "user": 1, "password": 1, "token": 1,
                "sum": 1, "divide": 1, "matrix": 1,
            },
        }

        results = code_assistant.bm25_search(index, "authenticate token")

        self.assertEqual(results[0]["path"], "auth.py")

    def test_index_excludes_dependency_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "node_modules").mkdir()
            (root / "src" / "app.py").write_text("print('ok')", encoding="utf-8")
            (root / "node_modules" / "package.js").write_text("const x = 1;",
                                                             encoding="utf-8")

            files = [path.relative_to(root).as_posix()
                     for path in code_assistant.iter_source_files(root)]

            self.assertIn("src/app.py", files)
            self.assertNotIn("node_modules/package.js", files)


if __name__ == "__main__":
    unittest.main()
