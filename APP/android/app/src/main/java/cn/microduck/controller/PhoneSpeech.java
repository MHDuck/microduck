package cn.microduck.controller;

import android.content.Context;
import android.content.res.AssetManager;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.os.Handler;
import android.os.SystemClock;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONObject;
import org.vosk.Model;
import org.vosk.Recognizer;

/** Hold to record, release to decode with a bundled model; never invokes a system assistant. */
final class PhoneSpeech {
    interface Listener {
        boolean current(int generation);
        void event(String session, String state, String text);
        void result(String session, String text, boolean onDevice, String error);
    }
    private static final int SAMPLE_RATE = 16000;
    private static final int RECORD_SECONDS = 20;
    private final Context context;
    private final Handler main;
    private final Listener listener;
    private final ExecutorService worker = Executors.newSingleThreadExecutor();
    private final boolean chineseBundled, englishBundled;
    private Attempt active;
    private volatile boolean closed;
    private volatile String readyLanguage = "";
    // Only the worker accesses the native model, including destruction.
    private Model model;

    private static final class Attempt {
        final String session;
        final int generation;
        final String language;
        volatile boolean cancelled, released, listening;
        Runnable timeout;
        Attempt(String session, int generation, String language) { this.session = session; this.generation = generation; this.language = language; }
    }

    PhoneSpeech(Context context, Handler main, Listener listener) {
        this.context = context.getApplicationContext(); this.main = main; this.listener = listener;
        chineseBundled = bundled("zh"); englishBundled = bundled("en");
    }
    boolean onDeviceAvailable() { return available(); }
    boolean available() { return chineseBundled && englishBundled && !closed; }
    boolean available(String language) {
        if (!language.equals("zh") && !language.equals("en")) throw new IllegalArgumentException("请选择中文或英文识别");
        return (language.equals("zh") ? chineseBundled : englishBundled) && !closed;
    }
    boolean ready() { return !readyLanguage.isEmpty() && !closed; }
    String readyLanguage() { return closed ? "" : readyLanguage; }
    boolean busy() { return active != null; }

    void start(String session, int generation, String language) {
        if (busy()) throw new IllegalStateException("手机正在识别，请先取消或等待本次结束");
        if (session == null || !session.matches("[A-Za-z0-9_-]{1,80}")) throw new IllegalArgumentException("语音会话无效");
        if (!listener.current(generation)) throw new IllegalStateException("连接或前台状态已变化，请重新按住说话");
        if (!available(language)) throw new IllegalStateException("APP 内置语音模型缺失，请重新安装完整 APK");
        Attempt attempt = new Attempt(session, generation, language);
        active = attempt;
        deadline(attempt, 60000, "离线语音模型加载超时，请重新按住说话");
        emit(attempt, "loading", readyLanguage.equals(language) ? "正在准备麦克风…" : "正在加载内置语音模型，请保持按住…");
        worker.execute(() -> recognize(attempt));
    }

    boolean finishRecording(String session) {
        Attempt attempt = active;
        if (attempt == null || !attempt.session.equals(session) || attempt.released || !valid(attempt)) return false;
        if (!attempt.listening) {
            finish(attempt, null, "尚未开始录音；请重新按住，等显示正在听后再说话");
            return false;
        }
        attempt.listening = false;
        attempt.released = true;
        deadline(attempt, 30000, "离线语音识别超时，请重新按住说话");
        emit(attempt, "processing", "已松开，正在识别完整口令…");
        return true;
    }

    boolean cancel(String session, String reason) {
        Attempt attempt = active;
        if (attempt == null || session != null && !session.equals(attempt.session)) return false;
        finish(attempt, null, reason);
        return true;
    }

    void close() {
        if (closed) return;
        closed = true;
        cancel(null, "客户端已关闭，已取消本次语音");
        worker.execute(() -> { if (model != null) { model.close(); model = null; } readyLanguage = ""; });
        worker.shutdown();
    }

