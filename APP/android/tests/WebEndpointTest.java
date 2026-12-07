package cn.microduck.controller;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.SocketTimeoutException;
import java.net.ConnectException;
import java.net.SocketException;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;

public final class WebEndpointTest {
    interface Checked { void run() throws Exception; }
    static void check(boolean value, String message) {
        if (!value) throw new AssertionError(message);
    }
    static void failure(Checked operation, String expected, String forbidden) throws Exception {
        try { operation.run(); throw new AssertionError("expected failure: " + expected); }
        catch (IOException error) {
            check(error.getMessage().contains(expected), error.getMessage());
            if (forbidden != null) check(!error.getMessage().contains(forbidden), "raw network error leaked");
        }
    }
    static final class FakeConnection extends HttpURLConnection {
        byte[] body;
        int status = 200;
        String type = "text/html; charset=utf-8";
        long length = -1;
        IOException failure;
        boolean disconnected, streamClosed;
        int streamReads;
        FakeConnection(String html) throws Exception {
            super(new URL("http://127.0.0.1:8080/"));
            body = html.getBytes(StandardCharsets.UTF_8);
        }
        @Override public void connect() { }
        @Override public boolean usingProxy() { return false; }
        @Override public void disconnect() { disconnected = true; }
        @Override public int getResponseCode() throws IOException { if (failure != null) throw failure; return status; }
        @Override public String getContentType() { return type; }
        @Override public long getContentLengthLong() { return length; }
        @Override public InputStream getInputStream() {
            streamReads++;
            return new ByteArrayInputStream(body) {
                @Override public void close() throws IOException { streamClosed = true; super.close(); }
            };
        }
    }
    public static void main(String[] args) throws Exception {
        FakeConnection normal = new FakeConnection("<title>duck console</title><script>const SERVED_PORT = Number(\"8443\"); const SERVED_API = Number(\"7\");</script>");
        WebEndpoint.Result result = WebEndpoint.read(normal);
        check(result.signallingPort == 8443 && result.apiVersion == 7, "served constants");
        check(normal.getRequestMethod().equals("GET"), "web discovery must be read-only GET");
        check(!normal.getDoOutput(), "web discovery must not send a body or credentials");
        check(normal.getConnectTimeout() == 5000 && normal.getReadTimeout() == 10000, "bounded timeouts");
        check(!normal.getInstanceFollowRedirects(), "redirects must be disabled");
        check(normal.disconnected && normal.streamClosed, "response resources must close");
        check(WebEndpoint.parse("const SERVED_PORT=Number('1');").signallingPort == 1, "minimum port");
        check(WebEndpoint.parse("const SERVED_PORT = Number( '65535' );").signallingPort == 65535, "maximum port");
        check(WebEndpoint.parse("const SERVED_PORT=Number(\"8443\");").apiVersion == null, "optional API constant");
        for (String port : Arrays.asList("0", "65536", "999999999", "{{SIGNALLING_PORT}}", "8443 + 1")) {
            failure(() -> WebEndpoint.parse("const SERVED_PORT=Number(\"" + port + "\");"), "8080", null);
        }
        failure(() -> WebEndpoint.parse("<html>another app</html>"), "8080", null);
        failure(() -> WebEndpoint.parse("const SERVED_PORT=Number(\"8443\"); const SERVED_PORT=Number(\"9000\");"), "冲突", null);
        check(WebEndpoint.parse("<script>throw Error('MUST NEVER EXECUTE'); const SERVED_PORT=Number(\"8443\");</script>").signallingPort == 8443, "HTML is only parsed as text");
        FakeConnection redirect = new FakeConnection("const SERVED_PORT=Number(\"8443\");");
        redirect.status = 302;
        failure(() -> WebEndpoint.read(redirect), "重定向", null);
        check(redirect.streamReads == 0 && redirect.disconnected, "redirect target must not be read");
        FakeConnection missing = new FakeConnection("not found"); missing.status = 404;
        failure(() -> WebEndpoint.read(missing), "HTTP 404", null);
        FakeConnection wrong = new FakeConnection("{}"); wrong.type = "application/json";
        failure(() -> WebEndpoint.read(wrong), "不是鸭子控制网页", null);
        FakeConnection declaredHuge = new FakeConnection(""); declaredHuge.length = WebEndpoint.MAX_BYTES + 1;
        failure(() -> WebEndpoint.read(declaredHuge), "内容过大", null);
        check(declaredHuge.streamReads == 0, "declared oversized response must not be read");
        FakeConnection streamedHuge = new FakeConnection(""); streamedHuge.body = new byte[WebEndpoint.MAX_BYTES + 1];
        failure(() -> WebEndpoint.read(streamedHuge), "内容过大", null);
        check(streamedHuge.streamClosed, "oversized stream must close");
        FakeConnection timeout = new FakeConnection(""); timeout.failure = new SocketTimeoutException("raw socket timed out");
        failure(() -> WebEndpoint.read(timeout), "8080 网页入口超时", "raw socket");
        FakeConnection refused = new FakeConnection(""); refused.failure = new IOException("Failed to connect ECONNREFUSED");
        failure(() -> WebEndpoint.read(refused), "8080 网页入口", "ECONNREFUSED");
        FakeConnection specific = new FakeConnection("const SERVED_PORT=Number(\"9010\");");
        WebEndpoint.Result routed = WebEndpoint.discover("127.0.0.1", url -> {
            check(url.toString().equals("http://127.0.0.1:8080/"), "discovery must preserve the selected host and 8080");
            return specific;
        });
        check(routed.signallingPort == 9010, "supplied network opener must be used");
        check(WebEndpoint.canFallback(new ConnectException("refused")), "typed connection refusal permits same-target default signalling");
        check(WebEndpoint.canFallback(new IOException("wrapped", new SocketTimeoutException("timeout"))), "wrapped timeout permits fallback");
        check(!WebEndpoint.canFallback(new IOException("HTTP 503")), "HTTP status failures must not be swallowed");
        check(!WebEndpoint.canFallback(new SocketException("network lost")), "generic network-loss failures must not be swallowed");
        check(!WebEndpoint.canFallback(new IOException("wrapped", new SecurityException("blocked", new ConnectException("refused")))), "policy restrictions must not be bypassed");
        try { WebEndpoint.parse("invalid HTML"); throw new AssertionError("invalid page accepted"); }
        catch (IOException error) { check(!WebEndpoint.canFallback(error), "HTML parse failures must not use fallback"); }
        System.out.println("Web endpoint fake-HTTP branches passed; no sockets opened");
    }
}
