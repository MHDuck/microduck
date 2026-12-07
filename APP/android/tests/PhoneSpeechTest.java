package cn.microduck.controller;

import android.content.Context;
import android.media.AudioRecord;
import android.os.Handler;
import android.os.SystemClock;
import java.io.File;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.function.BooleanSupplier;
import org.vosk.Model;
import org.vosk.Recognizer;

public final class PhoneSpeechTest {
    static void check(boolean condition, String message) { if (!condition) throw new AssertionError(message); }
    static final class Sink implements PhoneSpeech.Listener {
        int generation = 1;
        boolean foreground = true;
        final List<String> events = new ArrayList<>(), results = new ArrayList<>();
        String error;
        boolean onDevice;
        public boolean current(int value) { return foreground && generation == value; }
        public void event(String session, String state, String text) { events.add(session + ":" + state); }
        public void result(String session, String text, boolean local, String error) {
            results.add(session + ":" + text); this.error = error; this.onDevice = local;
        }
        String last() { return results.get(results.size() - 1); }
    }
    static void await(Handler handler, BooleanSupplier condition, String reason) throws Exception {
        long end = System.nanoTime() + 3000000000L;
        do { handler.drain(); if (condition.getAsBoolean()) return; Thread.sleep(2); } while (System.nanoTime() < end);
        throw new AssertionError("Timed out: " + reason);
    }
    static AudioRecord lastAudio() { return AudioRecord.instances.get(AudioRecord.instances.size() - 1); }
    static Recognizer lastRecognizer() { return Recognizer.instances.get(Recognizer.instances.size() - 1); }
    static Model lastModel() { return Model.instances.get(Model.instances.size() - 1); }
    static AudioRecord start(PhoneSpeech speech, Handler handler, String session, int generation, String language) throws Exception {
        int count = AudioRecord.instances.size(); speech.start(session, generation, language);
        await(handler, () -> AudioRecord.instances.size() > count && lastAudio().recording && handler.lastDelay == 20000, "microphone starts");
        return lastAudio();
    }
    static void feed(AudioRecord audio, Handler handler, int... frames) throws Exception {
        for (int frame : frames) audio.feed(frame);
        await(handler, () -> audio.frames.isEmpty(), "audio captured");
    }
    static void completed(PhoneSpeech speech, Handler handler) throws Exception { await(handler, () -> !speech.busy(), "final response"); }
    static void release(PhoneSpeech speech, Handler handler, String session) throws Exception {
        check(speech.finishRecording(session), "release accepted"); completed(speech, handler);
    }

