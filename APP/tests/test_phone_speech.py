"""Run the real offline adapter against fake microphone/Vosk; never records audio."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET


STUBS = {
    "android/content/Context.java": """package android.content;
import java.io.*; import android.content.res.AssetManager;
public class Context {
    public final File files; public final AssetManager assets = new AssetManager();
    public Context(File files) { this.files=files; }
    public Context getApplicationContext() { return this; }
    public File getFilesDir() { return files; }
    public AssetManager getAssets() { return assets; }
}""",
    "android/content/res/AssetManager.java": """package android.content.res;
import java.io.*; import java.util.*; import java.nio.charset.StandardCharsets;
public class AssetManager {
    public final Map<String,byte[]> files=new HashMap<>(); public int copied;
    public AssetManager() {
        files.put("speech-model-cn/conf/model.conf", "fake config".getBytes(StandardCharsets.UTF_8));
        files.put("speech-model-cn/am/final.mdl", "fake model".getBytes(StandardCharsets.UTF_8));
        files.put("speech-model-cn/graph/HCLr.fst", "fake graph".getBytes(StandardCharsets.UTF_8));
        files.put("speech-model-en/conf/model.conf", "fake english config".getBytes(StandardCharsets.UTF_8));
        files.put("speech-model-en/am/final.mdl", "fake english model".getBytes(StandardCharsets.UTF_8));
        files.put("speech-model-en/graph/HCLr.fst", "fake english graph".getBytes(StandardCharsets.UTF_8));
    }
    public String[] list(String directory) {
        Set<String> children=new TreeSet<>();
        for(String path:files.keySet()) if(path.startsWith(directory+"/")) children.add(path.substring(directory.length()+1).split("/")[0]);
        return children.toArray(new String[0]);
    }
    public InputStream open(String path) throws IOException {
        byte[] bytes=files.get(path); if(bytes==null) throw new FileNotFoundException(path);
        copied++; return new ByteArrayInputStream(bytes);
    }
}""",
    "android/os/Handler.java": """package android.os;
import java.util.*; import java.util.concurrent.*;
public class Handler {
    public final List<Runnable> tasks=new ArrayList<>(); public long lastDelay;
    private final Queue<Runnable> posted=new ConcurrentLinkedQueue<>();
    public boolean post(Runnable task) { posted.add(task); return true; }
    public boolean postDelayed(Runnable task,long delay) { tasks.add(task); lastDelay=delay; return true; }
    public void removeCallbacks(Runnable task) { tasks.remove(task); }
    public void drain() { Runnable task; while((task=posted.poll())!=null) task.run(); }
    public void fire() { for(Runnable task:new ArrayList<>(tasks)) task.run(); }
}""",
    "android/os/SystemClock.java": "package android.os; public class SystemClock { public static volatile long now; public static long elapsedRealtime() { return now; } }",
    "android/media/AudioFormat.java": "package android.media; public class AudioFormat { public static final int CHANNEL_IN_MONO=16, ENCODING_PCM_16BIT=2; }",
    "android/media/MediaRecorder.java": "package android.media; public class MediaRecorder { public static class AudioSource { public static final int VOICE_RECOGNITION=6; } }",
    "android/media/AudioRecord.java": """package android.media;
