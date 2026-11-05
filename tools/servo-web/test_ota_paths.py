"""OTA code stays in the release; local data stays in the old deployment. No hardware."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from board_media import BoardMedia

HERE = Path(__file__).resolve().parent


def load_server():
    spec = importlib.util.spec_from_file_location('server_ota_paths', HERE / 'server.py')
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    return server


class DataPathsTests(unittest.TestCase):
    def test_standalone_paths_remain_in_the_deployment(self):
        with patch.dict(os.environ):
            os.environ.pop('SERVO_WEB_DATA_DIR', None)
            server = load_server()
        self.assertEqual(Path(server.DATA), HERE)
        self.assertEqual(BoardMedia(HERE).data, HERE / 'data')

    def test_ota_serves_release_assets_and_preserves_local_media_and_calibration(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            (data / 'data').mkdir()
            (data / 'data/mic.wav').write_bytes(b'existing recording')
            (data / 'directions.json').write_text('{"34": -1}')
            # A stale page beside user data must never shadow the new release.
            (data / 'index.html').write_text('old page')
            with patch.dict(os.environ, SERVO_WEB_DATA_DIR=str(data)):
                server = load_server()
            server.BOARD_MEDIA = BoardMedia(HERE, data_directory=data)
            self.assertEqual(server.BOARD_MEDIA.data, data / 'data')
            self.assertIsNone(server.BOARD_MEDIA.worker)
            self.assertIn('mic.wav', server.BOARD_MEDIA.get_status()['files'])
            for key, name in [('LOG_DIR', 'logs'), ('POSES_DIR', 'poses'),
                              ('CALIB_DIR', 'calib'), ('DIRS_FILE', 'directions.json')]:
                self.assertEqual(Path(getattr(server, key)), data / name)
            self.assertEqual(server.load_dirs()[34], -1)
            self.assertEqual(server.imu_calibration.CALIBRATION_PATH,
                             Path('/var/lib/robot/imu-calibration/offset.json'))
            # No lifespan/startup: this client only reads files, never opens devices.
            client = TestClient(server.app)
            for url, file in [('/', 'index.html'), ('/board_panel.js', 'board_panel.js'),
                              ('/model/model.json', 'model/model.json'),
                              ('/model/meshes.bin', 'model/meshes.bin')]:
                response = client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, (HERE / file).read_bytes())
            self.assertEqual(client.get('/api/board/media/mic.wav').content, b'existing recording')
            self.assertEqual(client.get('/api/board/media/server.py').status_code, 404)


if __name__ == '__main__':
    unittest.main()
