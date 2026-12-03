import json
import unittest

from helpers import Base, make_ctx
from dial_install import uninstall
from dial_install.runner import Result


class DiskTests(Base):
    def test_disks_left_by_the_cluster_are_deleted_and_counted(self):
        ctx = make_ctx(responses={("aws", "ec2", "describe-volumes"): Result(0, json.dumps({"Volumes": [{"VolumeId": "vol-1"}]}), "")})
        remover = uninstall.Uninstaller(ctx, lambda _m: None)
        remover.disks()
        deletes = [c for c in ctx.cloud.runner.writes if c[:3] == ["aws", "ec2", "delete-volume"]]
        self.assertEqual([c[c.index("--volume-id") + 1] for c in deletes], ["vol-1"])
        asked = next(c for c in ctx.cloud.runner.calls if c[:3] == ["aws", "ec2", "describe-volumes"])
        self.assertIn(f"Name=tag:kubernetes.io/cluster/{ctx.cluster_name},Values=owned", asked)
        self.assertIn("disk vol-1", remover.leftovers())


if __name__ == "__main__":
    unittest.main()
