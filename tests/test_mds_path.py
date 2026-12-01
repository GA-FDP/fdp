# Copyright 2024 General Atomics
# Licensed under the Apache License, Version 2.0.

import unittest


class TestMdsTreePathExport(unittest.TestCase):
    def test_fdp_reexports_the_fdp_schema_helper(self):
        import fdp
        import fdp_schema
        self.assertIs(fdp.mds_tree_path, fdp_schema.mds_tree_path)


if __name__ == "__main__":
    unittest.main()
