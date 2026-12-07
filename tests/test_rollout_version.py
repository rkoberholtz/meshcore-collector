"""rollout.version_key / is_upgrade: the node's version string against a release's."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rollout  # noqa: E402


class IsUpgrade(unittest.TestCase):
    def test_hazelwood_labels(self):
        node = "hazelwood_repeater v1.18.0.2-hz.105.1 (core v1.18.0)"
        self.assertTrue(rollout.is_upgrade(node, "v1.18.0.2-hz.106.1"))
        self.assertFalse(rollout.is_upgrade(node, "v1.18.0.2-hz.105.1"))
        self.assertIsNone(rollout.is_upgrade("x v1.18.0.2-hz.7", "v1.18.0.2-hz.9"))   # legacy -hz.N

    def test_other_site_label(self):
        node = "pdx_repeater v1.19.0.1-pdx.111.1 (core v1.19.0)"
        self.assertEqual(rollout.version_key(node), (1, 19, 0, 1, 0, 111, 1))
        self.assertTrue(rollout.is_upgrade(node, "v1.19.0.1-pdx.112.0"))
        self.assertFalse(rollout.is_upgrade(node, "v1.19.0.1-pdx.100.4"))
        self.assertTrue(rollout.is_upgrade("v1.19.0.1 pdx (core v1.19.0)", "v1.19.0.1-pdx.1.0"))

    def test_upstream_label_is_not_a_build_identifier(self):
        self.assertEqual(rollout.version_key("v1.19.0.1-halo-keymind-cascade-dev-d63a64a0"), (1, 19, 0, 1, 0, 0, 0))


if __name__ == "__main__":
    unittest.main()
