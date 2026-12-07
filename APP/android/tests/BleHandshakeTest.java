package cn.microduck.controller;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

/** Runs with the JDK alone: no Android runtime, Bluetooth, or third-party test library. */
public final class BleHandshakeTest {
    static final class Calls implements BleHandshake.Calls<String> {
        final List<String> calls = new ArrayList<>();
        Exception firstError;
        Exception retryError;
        Exception authenticationError;
        boolean authenticated = true;
        int infoCount;

        @Override public String info() throws Exception {
            calls.add("info");
            infoCount++;
            if (infoCount == 1 && firstError != null) throw firstError;
            if (infoCount > 1 && retryError != null) throw retryError;
            return "duck-info";
        }
        @Override public boolean authenticate(String pin) throws Exception {
            calls.add("authenticate:" + pin);
            if (authenticationError != null) throw authenticationError;
            return authenticated;
        }
    }

    static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }

    public static void main(String[] args) throws Exception {
        Calls open = new Calls();
        check(BleHandshake.systemInfo(open).equals("duck-info"), "open firmware must connect");
        check(open.calls.equals(Arrays.asList("info")), "open firmware must never authenticate");

        Calls factory = new Calls();
        factory.firstError = new BleHandshake.RpcException(14, "authentication required");
        check(BleHandshake.systemInfo(factory).equals("duck-info"), "factory btd must connect");
        check(factory.calls.equals(Arrays.asList("info", "authenticate:000000", "info")), "factory fallback must occur exactly once");

        Calls custom = new Calls();
        custom.firstError = new BleHandshake.RpcException(14, "authentication required");
        custom.authenticated = false;
        try { BleHandshake.systemInfo(custom); throw new AssertionError("custom credentials must not be bypassed"); }
        catch (IllegalStateException expected) { check(expected.getMessage().contains("自定义认证"), "custom refusal must be readable"); }
        check(custom.calls.equals(Arrays.asList("info", "authenticate:000000")), "refusal must not retry or consume more guesses");

        for (int code : new int[]{-32601, -32603, -32003}) {
            Calls refused = new Calls();
            refused.firstError = new BleHandshake.RpcException(code, "not an authentication gate");
            try { BleHandshake.systemInfo(refused); throw new AssertionError("other RPC failures must propagate"); }
            catch (BleHandshake.RpcException expected) { check(expected.code == code, "RPC code must be preserved"); }
            check(refused.calls.equals(Arrays.asList("info")), "only code 14 can trigger authentication");
        }

        Calls network = new Calls();
        network.firstError = new IOException("BLE link failed");
        try { BleHandshake.systemInfo(network); throw new AssertionError("transport error must propagate"); }
        catch (IOException expected) { }
        check(network.calls.equals(Arrays.asList("info")), "transport error must not trigger authentication");

        Calls retry = new Calls();
        retry.firstError = new BleHandshake.RpcException(14, "authentication required");
        retry.retryError = new BleHandshake.RpcException(14, "still refused");
        try { BleHandshake.systemInfo(retry); throw new AssertionError("repeated refusal must propagate"); }
        catch (BleHandshake.RpcException expected) { check(expected.code == 14, "repeat refusal code"); }
        check(retry.calls.equals(Arrays.asList("info", "authenticate:000000", "info")), "no authentication loop");

        Calls brokenAuth = new Calls();
        brokenAuth.firstError = new BleHandshake.RpcException(14, "authentication required");
        brokenAuth.authenticationError = new BleHandshake.RpcException(-32601, "no authentication method");
        try { BleHandshake.systemInfo(brokenAuth); throw new AssertionError("authentication RPC failure must propagate"); }
        catch (BleHandshake.RpcException expected) { check(expected.code == -32601, "authentication RPC error code"); }
        check(brokenAuth.calls.size() == 2, "do not retry failed authentication calls");

        check(BleHandshake.sessionPin(null).equals("000000"), "omitted session credential uses factory compatibility");
        check(BleHandshake.sessionPin("").equals("000000"), "empty session credential uses factory compatibility");
        check(BleHandshake.sessionPin("000042").equals("000042"), "explicit custom credential stays exact");
        for (String pin : new String[]{"12345", "1234567", "      ", "abc123", "１２３４５６"}) {
            try { BleHandshake.sessionPin(pin); throw new AssertionError("invalid explicit credential must not fall back"); }
            catch (IllegalArgumentException expected) { }
        }
        System.out.println("BLE handshake compatibility branches passed");
    }
}
