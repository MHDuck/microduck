package cn.microduck.controller;

import java.util.Base64;
import java.util.List;
import javax.crypto.AEADBadTagException;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;

public final class WifiProfilesTest {
    private static void check(boolean value) {
        if (!value) throw new AssertionError("unexpected Wi-Fi profile state");
    }

    public static void main(String[] args) throws Exception {
        WifiProfiles profiles = new WifiProfiles();
        profiles.remember("old", "old pass");
        profiles.remember("办公室", "office-1");
        profiles.remember("A", "");
        profiles.remember("a", "lowercase");
        profiles.remember(" 手机热点 ", "test-1234");
        profiles.remember("办公室", "office-2");
        profiles.remember("new", "new pass");
        check(profiles.names().equals(List.of("new", "办公室", " 手机热点 ", "a", "A")));
        profiles.remember("办公室", "");
        KeyGenerator generator = KeyGenerator.getInstance("AES");
        generator.init(256);
        SecretKey key = generator.generateKey();
        String encoded = profiles.encode(key);
        check(!encoded.equals(profiles.encode(key)));
        WifiProfiles restored = WifiProfiles.decode(encoded, key);
        check(restored.names().equals(profiles.names()));
        check(restored.password("办公室").equals("office-2"));
        check(restored.password("A").isEmpty());
        restored.forget(" 手机热点 ");
        try {
            restored.password(" 手机热点 ");
            throw new AssertionError("deleted profile still available");
        } catch (IllegalArgumentException expected) { }
        byte[] damaged = Base64.getDecoder().decode(encoded);
        damaged[damaged.length - 1] ^= 1;
        try {
            WifiProfiles.decode(Base64.getEncoder().encodeToString(damaged), key);
            throw new AssertionError("corrupt record accepted");
        } catch (AEADBadTagException expected) { }
    }
}
