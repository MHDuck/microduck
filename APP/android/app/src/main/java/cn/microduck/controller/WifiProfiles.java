package cn.microduck.controller;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;

import java.io.*;
import java.security.KeyStore;
import java.util.*;
import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/** Accessed on the serial Bluetooth executor. Only SSIDs cross back to the UI. */
final class WifiProfiles {
    private static final String ALIAS = "microduck.wifi.v1";
    private static final String RECORD = "profiles";
    private static final int LIMIT = 5;
    private static final int IV_BYTES = 12;
    private final Map<String, String> entries = new LinkedHashMap<>();

    List<String> names() {
        List<String> newestFirst = new ArrayList<>(entries.keySet());
        Collections.reverse(newestFirst);
        return newestFirst;
    }

    String password(String ssid) {
        String password = entries.get(ssid);
        if (password == null) throw new IllegalArgumentException("记录已删除，请重新输入 Wi-Fi 信息");
        return password;
    }

    void remember(String ssid, String password) {
        String previous = entries.remove(ssid);
        // The ESP32 may reuse its current password when the request omits psk.
        entries.put(ssid, password.isEmpty() && previous != null ? previous : password);
        if (entries.size() > LIMIT) entries.remove(entries.keySet().iterator().next());
    }

    void forget(String ssid) { entries.remove(ssid); }

    private static SecretKey key(boolean create) throws Exception {
        KeyStore store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        SecretKey key = (SecretKey) store.getKey(ALIAS, null);
        if (key != null) return key;
        if (!create) throw new IOException("本机 Wi-Fi 记录密钥不可用");
        KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        generator.init(new KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256).build());
        return generator.generateKey();
    }

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences(ALIAS, Context.MODE_PRIVATE);
    }

    static WifiProfiles load(Context context) throws Exception {
        String data = prefs(context).getString(RECORD, null);
        return data == null ? new WifiProfiles() : decode(data, key(false));
    }

    void save(Context context) throws Exception {
        SharedPreferences.Editor editor = prefs(context).edit();
        if (entries.isEmpty()) editor.remove(RECORD);
        else editor.putString(RECORD, encode(key(true)));
        if (!editor.commit()) throw new IOException("本机 Wi-Fi 记录写入失败");
    }

    String encode(SecretKey key) throws Exception {
        ByteArrayOutputStream plain = new ByteArrayOutputStream();
        try (DataOutputStream out = new DataOutputStream(plain)) {
            out.writeByte(entries.size());
            for (Map.Entry<String, String> entry : entries.entrySet()) {
                out.writeUTF(entry.getKey());
                out.writeUTF(entry.getValue());
            }
        }
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key);
        byte[] iv = cipher.getIV();
        if (iv.length != IV_BYTES) throw new IOException("本机 Wi-Fi 记录加密失败");
        ByteArrayOutputStream sealed = new ByteArrayOutputStream();
        sealed.write(iv);
        sealed.write(cipher.doFinal(plain.toByteArray()));
        return Base64.getEncoder().encodeToString(sealed.toByteArray());
    }

    static WifiProfiles decode(String data, SecretKey key) throws Exception {
        byte[] sealed = Base64.getDecoder().decode(data);
        if (sealed.length < IV_BYTES + 16) throw new IOException("本机 Wi-Fi 记录不完整");
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(128, sealed, 0, IV_BYTES));
        byte[] plain = cipher.doFinal(sealed, IV_BYTES, sealed.length - IV_BYTES);
        WifiProfiles profiles = new WifiProfiles();
        try (DataInputStream in = new DataInputStream(new ByteArrayInputStream(plain))) {
            int count = in.readUnsignedByte();
            if (count > LIMIT) throw new IOException("本机 Wi-Fi 记录数量异常");
            for (int i = 0; i < count; i++) profiles.remember(in.readUTF(), in.readUTF());
        }
        return profiles;
    }
}
