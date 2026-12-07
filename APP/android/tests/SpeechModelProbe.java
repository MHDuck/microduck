package cn.microduck.controller;

import java.io.File;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.file.Files;
import org.json.JSONObject;
import org.vosk.Model;
import org.vosk.Recognizer;

/** Runs only in an emulator shell: decode WAV fixtures with the shipped APK libraries. No robot or microphone. */
public final class SpeechModelProbe {
    public static void main(String[] args) throws Exception {
        System.setProperty("jna.boot.library.path", args[0]);
        System.setProperty("jna.library.path", args[0]);
        try (Model model = new Model(args[1])) {
            for (int index = 2; index < args.length; index++) {
                byte[] wave = Files.readAllBytes(new File(args[index]).toPath());
                ByteBuffer header = ByteBuffer.wrap(wave).order(ByteOrder.LITTLE_ENDIAN);
                int offset = 12, start = -1, length = 0;
                while (offset + 8 <= wave.length) {
                    int chunk = header.getInt(offset), size = header.getInt(offset + 4);
                    if (size < 0 || offset + 8L + size > wave.length) throw new IllegalArgumentException("Invalid WAV");
                    if (chunk == 0x20746d66) {
                        if (header.getShort(offset + 8) != 1 || header.getShort(offset + 10) != 1
                            || header.getInt(offset + 12) != 16000 || header.getShort(offset + 22) != 16)
                            throw new IllegalArgumentException("Expected 16 kHz mono PCM16 WAV");
                    }
                    if (chunk == 0x61746164) { start = offset + 8; length = size; break; }
                    offset += 8 + size + (size & 1);
                }
                if (start < 0) throw new IllegalArgumentException("Missing WAV data");
                // PhoneSpeech decodes the complete captured recording only after release.
                short[] samples = new short[length / 2];
                for (int i = 0; i < length / 2; i++) samples[i] = header.getShort(start + i * 2);
                StringBuilder text = new StringBuilder();
                try (Recognizer recognizer = new Recognizer(model, 16000)) {
                    for (int i = 0; i < samples.length; i += 1600) {
                        short[] frame = java.util.Arrays.copyOfRange(samples, i, Math.min(i + 1600, samples.length));
                        if (recognizer.acceptWaveForm(frame, frame.length)) {
                            append(text, recognizer.getResult());
                        }
                    }
                    append(text, recognizer.getFinalResult());
                }
                System.out.println(new JSONObject().put("fixture", new File(args[index]).getName())
                    .put("text", text.toString()).put("final", true));
                if (text.length() == 0) throw new AssertionError("No final recognition for " + args[index]);
            }
        }
    }
    private static void append(StringBuilder output, String json) throws Exception {
        String segment = new JSONObject(json).optString("text", "").trim();
        if (!segment.isEmpty()) { if (output.length() > 0) output.append(' '); output.append(segment); }
    }
}
