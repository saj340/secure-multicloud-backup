from django.test import SimpleTestCase

from .test_add_provider_dialog import TYPES, app
from .windows.add_provider_dialog import AddProviderDialog


class PresetTests(SimpleTestCase):
    def setUp(self):
        self.dialog = AddProviderDialog(TYPES)
        self.addCleanup(self.dialog.deleteLater)
        combo = self.dialog.type_combo
        combo.setCurrentIndex(combo.findData("s3_compatible"))

    def test_services(self):
        d = self.dialog
        for service, value, host, region in [
            ("Backblaze B2", "us-west-004", "s3.us-west-004.backblazeb2.com", "us-west-004"),
            ("Filebase", "", "s3.filebase.com", "us-east-1"),
            ("Storj", "", "gateway.storjshare.io", "us-east-1"),
            ("Cloudflare R2", "a"*32, "a"*32 + ".r2.cloudflarestorage.com", "auto"),
            ("Wasabi", "eu-central-1", "s3.eu-central-1.wasabisys.com", "eu-central-1"),
        ]:
            with self.subTest(service=service):
                d.preset.setCurrentText(service)
                d.parameter.setText(value)
                kind, _, data = d.values()
                self.assertEqual(kind, "s3_compatible")
                self.assertEqual(data["endpoint_url"], "https://" + host)
                self.assertEqual(data["region"], region)

    def test_invalid_input_and_reset(self):
        d = self.dialog
        d.preset.setCurrentText("Cloudflare R2")
        d.parameter.setText("invalid")
        self.assertFalse(d.values()[2]["endpoint_url"])
        d._inputs["secret_access_key"].setText("dummy")
        d.preset.setCurrentText("Custom")
        self.assertFalse(d.values()[2]["secret_access_key"])
        self.assertFalse(d._inputs["endpoint_url"].isReadOnly())
        d.type_combo.setCurrentIndex(0)
        self.assertIsNone(d.preset)
