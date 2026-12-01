# Copyright 2024 General Atomics
# Licensed under the Apache License, Version 2.0.

import unittest

from fdp.mds_path import mds_tree_path

FED = "pelican://osg-htc.org:443"
CODES = "/fdp-d3d/archives/mdsplus/codes/~t/~j~i/~h~g/~f~e/~d~c"
SHOTS = "/fdp-d3d/archives/mdsplus/shots/~t/~f~e/~d~c"


class TestMdsTreePath(unittest.TestCase):
    def test_one_server_becomes_one_entry(self):
        self.assertEqual(mds_tree_path([FED + CODES, FED + SHOTS]),
                         f"{FED}::{CODES}|{SHOTS}")

    def test_a_string_is_split_on_the_delimiter(self):
        self.assertEqual(mds_tree_path(f"{FED}{CODES};{FED}{SHOTS}"),
                         f"{FED}::{CODES}|{SHOTS}")

    def test_idempotent(self):
        once = mds_tree_path([FED + CODES, FED + SHOTS])
        self.assertEqual(mds_tree_path(once), once)

    def test_merges_into_an_already_converted_entry(self):
        # toksearch prepends pinned views entries to the ambient path.
        ambient = f"{FED}::{CODES}|{SHOTS}"
        self.assertEqual(mds_tree_path([FED + "/fdp-d3d/views/v1/~t", ambient]),
                         f"{FED}::/fdp-d3d/views/v1/~t|{CODES}|{SHOTS}")

    def test_different_servers_stay_separate_and_ordered(self):
        other = "pelican://other.example:8443"
        self.assertEqual(
            mds_tree_path([FED + CODES, other + "/x/~t", FED + SHOTS]),
            f"{FED}::{CODES};{other}::/x/~t;{FED}::{SHOTS}")

    def test_non_pelican_entries_pass_through(self):
        local = "/data/mdsplus/~t"
        mdsip = "fdp://origin.example:8443/mdsip::/mnt/~t"
        root = "root://origin.example:8443//data/~t"
        self.assertEqual(
            mds_tree_path([local, FED + CODES, mdsip, root]),
            f"{local};{FED}::{CODES};{mdsip};{root}")

    def test_custom_delimiter(self):
        self.assertEqual(
            mds_tree_path(["/a/~t", FED + CODES], delim=","),
            f"/a/~t,{FED}::{CODES}")

    def test_blank_entries_are_dropped(self):
        self.assertEqual(mds_tree_path(f";{FED}{CODES};;"), f"{FED}::{CODES}")
        self.assertEqual(mds_tree_path([]), "")

    def test_exported_from_the_package(self):
        import fdp
        self.assertIs(fdp.mds_tree_path, mds_tree_path)


if __name__ == "__main__":
    unittest.main()