    private void recognize(Attempt attempt) {
        AudioRecord recorder = null;
        Recognizer recognizer = null;
        String result = null, error = null;
        boolean loading = true;
        try {
            ensureRunning(attempt);
            if (model == null || !readyLanguage.equals(attempt.language)) {
                readyLanguage = "";
                if (model != null) { model.close(); model = null; }
                model = new Model(prepareModel(attempt).getAbsolutePath());
                readyLanguage = attempt.language;
            }
            ensureRunning(attempt);
            loading = false;
            int minimum = AudioRecord.getMinBufferSize(SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
            if (minimum <= 0) throw new IOException("手机不支持 16 kHz 麦克风录音");
            recorder = new AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, Math.max(minimum, SAMPLE_RATE));
            if (recorder.getState() != AudioRecord.STATE_INITIALIZED) throw new IOException("手机麦克风初始化失败");
            ensureRunning(attempt);
            recorder.startRecording();
            if (recorder.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING) throw new IOException("手机麦克风未开始录音");
            long end = SystemClock.elapsedRealtime() + RECORD_SECONDS * 1000;
            main.post(() -> {
                if (!valid(attempt)) return;
                attempt.listening = true;
                deadline(attempt, RECORD_SECONDS * 1000, "录音已达20秒上限，请松开后重新按住说一句指令");
                emit(attempt, "listening", "正在听，请保持按住说一句指令，松开后识别");
            });
            short[] samples = new short[3200];
            short[] captured = new short[SAMPLE_RATE * RECORD_SECONDS];
            int capturedCount = 0;
            while (!attempt.released && !attempt.cancelled && !closed && SystemClock.elapsedRealtime() < end) {
                // Nonblocking reads let cancellation release the mic on this worker without joining on the UI thread.
                int count = recorder.read(samples, 0, samples.length, AudioRecord.READ_NON_BLOCKING);
                if (count < 0) throw new IOException("手机麦克风读取失败（" + count + "）");
                if (count == 0) { Thread.sleep(10); continue; }
                if (capturedCount + count > captured.length) throw new IllegalArgumentException("录音过长，请重新说一句指令");
                System.arraycopy(samples, 0, captured, capturedCount, count);
                capturedCount += count;
            }
            recorder.stop(); recorder.release(); recorder = null;
            ensureRunning(attempt);
            if (!attempt.released) error = "录音已达20秒上限，未执行指令";
            else if (capturedCount == 0) error = "没有听清完整指令，请重新按住说话";
            else {
                recognizer = new Recognizer(model, SAMPLE_RATE);
                StringBuilder utterance = new StringBuilder();
                for (int offset = 0; offset < capturedCount; offset += samples.length) {
                    ensureRunning(attempt);
                    int count = Math.min(samples.length, capturedCount - offset);
                    System.arraycopy(captured, offset, samples, 0, count);
                    if (recognizer.acceptWaveForm(samples, count)) append(utterance, recognizer.getResult());
                }
                ensureRunning(attempt);
                // Keep every endpoint and the tail: a later clause must not be discarded before strict command matching.
                append(utterance, recognizer.getFinalResult());
                result = utterance.toString();
                if (result.isEmpty()) { result = null; error = "没有听清完整指令，请重新按住说话"; }
            }
        } catch (InterruptedException cancelled) {
            error = "已取消本次手机语音识别";
        } catch (SecurityException denied) {
            error = "手机麦克风权限未授予，请在应用权限中开启";
        } catch (LinkageError unavailable) {
            error = "APP 离线语音库加载失败，请安装适用于本手机的完整 APK";
        } catch (IllegalArgumentException invalid) {
            error = "语音内容过长或无效，请重新按住说一句完整指令";
        } catch (Exception failure) {
            error = loading ? "内置语音模型加载失败，请重新安装完整 APK"
                : "手机麦克风或离线识别不可用，请关闭其它录音后重试";
        } finally {
            if (recorder != null) {
                try { recorder.stop(); } catch (RuntimeException ignored) { }
                recorder.release();
            }
            if (recognizer != null) recognizer.close();
        }
        String finalText = result, finalError = error;
        main.post(() -> finish(attempt, finalText, finalError));
    }

