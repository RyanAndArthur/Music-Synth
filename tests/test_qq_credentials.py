"""所有凭据都使用合成数据，Windows 实测只读写随机生成的临时目标。"""
import ctypes
import os
import sys
import unittest
import uuid
from unittest.mock import Mock, patch

import qq_credentials as qq


@patch.dict(os.environ, {name: "" for name in qq._ENV})
class CredentialTests(unittest.TestCase):
    def test_validate_and_redact(self):
        cred = qq.QQCredentials("20000001", "sample-value", client_ip="1.2.3.4")
        self.assertNotIn(cred.app_key, repr(cred))
        self.assertNotIn(cred.client_ip, repr(cred))
        self.assertEqual(len(cred.device_id), 32)
        for app_id, key, ip in [
            ("not-numeric", "test", ""), ("123", "", ""), ("123", "key with space", ""),
            ("123", "test", "127.0.0.1"), ("123", "test", "192.168.1.2"),
            ("123", "test", "invalid"), ("123", "test", "::1"),
        ]:
            with self.subTest(app_id=app_id, ip=ip), self.assertRaises(ValueError):
                qq.QQCredentials(app_id, key, client_ip=ip)

    def test_environment_credential_is_independent_stable_and_read_only(self):
        with patch.object(qq, "_manager") as manager:
            os.environ["MUSIC_SYNTH_QQ_APP_ID"] = "123"
            with self.assertRaises(ValueError):
                qq.load_credentials()
            os.environ["MUSIC_SYNTH_QQ_APP_KEY"] = "sample-value"
            os.environ["MUSIC_SYNTH_QQ_CLIENT_IP"] = "1.2.3.4"
            value = qq.load_credentials()
            self.assertEqual(value.app_id, "123")
            self.assertEqual(value.client_ip, "1.2.3.4")
            self.assertEqual(value, qq.load_credentials())
            with self.assertRaises(ValueError):
                qq.store_credentials(None)
            manager.assert_not_called()

    def test_no_plaintext_fallback_on_other_systems(self):
        with patch.object(qq.sys, "platform", "linux"):
            self.assertIsNone(qq.load_credentials())
            with self.assertRaises(OSError):
                qq.store_credentials(qq.QQCredentials("123", "sample-value"))

    def test_native_blob_roundtrip_and_corrupt_record_cleanup(self):
        api = Mock()
        stored = []

        def write(ptr, flags):
            item = ctypes.cast(ptr, ctypes.POINTER(qq._Credential)).contents
            self.assertEqual(item.Type, qq._CRED_TYPE_GENERIC)
            self.assertEqual(item.TargetName, qq._TARGET)
            self.assertEqual(item.Persist, qq._CRED_PERSIST_LOCAL_MACHINE)
            stored.append(ctypes.create_string_buffer(ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize)))
            return True

        def read(target, kind, flags, ptr):
            cred = qq._Credential(CredentialBlob=ctypes.addressof(stored[-1]), CredentialBlobSize=len(stored[-1]) - 1)
            ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(qq._Credential)))[0] = ctypes.pointer(cred)
            api.item = cred
            return True

        api.CredWriteW.side_effect = write
        api.CredReadW.side_effect = read
        with patch.object(qq.sys, "platform", "win32"), patch.object(qq, "_manager", return_value=api):
            value = qq.QQCredentials("123", "sample-value", client_ip="1.2.3.4")
            qq.store_credentials(value)
            self.assertEqual(qq.load_credentials(), value)
            api.CredFree.assert_called_once()
            stored.append(ctypes.create_string_buffer(b"malformed record"))
            with self.assertRaises(ValueError):
                qq.load_credentials()
            self.assertEqual(api.CredFree.call_count, 2)
            qq.store_credentials(None)
            api.CredDeleteW.assert_called_once_with(qq._TARGET, qq._CRED_TYPE_GENERIC, 0)

    def test_not_found_is_distinct_from_unavailable_store(self):
        api = Mock()
        api.CredReadW.return_value = api.CredWriteW.return_value = api.CredDeleteW.return_value = False
        with (patch.object(qq.sys, "platform", "win32"), patch.object(qq, "_manager", return_value=api),
              patch.object(ctypes, "get_last_error", create=True, return_value=qq._ERROR_NOT_FOUND) as error):
            self.assertIsNone(qq.load_credentials())
            qq.store_credentials(None)
            error.return_value = 5
            with self.assertRaises(OSError):
                qq.load_credentials()
            with self.assertRaises(OSError):
                qq.store_credentials(None)
            with self.assertRaises(OSError):
                qq.store_credentials(qq.QQCredentials("123", "sample-value"))

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 凭据管理器")
    def test_windows_temporary_credential(self):
        with patch.object(qq, "_TARGET", "MusicLibrary/Test/" + uuid.uuid4().hex):
            self.assertIsNone(qq.load_credentials())
            value = qq.QQCredentials("123", "sample-value", client_ip="1.2.3.4")
            try:
                qq.store_credentials(value)
                self.assertEqual(qq.load_credentials(), value)
            finally:
                qq.store_credentials(None)
            self.assertIsNone(qq.load_credentials())
