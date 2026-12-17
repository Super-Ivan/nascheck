"""仅检查参数解析。不得触发真实系统检测或修复。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from app.server import nascheck_server as service


class Site(unittest.TestCase):
    def test_template(self):
        p = Path(__file__).resolve().parents[1] / "nascheck.example.json"
        host, peer, root, folder = service.site_settings(p)
        self.assertNotEqual(host, peer)
        self.assertEqual(Path(folder).parent, Path(root))

    def test_no_command_or_parent_path(self):
        template = dict(host_ip="10.0.0.5", container_ip="10.0.0.7",
                        backup_root="/vol2/示例", image_folder="镜像")
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "config.json"
            for bad in (dict(host_ip="localhost"), dict(host_ip="8.8.8.8"),
                        dict(container_ip="10.0.0.5"), dict(host_ip="10.0.0.2;echo"),
                        dict(image_folder=".."), dict(image_folder="a/b"),
                        dict(backup_root="/vol2/../data"), dict(command="test")):
                p.write_text(json.dumps({**template, **bad}),encoding="utf8")
                with self.assertRaises(ValueError):
                    service.site_settings(p)

    def test_missing_config_stops_before_guard(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(service.threading, 'Thread') as thread, \
                patch.object(service, 'sh') as shell, \
                patch('sys.argv',['nascheck','--site',str(Path(folder)/'absent')]), \
                patch('sys.stderr'), self.assertRaises(SystemExit):
            try:
                service.main()
            finally:
                thread.assert_not_called()
                shell.assert_not_called()