    private File prepareModel(Attempt attempt) throws IOException, InterruptedException {
        String version = attempt.language.equals("zh") ? "vosk-model-small-cn-0.22" : "vosk-model-small-en-us-0.15";
        File root = new File(context.getFilesDir(), attempt.language.equals("zh") ? "speech-model-cn-0.22" : "speech-model-en-us-0.15");
        File marker = new File(root, ".complete");
        if (marker.isFile() && new File(root, "am/final.mdl").length() > 0 && new File(root, "conf/model.conf").length() > 0) {
            try (InputStream input = new FileInputStream(marker)) {
                byte[] value = new byte[128]; int count = input.read(value);
                if (count > 0 && version.equals(new String(value, 0, count, StandardCharsets.UTF_8))) return root;
            }
        }
        if (!root.isDirectory() && !root.mkdirs()) throw new IOException("Cannot create model directory");
        if (marker.exists() && !marker.delete()) throw new IOException("Cannot invalidate model marker");
        copyAssets(context.getAssets(), asset(attempt.language), root, attempt);
        ensureRunning(attempt);
        if (new File(root, "am/final.mdl").length() == 0 || new File(root, "conf/model.conf").length() == 0)
            throw new IOException("Incomplete bundled model");
        try (FileOutputStream output = new FileOutputStream(marker)) { output.write(version.getBytes(StandardCharsets.UTF_8)); }
        return root;
    }

    private void copyAssets(AssetManager assets, String source, File destination, Attempt attempt) throws IOException, InterruptedException {
        ensureRunning(attempt);
        String[] children = assets.list(source);
        if (children != null && children.length > 0) {
            if (!destination.isDirectory() && !destination.mkdirs()) throw new IOException("Cannot create model subdirectory");
            for (String child : children) {
                if (child.equals(".") || child.equals("..") || child.contains("/") || child.contains("\\"))
                    throw new IOException("Invalid model asset path");
                copyAssets(assets, source + "/" + child, new File(destination, child), attempt);
            }
        } else {
            try (InputStream input = assets.open(source); FileOutputStream output = new FileOutputStream(destination)) {
                byte[] buffer = new byte[16384]; int count;
                while ((count = input.read(buffer)) != -1) { ensureRunning(attempt); output.write(buffer, 0, count); }
            }
        }
    }

    private void ensureRunning(Attempt attempt) throws InterruptedException {
        if (attempt.cancelled || closed) throw new InterruptedException("Speech cancelled");
    }
    private void deadline(Attempt attempt, long delay, String reason) {
        if (attempt.timeout != null) main.removeCallbacks(attempt.timeout);
        attempt.timeout = () -> finish(attempt, null, reason);
        main.postDelayed(attempt.timeout, delay);
    }
    private boolean valid(Attempt attempt) {
        if (active != attempt) return false;
        if (listener.current(attempt.generation)) return true;
        finish(attempt, null, "连接或前台状态已变化，已取消本次语音");
        return false;
    }
    private void emit(Attempt attempt, String state, String text) {
        if (valid(attempt)) listener.event(attempt.session, state, text);
    }
    private void finish(Attempt attempt, String text, String error) {
        if (active != attempt) return;
        active = null;
        attempt.cancelled = true;
        if (attempt.timeout != null) main.removeCallbacks(attempt.timeout);
        if (error == null && !listener.current(attempt.generation)) { text = null; error = "连接或前台状态已变化，已取消本次语音"; }
        listener.result(attempt.session, text, true, error);
    }
    private boolean bundled(String language) {
        try (InputStream ignored = context.getAssets().open(asset(language) + "/conf/model.conf")) { return true; }
        catch (IOException error) { return false; }
    }
    private static String asset(String language) { return language.equals("zh") ? "speech-model-cn" : "speech-model-en"; }
    private static void append(StringBuilder utterance, String json) throws Exception {
        String value = new JSONObject(json).optString("text", "").trim();
        if (value.isEmpty()) return;
        if (utterance.length() + value.length() + 1 > 256) throw new IllegalArgumentException("Utterance too long");
        if (utterance.length() > 0) utterance.append(' ');
        utterance.append(value);
    }
}