    public static void main(String[] args) throws Exception {
        Sink sink = new Sink(); Handler handler = new Handler(); Context context = new Context(new File(args[0]));
        PhoneSpeech speech = new PhoneSpeech(context, handler, sink);
        try {
            check(speech.available() && speech.onDeviceAvailable() && !speech.ready(), "two bundled offline models");
            check(AudioRecord.instances.isEmpty() && Model.instances.isEmpty() && handler.tasks.isEmpty(), "info opens neither microphone nor model");
            AudioRecord first = start(speech, handler, "first", 1, "zh");
            check(first.rate == 16000 && first.channel == 16 && first.encoding == 2 && first.source == 6, "owned 16k mono PCM16 microphone");
            check(!first.thread.equals(Thread.currentThread().getName()) && !lastModel().thread.equals(Thread.currentThread().getName()), "model and recording stay off UI thread");
            check(speech.readyLanguage().equals("zh") && new File(context.files, "speech-model-cn-0.22/.complete").isFile(), "Chinese cache version");
            check(sink.events.get(0).equals("first:loading") && sink.events.contains("first:listening"), "loading then recording visible");
            feed(first, handler, 1); Thread.sleep(15); handler.drain();
            check(speech.busy() && sink.results.isEmpty() && Recognizer.instances.isEmpty(), "holding never decodes or returns executable partial text");
            release(speech, handler, "first");
            check(sink.last().equals("first:关机") && sink.error == null && sink.onDevice, "final tail decoded only after release");
            check(sink.events.contains("first:processing") && first.stopped && first.released && lastRecognizer().closed && handler.tasks.isEmpty(), "release cleans mic and decoder");
            check(!lastModel().closed, "model cached between utterances");

            AudioRecord compound = start(speech, handler, "compound", 1, "zh");
            check(Model.instances.size() == 1, "same language reuses model");
            feed(compound, handler, 6, 9); release(speech, handler, "compound");
            check(sink.last().equals("compound:前进 do not move forward"), "later negation is retained after an early endpoint, never execute first clause alone");

            Model chinese = lastModel();
            AudioRecord english = start(speech, handler, "english", 1, "en");
            check(chinese.closed && speech.readyLanguage().equals("en"), "language switch releases previous model");
            check(new File(context.files, "speech-model-en-us-0.15/.complete").isFile(), "English model copied into separate versioned directory");
            feed(english, handler, 8); release(speech, handler, "english");
            check(sink.last().equals("english:stand up") && sink.error == null, "English final result");

            AudioRecord lateAudio = start(speech, handler, "late", 1, "en");
            check(!speech.cancel("first", "old") && !speech.finishRecording("first") && speech.busy(), "stale session cannot release or cancel current session");
            try { speech.start("overlap", 1, "zh"); throw new AssertionError("overlap accepted"); } catch (IllegalStateException expected) { }
            feed(lateAudio, handler, 6); Recognizer.gate = new CountDownLatch(1); int decoderCount = Recognizer.instances.size();
            check(speech.finishRecording("late"), "release for slow decoder");
            check(!speech.finishRecording("late"), "repeated release cannot submit twice");
            await(handler, () -> Recognizer.instances.size() > decoderCount && lastRecognizer().entered, "decoder entered");
            check(lateAudio.released, "mic released before slow decode");
            check(speech.cancel("late", "cancelled") && "cancelled".equals(sink.error), "cancel promptly resolves during decode");
            int before = sink.results.size(); Recognizer.gate.countDown(); Recognizer.gate = null;
            await(handler, () -> lastRecognizer().closed, "late decoder close"); handler.drain();
            check(sink.results.size() == before && sink.last().equals("late:null"), "late result ignored");

            AudioRecord stale = start(speech, handler, "generation", 1, "zh"); feed(stale, handler, 6); sink.generation = 2;
            check(!speech.finishRecording("generation") && sink.last().equals("generation:null"), "changed connection cannot submit old recording");
            await(handler, () -> stale.released, "stale microphone released");
            AudioRecord background = start(speech, handler, "background", 2, "zh"); sink.foreground = false;
            speech.cancel(null, "background"); await(handler, () -> background.released, "background releases mic");
            check(sink.last().equals("background:null"), "background cannot submit"); sink.foreground = true;

            AudioRecord timeout = start(speech, handler, "timeout", 2, "zh"); feed(timeout, handler, 1);
            int beforeTimeout = Recognizer.instances.size(); handler.fire(); await(handler, () -> timeout.released, "timeout release"); handler.drain();
            check(sink.error != null && sink.last().equals("timeout:null") && Recognizer.instances.size() == beforeTimeout, "20-second timeout never implicitly decodes or executes");

            AudioRecord bounded = start(speech, handler, "clock", 2, "zh"); SystemClock.now += 20001; completed(speech, handler);
            check(bounded.released && sink.error != null, "worker independently enforces recording deadline");
            start(speech, handler, "empty", 2, "zh"); release(speech, handler, "empty");
            check(sink.last().equals("empty:null") && sink.error != null, "empty recording rejected");
            AudioRecord unknown = start(speech, handler, "unknown", 2, "zh"); feed(unknown, handler, 5); release(speech, handler, "unknown");
            check(sink.last().equals("unknown:今天 天气 怎么样"), "unconstrained vocabulary preserves unknown speech for strict parser rejection");
            AudioRecord longText = start(speech, handler, "long", 2, "zh"); feed(longText, handler, 4, 6); release(speech, handler, "long");
            check(sink.last().equals("long:null") && sink.error != null, "overlong first clause cannot be skipped to execute a later short command");

            AudioRecord.denied = true; speech.start("permission", 2, "zh"); completed(speech, handler); AudioRecord.denied = false;
            check(sink.error.contains("权限") && lastAudio().released, "permission failure releases microphone");
            AudioRecord.failRead = true; speech.start("hardware", 2, "zh"); completed(speech, handler); AudioRecord.failRead = false;
            check(sink.error.contains("麦克风") && lastAudio().released, "hardware failure resolves");
            AudioRecord library = start(speech, handler, "library", 2, "zh"); feed(library, handler, 7); Recognizer.nativeFailure = true;
            release(speech, handler, "library"); Recognizer.nativeFailure = false;
            check(sink.error.contains("离线语音库"), "native failure has no assistant fallback");
            try { speech.start("invalid-language", 2, "fr"); throw new AssertionError("invalid language accepted"); }
            catch (IllegalArgumentException expected) { check(!speech.busy(), "language validation before work"); }
        } finally { speech.close(); }
        await(handler, () -> lastModel().closed, "model closed after worker");
        check(!speech.available() && !speech.ready(), "closed adapter cannot restart");

        Context other = new Context(new File(args[0], "other")); Sink delayedSink = new Sink(); Handler delayedHandler = new Handler();
        PhoneSpeech delayed = new PhoneSpeech(other, delayedHandler, delayedSink);
        Model.gate = new CountDownLatch(1); int microphones = AudioRecord.instances.size(), models = Model.instances.size();
        delayed.start("load-release", 1, "en"); await(delayedHandler, () -> Model.instances.size() > models, "model loading");
        check(delayedHandler.lastDelay == 60000, "initial model preparation deadline");
        check(!delayed.finishRecording("load-release") && delayedSink.error.contains("尚未开始录音"), "releasing while loading cancels rather than recording later");
        delayed.close(); Model.gate.countDown(); Model.gate = null;
        await(delayedHandler, () -> Model.instances.get(models).closed, "deferred model close"); delayedHandler.drain();
        check(AudioRecord.instances.size() == microphones && delayedSink.results.size() == 1, "released load never activates mic or emits late result");

        Context missing = new Context(new File(args[0], "missing")); missing.assets.files.clear();
        PhoneSpeech absent = new PhoneSpeech(missing, handler, sink);
        try {
            check(!absent.available(), "missing models unavailable");
            try { absent.start("missing", 2, "en"); throw new AssertionError("missing model accepted"); }
            catch (IllegalStateException expected) { check(expected.getMessage().contains("模型"), "clear missing-model error"); }
        } finally { absent.close(); }

        Context brokenContext = new Context(new File(args[0], "broken")); Sink brokenSink = new Sink(); Handler brokenHandler = new Handler();
        PhoneSpeech broken = new PhoneSpeech(brokenContext, brokenHandler, brokenSink);
        try {
            Model.fail = true; broken.start("broken", 1, "en"); completed(broken, brokenHandler); Model.fail = false;
            check(brokenSink.error.contains("模型") && !broken.ready(), "corrupt model fails before recording");
            AudioRecord recovered = start(broken, brokenHandler, "recovered", 1, "en"); feed(recovered, brokenHandler, 8); release(broken, brokenHandler, "recovered");
            check(brokenSink.error == null && brokenSink.last().equals("recovered:stand up"), "failed model load can retry");
        } finally { Model.fail = false; broken.close(); }

        Context unsafeContext = new Context(new File(args[0], "unsafe")); unsafeContext.assets.files.put("speech-model-cn/../escaped", new byte[]{1});
        Sink unsafeSink = new Sink(); Handler unsafeHandler = new Handler(); PhoneSpeech unsafe = new PhoneSpeech(unsafeContext, unsafeHandler, unsafeSink);
        try {
            unsafe.start("unsafe", 1, "zh"); completed(unsafe, unsafeHandler);
            check(unsafeSink.error.contains("模型") && !new File(unsafeContext.files, "escaped").exists(), "asset traversal rejected");
            check(!new File(unsafeContext.files, "speech-model-cn-0.22/.complete").exists(), "failed copy has no completion marker");
        } finally { unsafe.close(); }
        System.out.println("Bilingual hold/release, complete utterance, cancel/connection/timeout cleanup passed; fake microphone and Vosk only");
    }
}