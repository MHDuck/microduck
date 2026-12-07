package cn.microduck.controller;

/** Compatibility with open BLE firmware and btd's factory authentication gate. */
final class BleHandshake {
    static final int PERMISSION_DENIED = 14;
    static final String DEFAULT_PIN = "000000";

    static final class RpcException extends Exception {
        final int code;
        RpcException(int code, String message) { super(message); this.code = code; }
    }

    interface Calls<T> {
        T info() throws Exception;
        boolean authenticate(String pin) throws Exception;
    }

    static <T> T systemInfo(Calls<T> calls) throws Exception {
        try {
            return calls.info();
        } catch (RpcException error) {
            if (error.code != PERMISSION_DENIED) throw error;
        }
        // One factory-credential attempt only; never bypass or guess a custom PIN.
        if (!calls.authenticate(DEFAULT_PIN)) {
            throw new IllegalStateException("此鸭子的板端启用了自定义认证，无法直接连接；请检查板端连接设置");
        }
        return calls.info();
    }

    static String sessionPin(String supplied) {
        if (supplied == null || supplied.isEmpty()) return DEFAULT_PIN;
        if (!supplied.matches("[0-9]{6}")) throw new IllegalArgumentException("高级连接认证码须为6位数字");
        return supplied;
    }
}