import java.util.*; import java.util.concurrent.*;
public class AudioRecord {
    public static final int STATE_INITIALIZED=1, RECORDSTATE_RECORDING=3, READ_NON_BLOCKING=1;
    public static final List<AudioRecord> instances=new CopyOnWriteArrayList<>();
    public static volatile boolean failStart,denied,failRead;
    public final Queue<Short> frames=new ConcurrentLinkedQueue<>();
    public final int rate,channel,encoding,source; public final String thread;
    public volatile boolean recording,released,stopped;
    public AudioRecord(int source,int rate,int channel,int encoding,int size) {
        this.source=source;this.rate=rate;this.channel=channel;this.encoding=encoding;
        thread=Thread.currentThread().getName();instances.add(this);
    }
    public static int getMinBufferSize(int rate,int channel,int encoding) { return 6400; }
    public int getState() { return STATE_INITIALIZED; }
    public int getRecordingState() { return recording?RECORDSTATE_RECORDING:0; }
    public void startRecording() { if(denied) throw new SecurityException("denied"); recording=!failStart; }
    public int read(short[] data,int offset,int length,int mode) {
        if(mode!=READ_NON_BLOCKING) throw new AssertionError("blocking microphone read");
        if(failRead) return -6;
        Short frame=frames.poll(); if(frame==null) return 0; Arrays.fill(data,offset,offset+length,frame);return length;
    }
    public void feed(int sample) { frames.add((short)sample); }
    public void stop() { recording=false;stopped=true; }
    public void release() { released=true; }
}""",
    "org/vosk/Model.java": """package org.vosk;
import java.util.*; import java.util.concurrent.*;
public class Model {
    public static final List<Model> instances=new CopyOnWriteArrayList<>();
    public static volatile boolean fail; public static volatile CountDownLatch gate;
    public final String path,thread; public volatile boolean closed;
    public Model(String path) throws java.io.IOException {
        this.path=path;thread=Thread.currentThread().getName();instances.add(this);
        CountDownLatch wait=gate; if(wait!=null) try { wait.await(); } catch(InterruptedException e) { throw new java.io.IOException(e); }
        if(fail) throw new java.io.IOException("broken model");
    }
    public void close() { closed=true; }
}""",
    "org/vosk/Recognizer.java": """package org.vosk;
import java.util.*; import java.util.concurrent.*;
public class Recognizer {
    public static final List<Recognizer> instances=new CopyOnWriteArrayList<>();
    public static volatile CountDownLatch gate; public static volatile boolean nativeFailure;
    public final Model model; public final float rate; public volatile boolean closed,entered;
    private int frame; private String tail="";
    public Recognizer(Model model,float rate) {
        if(nativeFailure) throw new UnsatisfiedLinkError("missing native library");
        this.model=model;this.rate=rate;instances.add(this);
    }
    public boolean acceptWaveForm(short[] samples,int count) {
        if(model.closed || closed) throw new AssertionError("native use after close");
        entered=true; CountDownLatch wait=gate;
        if(wait!=null) try { wait.await(); } catch(InterruptedException e) { throw new RuntimeException(e); }
        frame=samples[0];tail=frame==1?"关机":frame==9?"do not move forward":"";return tail.isEmpty();
    }
    public String getResult() {
        String text=frame==2?" 起 身 ":frame==3?"":frame==4?"x".repeat(257):frame==5?"今天 天气 怎么样":frame==6?"前进":frame==8?"stand up":"停止";
        return "{\\\"text\\\":\\\""+text+"\\\"}";
    }
    public String getPartialResult() { return "{\\\"partial\\\":\\\"关机\\\"}"; }
    public String getFinalResult() { return "{\\\"text\\\":\\\""+tail+"\\\"}"; }
    public void close() { closed=true; }
}""",
    "org/json/JSONObject.java": """package org.json;
