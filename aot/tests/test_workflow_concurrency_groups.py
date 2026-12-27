# coding=utf-8
"""Two workflows sharing a concurrency group cancel each other's runs.

`e2e.yml` starts on every push to main and is skipped on AoT-dev, but with the same group
name it still cancelled the scheduled `e2e-nas.yml` run that was in progress.
"""
import glob
import os
import re
import unittest

_WORKFLOWS = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '.github', 'workflows')


def concurrency_groups():
    groups = {}
    for path in sorted(glob.glob(os.path.join(_WORKFLOWS, '*.yml'))):
        with open(path, encoding='utf-8') as fh:
            block = re.search(r'^concurrency:\n((?:[ \t]+.*\n|\n)+)', fh.read(), re.M)
        if block:
            name = re.search(r'^\s+group:\s*(.+?)\s*$', block.group(1), re.M).group(1)
            groups.setdefault(name, []).append(os.path.basename(path))
    return groups


@unittest.skipUnless(os.path.isdir(_WORKFLOWS), 'no workflows in this tree')
class TestWorkflowConcurrencyGroups(unittest.TestCase):

    def test_each_group_belongs_to_one_workflow(self):
        groups = concurrency_groups()
        self.assertTrue(groups)
        self.assertEqual({k: v for k, v in groups.items() if len(v) > 1}, {})


if __name__ == '__main__':
    unittest.main()
