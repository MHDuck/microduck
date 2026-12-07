"""Exercise the native upload target/session guards with no device or network."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class AudioUploadTests(unittest.TestCase):
    def test_native_audio_paths_and_frozen_upload_session(self):
        source = (Path(__file__).resolve().parents[1] / "android/app/src/main/java/cn/microduck/controller/MainActivity.java").read_text(encoding="utf-8")
        start = source.index("    static void validateUploadSession(")
        end = source.index("    static byte[] readBounded", start)
        harness = "import java.util.Arrays; public class UploadGuardTest {\n" + source[start:end] + r'''
            static void reject(Runnable call) {
                try { call.run(); throw new AssertionError("invalid upload accepted"); }
                catch (IllegalArgumentException | IllegalStateException expected) { }
            }
            public static void main(String[] args) {
                String id="0123456789abcdef01234567";
                validateUploadSession(true,3,3,"web","web");
                reject(()->validateUploadSession(false,3,3,"web","web"));
                reject(()->validateUploadSession(true,3,4,"web","web"));
                reject(()->validateUploadSession(true,3,3,"web","service"));
                validateUploadTarget("audio",id,"");
                validateUploadTarget("audio","","greet");
                validateUploadTarget("audio","","");
                validateUploadTarget("model","","");
                reject(()->validateUploadTarget("audio",id,"greet"));
                reject(()->validateUploadTarget("audio","../escape",""));
                reject(()->validateUploadTarget("audio","","not-a-tag"));
                reject(()->validateUploadTarget("model",id,""));
                reject(()->validateUploadTarget("other","",""));
                for(String method:Arrays.asList("GET","POST")) validateAudioLibraryRequest("web",method,"/api/audio");
                validateAudioLibraryRequest("web","DELETE","/api/audio/"+id);
                validateAudioLibraryRequest("web","DELETE","/api/audio/overrides/greet");
                reject(()->validateAudioLibraryRequest("service","GET","/api/audio"));
                reject(()->validateAudioLibraryRequest("web","POST","/api/control"));
                reject(()->validateAudioLibraryRequest("web","POST","/api/audio/play"));
                reject(()->validateAudioLibraryRequest("web","GET","/api/models"));
                reject(()->validateAudioLibraryRequest("web","DELETE","/api/audio/../models"));
                reject(()->validateAudioLibraryRequest("web","DELETE","/api/audio/overrides/invalid"));
                reject(()->validateAudioLibraryRequest("web","GET","/api/audio?target=other"));
                validateModelLibraryRequest("web","GET","/api/models");
                validateModelLibraryRequest("web","POST","/api/models");
                validateModelLibraryRequest("web","POST","/api/models/apply");
                validateModelLibraryRequest("web","DELETE","/api/models/"+id);
                reject(()->validateModelLibraryRequest("service","GET","/api/models"));
                reject(()->validateModelLibraryRequest("web","GET","/api/models/apply"));
                reject(()->validateModelLibraryRequest("web","POST","/api/control"));
                reject(()->validateModelLibraryRequest("web","DELETE","/api/models/../audio"));
                reject(()->validateModelLibraryRequest("web","GET","/api/audio"));
                if (!modelWritePin("").equals("000000") || !modelWritePin("010023").equals("010023")) throw new AssertionError();
                reject(()->modelWritePin("123456x"));
                System.out.println("Audio upload guards passed; no network");
            }
        }'''
        with tempfile.TemporaryDirectory(prefix="duck-upload-test-") as temporary:
            path = Path(temporary) / "UploadGuardTest.java"
            path.write_text(harness, encoding="utf-8")
            subprocess.run([shutil.which("javac"), "-encoding", "UTF-8", "--release", "17", "-d", temporary, str(path)],
                           check=True, capture_output=True, timeout=20)
            result = subprocess.run([shutil.which("java"), "-cp", temporary, "UploadGuardTest"],
                                    check=True, capture_output=True, timeout=20)
            self.assertIn(b"no network", result.stdout)


if __name__ == "__main__":
    unittest.main()
