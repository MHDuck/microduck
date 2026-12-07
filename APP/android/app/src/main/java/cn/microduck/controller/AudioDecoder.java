package cn.microduck.controller;

import android.content.Context;
import android.media.*;
import android.net.Uri;
import android.os.SystemClock;
import java.io.*;
import java.nio.*;
import java.nio.charset.StandardCharsets;

/** Convert the system decoder's PCM to bounded mono WAV; no codec on the robot is needed. */
final class AudioDecoder {
    static byte[] wav(Context context, Uri uri) throws Exception {
        MediaExtractor extractor = new MediaExtractor();
        MediaCodec codec = null;
        try {
            extractor.setDataSource(context, uri, null);
            MediaFormat format = null;
            for (int i = 0; i < extractor.getTrackCount(); i++) {
                MediaFormat candidate = extractor.getTrackFormat(i);
                if (candidate.getString(MediaFormat.KEY_MIME).startsWith("audio/")) { format = candidate; extractor.selectTrack(i); break; }
            }
            if (format == null) throw new IOException("文件不包含音频");
            if (format.containsKey(MediaFormat.KEY_DURATION) && format.getLong(MediaFormat.KEY_DURATION) > 120000000L) throw new IOException("音频最长 120 秒");
            int rate = format.getInteger(MediaFormat.KEY_SAMPLE_RATE), channels = format.getInteger(MediaFormat.KEY_CHANNEL_COUNT);
            ByteArrayOutputStream pcm = new ByteArrayOutputStream();
            String mime = format.getString(MediaFormat.KEY_MIME);
            if ("audio/raw".equals(mime)) {
                if (format.containsKey(MediaFormat.KEY_PCM_ENCODING) && format.getInteger(MediaFormat.KEY_PCM_ENCODING) != AudioFormat.ENCODING_PCM_16BIT) throw new IOException("请选择 16 位 PCM WAV 或 MP3/AAC 音频");
                ByteBuffer block = ByteBuffer.allocate(1024 * 1024);
                int n;
                while ((n = extractor.readSampleData(block, 0)) >= 0) {
                    byte[] bytes = new byte[n]; block.position(0); block.get(bytes);
                    append(pcm, bytes); block.clear(); extractor.advance();
                }
            } else {
                format.setInteger(MediaFormat.KEY_PCM_ENCODING, AudioFormat.ENCODING_PCM_16BIT);
                codec = MediaCodec.createDecoderByType(mime);
                codec.configure(format, null, null, 0); codec.start();
                boolean inputEnded = false, outputEnded = false;
                long deadline = SystemClock.elapsedRealtime() + 120000;
                MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                while (!outputEnded) {
                    if (SystemClock.elapsedRealtime() > deadline) throw new IOException("音频转换超时");
                    if (!inputEnded) {
                        int index = codec.dequeueInputBuffer(10000);
                        if (index >= 0) {
                            ByteBuffer input = codec.getInputBuffer(index);
                            int n = extractor.readSampleData(input, 0);
                            if (n < 0) { codec.queueInputBuffer(index, 0, 0, 0, MediaCodec.BUFFER_FLAG_END_OF_STREAM); inputEnded = true; }
                            else { codec.queueInputBuffer(index, 0, n, extractor.getSampleTime(), 0); extractor.advance(); }
                        }
                    }
                    int index = codec.dequeueOutputBuffer(info, 10000);
                    if (index == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                        MediaFormat output = codec.getOutputFormat();
                        rate = output.getInteger(MediaFormat.KEY_SAMPLE_RATE); channels = output.getInteger(MediaFormat.KEY_CHANNEL_COUNT);
                        if (output.containsKey(MediaFormat.KEY_PCM_ENCODING) && output.getInteger(MediaFormat.KEY_PCM_ENCODING) != AudioFormat.ENCODING_PCM_16BIT) throw new IOException("此音频解码格式暂不支持，请转换为 WAV");
                    } else if (index >= 0) {
                        ByteBuffer output = codec.getOutputBuffer(index);
                        if (info.size > 0) {
                            output.position(info.offset); output.limit(info.offset + info.size);
                            byte[] bytes = new byte[info.size]; output.get(bytes); append(pcm, bytes);
                        }
                        outputEnded = (info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0;
                        codec.releaseOutputBuffer(index, false);
                    }
                }
            }
            if (rate < 8000 || rate > 192000 || channels < 1 || channels > 2) throw new IOException("仅支持单声道或立体声音频");
            byte[] source = pcm.toByteArray();
            int frames = source.length / (channels * 2);
            if (frames == 0 || frames > (long)rate * 120) throw new IOException("音频必须为 0–120 秒");
            int targetRate = Math.min(rate, 24000);
            int count = (int)((long)frames * targetRate / rate);
            ByteBuffer wav = ByteBuffer.allocate(44 + count * 2).order(ByteOrder.LITTLE_ENDIAN);
            wav.put("RIFF".getBytes(StandardCharsets.US_ASCII)).putInt(36 + count * 2).put("WAVEfmt ".getBytes(StandardCharsets.US_ASCII));
            wav.putInt(16).putShort((short)1).putShort((short)1).putInt(targetRate).putInt(targetRate * 2).putShort((short)2).putShort((short)16);
            wav.put("data".getBytes(StandardCharsets.US_ASCII)).putInt(count * 2);
            // Average the input frame interval when downsampling to suppress high-frequency aliasing.
            for (int i = 0; i < count; i++) {
                int start = (int)((long)i * rate / targetRate), end = Math.min(frames, (int)((long)(i + 1) * rate / targetRate));
                int sum = 0, samples = 0;
                for (int f = start; f < Math.max(start + 1, end); f++) for (int c = 0; c < channels; c++) {
                    int offset = (f * channels + c) * 2;
                    sum += (short)((source[offset] & 255) | (source[offset + 1] << 8)); samples++;
                }
                wav.putShort((short)(sum / samples));
            }
            return wav.array();
        } finally {
            extractor.release();
            if (codec != null) { try { codec.stop(); } catch (RuntimeException ignored) { } codec.release(); }
        }
    }
    private static void append(ByteArrayOutputStream output, byte[] bytes) throws IOException {
        if (output.size() + bytes.length > 64 * 1024 * 1024) throw new IOException("解码后的音频过大");
        output.write(bytes);
    }
}