public class JSONObject {
    private final String json;
    public JSONObject(String json) { this.json=json; }
    public String optString(String key,String fallback) {
        String prefix="\\\""+key+"\\\":\\\""; int at=json.indexOf(prefix); if(at<0)return fallback;
        int from=at+prefix.length(),to=json.indexOf('"',from); return to<0?fallback:json.substring(from,to);
    }
}""",
}


class PhoneSpeechTests(unittest.TestCase):
    def test_queued_write_guard_uses_connection_motion_and_phone_session(self):
        app = Path(__file__).resolve().parents[1]
        activity = (app / "android/app/src/main/java/cn/microduck/controller/MainActivity.java").read_text(encoding="utf-8")
        start = activity.index("    static void validateQueuedWrite(")
        end = activity.index("    private void cancelPhoneSpeech", start)
        method = activity[start:end]
        harness = "public class QueuedWriteTest {\n" + method + r'''
            static void rejected(boolean foreground, int connection, int motion, String session) {
                try { validateQueuedWrite(false, foreground, 1, connection, 2, motion, "old", session);
                    throw new AssertionError("Stale queued write accepted");
                } catch (IllegalStateException expected) { }
            }
            public static void main(String[] args) {
                validateQueuedWrite(false, true, 1, 1, 2, 2, "old", "old");
                rejected(false, 1, 2, "old"); rejected(true, 3, 2, "old");
                rejected(true, 1, 4, "old"); rejected(true, 1, 2, ""); rejected(true, 1, 2, "new");
                validateQueuedWrite(false, true, 1, 1, 2, 2, "", "new");
                validateQueuedWrite(true, false, 1, 3, 2, 4, "old", "new");
                System.out.println("Queued write ownership verified; no network");
            }
        }'''
        with tempfile.TemporaryDirectory(prefix="duck-queued-write-") as temporary:
            path = Path(temporary) / "QueuedWriteTest.java"
            path.write_text(harness, encoding="utf-8")
            subprocess.run([shutil.which("javac"), "-encoding", "UTF-8", "--release", "17", "-d", temporary, str(path)],
                           check=True, capture_output=True, timeout=20)
            result = subprocess.run([shutil.which("java"), "-cp", temporary, "QueuedWriteTest"],
                                    check=True, capture_output=True, timeout=20)
            self.assertIn(b"no network", result.stdout)

    def test_real_adapter_with_fake_audio_and_vosk(self):
        javac, java = shutil.which("javac"), shutil.which("java")
        self.assertIsNotNone(javac, "JDK javac is required")
        self.assertIsNotNone(java, "JDK java is required")
        app = Path(__file__).resolve().parents[1]
        source = app / "android/app/src/main/java/cn/microduck/controller/PhoneSpeech.java"
        test = app / "android/tests/PhoneSpeechTest.java"
        with tempfile.TemporaryDirectory(prefix="duck-phone-speech-") as temporary:
            directory = Path(temporary)
            sources = []
            for name, contents in STUBS.items():
                path = directory / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents, encoding="utf-8")
                sources.append(path)
            compiled = subprocess.run([javac, "-encoding", "UTF-8", "--release", "17", "-d", temporary,
                                       *map(str, sources), str(source), str(test)], capture_output=True, timeout=30)
            self.assertEqual(compiled.returncode, 0, compiled.stderr.decode("utf-8", errors="replace"))
            result = subprocess.run([java, "-Dfile.encoding=UTF-8", "-cp", temporary, "cn.microduck.controller.PhoneSpeechTest", str(directory / "files")],
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
            self.assertIn(b"fake microphone and Vosk only", result.stdout)

    def test_no_system_recognizer_and_optional_microphone(self):
        app = Path(__file__).resolve().parents[1]
        manifest = ET.parse(app / "android/app/src/main/AndroidManifest.xml").getroot()
        attribute = "{http://schemas.android.com/apk/res/android}"
        self.assertIn("android.permission.RECORD_AUDIO", [entry.get(attribute + "name") for entry in manifest.findall("uses-permission")])
        microphone = next(entry for entry in manifest.findall("uses-feature") if entry.get(attribute + "name") == "android.hardware.microphone")
        self.assertEqual(microphone.get(attribute + "required"), "false")
        self.assertNotIn("android.speech.RecognitionService", [entry.get(attribute + "name") for entry in manifest.findall("queries/intent/action")])
        for path in (app / "android/app/src/main/java").rglob("*.java"):
            source = path.read_text(encoding="utf-8")
            for forbidden in ("android.speech", "RecognizerIntent", "ACTION_RECOGNIZE_SPEECH"):
                self.assertNotIn(forbidden, source, f"system recognizer fallback in {path.name}")


if __name__ == "__main__":
    unittest.main()
